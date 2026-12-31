import csv
import json
import os
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, DecimalField, F, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.timezone import localdate
from django.views.decorators.http import require_POST

from . import excel_export, barcodes, permissions, banking, banking_calc, compliance, orders, rates, gst_excel, gst_returns, gstr_calc, gstr2b_calc, gstin as gstin_check, reports, services, stock_calc, tenancy
from . import stock as stock_book
from .einvoice_payload import GSTIN_RE
from .helpers import INVOICE_TERMS, STATES, amount_in_words, drcr, inr
from . import hsn_calc
from .report_calc import AGE_LABELS, age_bucket, fy_start
from .models import (Attachment, BankAccount, Company, CompanyRole, Division, Expense, ItemVariant, ExpenseHead, GstSettlement, Gstr2bUpload, Invoice, InvoiceLine, Item,
                     Order, Party, Payment, PaymentAllocation, PostDatedCheque, StockMovement, StockValue, Voucher)

ZERO = Decimal("0.00")
SALE_TYPES = ("SALE", "SALE_RETURN")
PURCHASE_TYPES = ("PURCHASE", "PURCHASE_RETURN")
HEADER_FIELDS = [
    "invoice_type", "date", "party", "place_of_supply", "number",
    "ship_to_name", "ship_to_gstin", "ship_to_address", "ship_to_city",
    "ship_to_pincode", "ship_to_state_code", "transporter_name",
    "transporter_gstin", "vehicle_no", "distance_km", "lr_no", "remarks", "narration",
    "ref_number", "ref_date", "division", "salesman", "discount", "adjustment",
]


# ---------------------------------------------------------------- dashboard
@login_required
def dashboard(request):
    today = localdate()
    receivable = payable = ZERO
    for p in Party.objects.select_related("account"):
        bal = services.account_balance(p.account)
        if bal > 0:
            receivable += bal
        else:
            payable += -bal
    month_sales = Invoice.objects.filter(
        invoice_type="SALE", status="POSTED", date__year=today.year, date__month=today.month
    ).aggregate(total=Sum("total"), count=Count("id"))
    month_expenses = Expense.objects.filter(
        cancelled_at__isnull=True, date__year=today.year, date__month=today.month
    ).aggregate(total=Sum("amount"))["total"] or ZERO
    cheques_due = PostDatedCheque.objects.filter(status="PENDING", cheque_date__lte=today + timedelta(days=7)).count()
    years = {}      # financial year (April to March) -> [sales, purchases], returns taken off
    for d, kind, total in Invoice.objects.filter(is_proforma=False, status="POSTED").values_list("date", "invoice_type", "total"):
        start = d.year if d.month >= 4 else d.year - 1
        row = years.setdefault(start, [ZERO, ZERO])
        if kind == "SALE":
            row[0] += total
        elif kind == "SALE_RETURN":
            row[0] -= total
        elif kind == "PURCHASE":
            row[1] += total
        elif kind == "PURCHASE_RETURN":
            row[1] -= total
    this_fy = today.year if today.month >= 4 else today.year - 1
    years.setdefault(this_fy, [ZERO, ZERO])
    picked = [int(x) for x in request.GET.getlist("fy") if x.isdigit() and int(x) in years]
    if "all" in request.GET.getlist("fy"):
        picked = list(years)
    picked = picked or [this_fy]                      # nothing chosen: the current year
    year_options = [{"start": y, "label": f"{y}-{str(y + 1)[2:]}", "on": y in picked,
                     "current": y == this_fy} for y in sorted(years, reverse=True)]
    year_rows = [{"label": o["label"], "sales": years[o["start"]][0], "purchases": years[o["start"]][1]}
                 for o in year_options if o["on"]]
    year_total = {"sales": sum((r["sales"] for r in year_rows), ZERO),
                  "purchases": sum((r["purchases"] for r in year_rows), ZERO)}
    from . import insights
    extras = insights.dashboard_extras(today, picked[0] if len(picked) == 1 else this_fy)
    return render(request, "billing/dashboard.html", {
        **extras, "year_rows": year_rows, "year_options": year_options, "year_total": year_total,
        "company": request.company, "month_expenses": month_expenses, "cheques_due": cheques_due,
        "open_sales_orders": Order.objects.filter(doc_type="SALES_ORDER", status="OPEN").count(),
        "open_purchase_orders": Order.objects.filter(doc_type="PURCHASE_ORDER", status="OPEN").count(),
        "receivable": receivable, "payable": payable,
        "month_sales": month_sales["total"] or ZERO, "month_count": month_sales["count"],
        "recent": Invoice.objects.filter(is_proforma=False).select_related("party")[:8],
    })


# ---------------------------------------------------------------- invoices
def _post_warnings(request, invoice):
    """Soft warnings after a bill is posted. They never block the bill."""
    party = invoice.party
    if invoice.invoice_type == "SALE" and party.credit_limit > 0:
        balance = services.account_balance(party.account)
        if balance > party.credit_limit:
            messages.warning(request, f"{party.name} now owes Rs {inr(balance)}, above the credit limit of Rs {inr(party.credit_limit)}.")
    if stock_book.enabled():
        for item, qty in stock_book.negative_items({l.item_id for l in invoice.lines.all()}):
            messages.warning(request, f"Stock of {item.name} is now {qty:f}. Record the purchase or an opening stock.")


@login_required
def invoice_list(request):
    paid = (PaymentAllocation.objects.filter(invoice=OuterRef("pk")).order_by().values("invoice")
            .annotate(s=Sum("amount")).values("s"))
    qs = Invoice.objects.select_related("party", "division", "salesman").annotate(
        settled=Coalesce(Subquery(paid, output_field=DecimalField()), Value(Decimal("0")), output_field=DecimalField()))
    kind, q = request.GET.get("type", ""), request.GET.get("q", "").strip()
    unpaid = request.GET.get("due") == "1"
    if unpaid:
        qs = qs.filter(status="POSTED", is_proforma=False, invoice_type__in=("SALE", "PURCHASE"), total__gt=F("settled"))
    div = request.GET.get("division", "")
    if div.isdigit():
        qs = qs.filter(division_id=div)
    sm = request.GET.get("salesman", "")
    if sm.isdigit():
        qs = qs.filter(salesman_id=sm)
    if kind == "PROFORMA":
        qs = qs.filter(is_proforma=True)
    else:
        qs = qs.filter(is_proforma=False)
        if kind in Invoice.Type.values:
            qs = qs.filter(invoice_type=kind)
    if q:
        qs = qs.filter(Q(number__icontains=q) | Q(party__name__icontains=q))
    page = excel_export.pager(qs, 25).get_page(request.GET.get("page"))
    live = qs.exclude(status="CANCELLED")
    def net(plus, minus):
        a = live.filter(invoice_type=plus).aggregate(s=Sum("total"))["s"] or ZERO
        b = live.filter(invoice_type=minus).aggregate(s=Sum("total"))["s"] or ZERO
        return a - b
    totals = [("Total sales (net of returns)", net("SALE", "SALE_RETURN")),
              ("Total purchases (net of returns)", net("PURCHASE", "PURCHASE_RETURN"))]
    if kind in ("SALE", "SALE_RETURN"):
        totals = totals[:1]
    elif kind in ("PURCHASE", "PURCHASE_RETURN"):
        totals = totals[1:]
    return render(request, "billing/invoice_list.html", {
        "totals": totals,
        "page": page, "kind": kind, "q": q, "types": Invoice.Type.choices,
        "divisions": Division.objects.all(), "div": div, "salesmen": _all_salesmen(), "sm": sm, "unpaid": unpaid,
        "due_total": sum((i.total - i.settled for i in qs.filter(status="POSTED", invoice_type__in=("SALE", "PURCHASE"), is_proforma=False)), ZERO)})


def _division_of(value):
    """The Division picked in a form, or None."""
    value = (value or "").strip()
    return Division.objects.filter(pk=value).first() if value.isdigit() else None


def _salesman_of(value):
    from .models import Salesman
    value = (value or "").strip()
    return Salesman.objects.filter(pk=value).first() if value.isdigit() else None


def _all_salesmen():
    from .models import Salesman
    return Salesman.objects.all()


def _price_lists():
    from .models import PriceList
    return PriceList.objects.filter(is_active=True)


def _party_ship(parties):
    from .partyaddr import ship_map
    return ship_map(parties)


def _party_prices(parties):
    from .pricelists import party_prices
    return party_prices(parties)


def _salesmen():
    from .models import Salesman
    return Salesman.objects.filter(is_active=True)


def _divisions():
    return Division.objects.filter(is_active=True)


def _num(value, label):
    value = (value or "").strip()
    if not value:
        return Decimal("0")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ValidationError(f"{label}: '{value}' is not a number.")


@transaction.atomic
def _create_invoice(request, existing=None) -> Invoice:
    """Create a bill from the posted form, or (existing=...) change that bill in place."""
    p = request.POST
    inv_type = existing.invoice_type if existing else p.get("invoice_type")
    if inv_type not in Invoice.Type.values:
        raise ValidationError("Choose a bill type.")
    try:
        party = Party.objects.get(pk=int(p.get("party")))
    except (TypeError, ValueError, Party.DoesNotExist):
        raise ValidationError("Choose a party.")
    try:
        inv_date = date.fromisoformat(p.get("date", ""))
    except ValueError:
        raise ValidationError("Enter a valid date.")
    pos = p.get("place_of_supply", "")
    if pos not in dict(STATES):
        raise ValidationError("Choose the place of supply.")

    proforma = existing.is_proforma if existing else p.get("proforma") == "1"
    if proforma:
        inv_type = "SALE"
    if existing and existing.status == "CANCELLED":
        raise ValidationError("A cancelled bill cannot be changed.")
    if existing and existing.party_id != party.pk and existing.status == "POSTED" and existing.allocations.exists():
        raise ValidationError("Payments are set against this bill, so its party cannot be changed. Edit those payments first.")
    number = (p.get("number") or "").strip() or (existing.number if existing else None) or None
    if inv_type in PURCHASE_TYPES and not number:
        raise ValidationError("Enter the supplier's bill number.")
    if number and inv_type in SALE_TYPES:
        number = services.check_number(number, inv_type, inv_date, proforma,
                                       exclude_pk=existing.pk if existing else None)   # must be unique
    if proforma and not number:
        number = services.new_proforma_number(inv_date)

    rows = []
    variant_ids = p.getlist("variant")
    for n, (item_id, desc, qty, rate, disc) in enumerate(zip(
            p.getlist("item"), p.getlist("desc"), p.getlist("qty"),
            p.getlist("rate"), p.getlist("disc"))):
        if not item_id:
            continue
        try:
            item = Item.objects.get(pk=int(item_id))
        except (ValueError, Item.DoesNotExist):
            raise ValidationError("An item in the list is not valid.")
        variant = None
        vid = variant_ids[n] if n < len(variant_ids) else ""
        if vid:
            variant = ItemVariant.objects.filter(pk=vid if vid.isdigit() else 0, item=item).first()
            if variant is None:
                raise ValidationError(f"{item.name}: the chosen size / colour does not belong to this item.")
        qty, rate, disc = _num(qty, "Quantity"), _num(rate, "Rate"), _num(disc, "Discount")
        if qty <= 0:
            raise ValidationError(f"{item.name}: quantity must be more than zero.")
        if rate < 0 or not (0 <= disc <= 100):
            raise ValidationError(f"{item.name}: check the rate and discount.")
        rows.append((item, desc.strip(), qty, rate, disc, variant))
    if not rows:
        raise ValidationError("Add at least one item.")
    bill_discount = _num(p.get("discount"), "Discount to party")
    adjustment = _num(p.get("adjustment"), "Adjustment")
    if bill_discount < 0:
        raise ValidationError("Discount to party cannot be negative.")
    if abs(adjustment) > Decimal("99999999"):
        raise ValidationError("Check the adjustment amount.")

    try:
        distance = int(p.get("distance_km") or 0)
    except ValueError:
        raise ValidationError("Distance must be a whole number.")

    text = lambda k: (p.get(k) or "").strip()
    ship_gstin = _clean_gstin(p.get("ship_to_gstin"), "Ship-to GSTIN", allow_urp=True)
    transporter_gstin = _clean_transporter_id(p.get("transporter_gstin"))
    fields = dict(
        invoice_type=inv_type, date=inv_date, party=party, place_of_supply=pos,
        number=number, is_proforma=proforma, ship_to_name=text("ship_to_name"), ship_to_gstin=ship_gstin,
        ship_to_address=text("ship_to_address"), ship_to_city=text("ship_to_city"),
        ship_to_pincode=text("ship_to_pincode"), ship_to_state_code=text("ship_to_state_code"),
        transporter_name=text("transporter_name"), transporter_gstin=transporter_gstin,
        vehicle_no=text("vehicle_no"), distance_km=distance, lr_no=text("lr_no"),
        notes=text("remarks"), narration=text("narration"),
        discount=bill_discount.quantize(Decimal("0.01")), adjustment=adjustment.quantize(Decimal("0.01")),
        division=_division_of(p.get("division")),
        salesman=_salesman_of(p.get("salesman")),
        ref_number=text("ref_number") if inv_type.endswith("_RETURN") else "",
        ref_date=_parse_date(p.get("ref_date"), None) if inv_type.endswith("_RETURN") else None,
        itc_eligible=not (inv_type in PURCHASE_TYPES and p.get("itc_blocked")))
    old_items, old_links = set(), []
    if existing:
        invoice = existing
        old_items = {l.item_id for l in invoice.lines.all()}
        old_links = [(l.item_id, l.order_line_id) for l in invoice.lines.all()]     # keep links to the order
        for k, v in fields.items():
            setattr(invoice, k, v)
        invoice.save()
        invoice.lines.all().delete()
    else:
        invoice = Invoice.objects.create(created_by=request.user, **fields)
    for n, (item, desc, qty, rate, disc, variant) in enumerate(rows):
        link = old_links[n][1] if n < len(old_links) and old_links[n][0] == item.pk else None
        InvoiceLine.objects.create(
            invoice=invoice, item=item, variant=variant, description=desc or (variant.label if variant else ""),
            hsn_code=item.hsn_code, order_line_id=link,
            unit=item.unit, qty=qty, rate=rate, discount_pct=disc, gst_rate=rates.line_rate(item, rate, request.company))
    services.recalculate_invoice(invoice)
    if existing and invoice.status == "POSTED":
        services.update_invoice(invoice, request.user, old_items)       # same voucher, ledger and stock rewritten
    return invoice


def _prefill(post=None, get=None):
    """Data the form's JavaScript uses to restore what the user typed after an error."""
    if post is None:
        fields = {}
        if get and get.get("type") in Invoice.Type.values:
            fields["invoice_type"] = get["type"]
        return {"fields": fields, "rows": []}
    fields = {k: post.get(k, "") for k in HEADER_FIELDS if k in post}
    variants = post.getlist("variant")
    rows = [{"item": i, "desc": d, "qty": q, "rate": r, "disc": dc, "variant": variants[n] if n < len(variants) else ""}
            for n, (i, d, q, r, dc) in enumerate(zip(post.getlist("item"), post.getlist("desc"),
                                                     post.getlist("qty"), post.getlist("rate"),
                                                     post.getlist("disc")))]
    return {"fields": fields, "rows": rows, "itc_blocked": bool(post.get("itc_blocked"))}


@login_required
def invoice_new(request):
    company = request.company
    proforma = (request.POST.get("proforma") if request.method == "POST" else request.GET.get("proforma")) == "1"

    prefill = _prefill(get=request.GET)
    if request.method == "POST":
        try:
            invoice = _create_invoice(request)
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
        except IntegrityError:
            messages.error(request, "A bill with that number already exists for this party.")
        else:
            if invoice.is_proforma:
                messages.success(request, f"Proforma {invoice.number} saved.")
            elif request.POST.get("action") == "post":
                try:
                    invoice = services.post_invoice(invoice, request.user)
                    messages.success(request, f"Posted {invoice.number}.")
                    _post_warnings(request, invoice)
                except ValidationError as e:
                    messages.error(request, "Saved as draft, but could not post: " + " ".join(e.messages))
            else:
                messages.success(request, "Draft saved.")
            return redirect("invoice_detail", pk=invoice.pk)
        prefill = _prefill(post=request.POST)

    parties = list(Party.objects.filter(is_active=True))
    items = list(Item.objects.filter(is_active=True))
    return render(request, "billing/invoice_form.html", {
        "debtors": [p for p in parties if not p.is_creditor], "creditors": [p for p in parties if p.is_creditor],
        "company": company, "parties": parties, "item_list": items,
        "party_states": {p.id: p.state_code for p in parties}, "party_prices": _party_prices(parties), "party_ship": _party_ship(parties),
        "slab": rates.slab_config(request.company),
        "item_data": {i.id: {"hsn": i.hsn_code, "unit": i.unit, "gst": str(i.gst_rate),
                             "sale": str(i.sale_price), "purchase": str(i.purchase_price),
                             "variants": [{"id": v.id, "label": v.label, "barcode": v.barcode}
                                          for v in i.variants.all() if v.is_active]}
                      for i in Item.objects.filter(is_active=True).prefetch_related("variants")},
        "states": STATES, "today": localdate(), "types": Invoice.Type.choices,
        "prefill": prefill, "proforma": proforma, "divisions": _divisions(), "salesmen": _salesmen()})


def _clean_gstin(value, label, allow_urp=False):
    """Upper-cased GSTIN, or "" when blank; ValidationError saying what is wrong when it is not a real GSTIN."""
    from . import gstin as gstin_check
    g = (value or "").strip().upper()
    if not g or (allow_urp and g == "URP"):
        return g
    msg = gstin_check.error_for(g)
    if msg:
        raise ValidationError(f"{label} {g}: {msg}")
    return g


def _clean_transporter_id(value):
    """Transporter ID: a GSTIN or a 15-character transporter enrolment ID (TRANSIN). Upper-cased; "" when blank."""
    import re
    t = (value or "").strip().upper()
    if not t:
        return t
    if not re.fullmatch(r"[A-Z0-9]{15}", t):
        raise ValidationError(f"Transporter ID {t}: it must be 15 letters/digits (a GSTIN or a transporter enrolment ID).")
    if re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", t):      # looks like a GSTIN: check it fully
        return _clean_gstin(t, "Transporter ID")
    return t


@login_required
def gstin_check(request):
    """Type a GSTIN and see whether it is correct (format, state, check character)."""
    from . import gstin as g
    value = (request.GET.get("g") or "").strip().upper()
    result = None
    if value:
        msg = g.error_for(value)
        states = dict(STATES)
        result = {"ok": not msg, "message": msg, "state": states.get(g.state_code(value), "unknown state code"),
                  "pan": g.pan(value), "state_code": g.state_code(value),
                  "party": Party.objects.filter(gstin=value).first()}
    return render(request, "billing/gstin_check.html", {"value": value, "result": result})


def _fmt_qty(q):
    return format(q.normalize(), "f") if q is not None else ""


@login_required
def invoice_edit(request, pk):
    """Change any bill (draft, proforma or posted, sale / purchase / return) under the same number."""
    invoice = get_object_or_404(Invoice.objects.select_related("party"), pk=pk)
    if invoice.status == "CANCELLED":
        messages.error(request, "A cancelled bill cannot be changed.")
        return redirect("invoice_detail", pk=pk)
    if invoice.status == "POSTED" and "bill_cancel" not in request.perms:
        messages.error(request, "Your role cannot change a posted bill.")
        return redirect("invoice_detail", pk=pk)
    was_draft = invoice.status == "DRAFT"
    if request.method == "POST":
        try:
            _create_invoice(request, existing=invoice)
        except ValidationError as e:
            messages.error(request, " ".join(e.messages))
        except IntegrityError:
            messages.error(request, "A bill with that number already exists.")
        else:
            invoice.refresh_from_db()
            if was_draft and not invoice.is_proforma and request.POST.get("action") == "post":
                try:
                    invoice = services.post_invoice(invoice, request.user)
                    messages.success(request, f"Saved and posted {invoice.number}.")
                    _post_warnings(request, invoice)
                except ValidationError as e:
                    messages.error(request, "Saved as draft, but could not post: " + " ".join(e.messages))
            else:
                messages.success(request, f"Saved {invoice.number or 'the bill'}.")
            return redirect("invoice_detail", pk=invoice.pk)
        prefill = _prefill(post=request.POST)
        prefill["fields"]["invoice_type"] = invoice.invoice_type          # the locked type is not posted
    else:
        fields = {"invoice_type": invoice.invoice_type, "date": invoice.date.isoformat(), "party": str(invoice.party_id),
                  "place_of_supply": invoice.place_of_supply, "number": invoice.number or "",
                  "ship_to_name": invoice.ship_to_name, "ship_to_gstin": invoice.ship_to_gstin,
                  "ship_to_address": invoice.ship_to_address, "ship_to_city": invoice.ship_to_city,
                  "ship_to_pincode": invoice.ship_to_pincode, "ship_to_state_code": invoice.ship_to_state_code,
                  "transporter_name": invoice.transporter_name, "transporter_gstin": invoice.transporter_gstin,
                  "vehicle_no": invoice.vehicle_no, "distance_km": str(invoice.distance_km or ""),
                  "lr_no": invoice.lr_no, "remarks": invoice.notes, "narration": invoice.narration,
                  "ref_number": invoice.ref_number, "ref_date": invoice.ref_date.isoformat() if invoice.ref_date else "",
                  "division": str(invoice.division_id or ""), "salesman": str(invoice.salesman_id or ""),
                  "discount": str(invoice.discount) if invoice.discount else "",
                  "adjustment": str(invoice.adjustment) if invoice.adjustment else ""}
        rows = [{"item": str(l.item_id), "desc": l.description if not l.variant_id or l.description != l.variant.label else "",
                 "qty": _fmt_qty(l.qty), "rate": str(l.rate), "disc": _fmt_qty(l.discount_pct) or "0",
                 "variant": str(l.variant_id or "")} for l in invoice.lines.select_related("variant")]
        prefill = {"fields": fields, "rows": rows, "itc_blocked": not invoice.itc_eligible}
    parties = list(Party.objects.filter(is_active=True))
    if invoice.party not in parties:
        parties.append(invoice.party)
    items = list(Item.objects.filter(is_active=True))
    return render(request, "billing/invoice_form.html", {
        "company": request.company, "parties": parties, "item_list": items, "edit": invoice,
        "debtors": [p for p in parties if not p.is_creditor], "creditors": [p for p in parties if p.is_creditor],
        "party_states": {p.id: p.state_code for p in parties}, "party_prices": _party_prices(parties), "party_ship": _party_ship(parties),
        "slab": rates.slab_config(request.company),
        "item_data": {i.id: {"hsn": i.hsn_code, "unit": i.unit, "gst": str(i.gst_rate),
                             "sale": str(i.sale_price), "purchase": str(i.purchase_price),
                             "variants": [{"id": v.id, "label": v.label, "barcode": v.barcode}
                                          for v in i.variants.all() if v.is_active]}
                      for i in Item.objects.filter(is_active=True).prefetch_related("variants")},
        "states": STATES, "today": invoice.date, "types": Invoice.Type.choices,
        "prefill": prefill, "proforma": invoice.is_proforma, "divisions": _divisions()})


@login_required
def invoice_refs(request):
    """Bills of one party that a return can be made against (for the drop-down on the return form)."""
    kind = {"SALE_RETURN": "SALE", "PURCHASE_RETURN": "PURCHASE"}.get(request.GET.get("type"))
    party = request.GET.get("party", "")
    if not kind or not party.isdigit():
        return JsonResponse({"bills": []})
    qs = Invoice.objects.filter(invoice_type=kind, party_id=int(party), status="POSTED",
                                is_proforma=False).order_by("-date", "-id")[:300]
    bills = [{"number": i.number, "date": i.date.isoformat(),
              "label": f"{i.number} - {i.date:%d-%m-%Y} - {i.total}"} for i in qs]
    from .helpers import inr
    p = Party.objects.filter(pk=int(party)).first()
    if p and p.opening_balance > 0:
        need = "DR" if kind == "SALE" else "CR"
        if p.opening_side == need:
            left = services.opening_outstanding(p, "RECEIPT" if kind == "SALE" else "PAYMENT")
            bills.append({"number": "Opening balance", "date": "",
                          "label": f"Opening balance - {inr(p.opening_balance)} (due {inr(left)})"})
    return JsonResponse({"bills": bills})


@login_required
def invoice_detail(request, pk):
    invoice = get_object_or_404(Invoice.objects.select_related("party", "voucher"), pk=pk)
    company = request.company
    titles = {"SALE": "TAX INVOICE", "PURCHASE": "PURCHASE BILL",
              "SALE_RETURN": "CREDIT NOTE", "PURCHASE_RETURN": "DEBIT NOTE"}
    if invoice.is_proforma:
        titles["SALE"] = "PROFORMA INVOICE"
    posted = invoice.status == "POSTED"
    has_irn = bool(invoice.irn) and not invoice.irn_cancelled_at
    return render(request, "billing/invoice_detail.html", {
        "invoice": invoice, "company": company,
        "lines": invoice.lines.select_related("item"),
        "attachments": invoice.attachments.all(),
        "title": titles[invoice.invoice_type],
        "words": amount_in_words(invoice.total),
        "outstanding": services.invoice_outstanding(invoice) if posted else None,
        "pos_name": dict(STATES).get(invoice.place_of_supply, ""),
        "gst": compliance.status_for(invoice, company) if posted else None,
        "qr_svg": compliance.qr_svg(invoice.signed_qr) if has_irn else "",
        "logs": invoice.compliance_logs.all()[:8],
        "irn_reasons": compliance.IRN_REASONS, "ewb_reasons": compliance.EWB_REASONS})


@login_required
def invoice_print(request, pk):
    """Printable bill in the classic single-page format (works for drafts too: printed as PROFORMA)."""
    invoice = get_object_or_404(Invoice.objects.select_related("party"), pk=pk)
    company = request.company
    titles = {"SALE": "TAX INVOICE", "PURCHASE": "PURCHASE BILL",
              "SALE_RETURN": "CREDIT NOTE", "PURCHASE_RETURN": "DEBIT NOTE"}
    title = "PROFORMA INVOICE" if invoice.is_proforma else titles[invoice.invoice_type]
    rows, gross = [], Decimal("0.00")
    for l in invoice.lines.select_related("item"):
        amt = (l.qty * l.rate).quantize(Decimal("0.01"))
        gross += amt
        half = (l.gst_rate / 2).normalize() if l.gst_rate else Decimal("0")
        rows.append({"line": l, "gross": amt, "half": half})
    qty_total = sum((r["line"].qty for r in rows), Decimal("0"))
    units = {r["line"].unit for r in rows}
    bank = BankAccount.objects.filter(is_active=True).order_by("-is_default", "name").first()
    return render(request, "billing/invoice_print.html", {
        "invoice": invoice, "company": company, "title": title, "rows": rows,
        "gross": gross, "discount": gross - invoice.taxable_value,
        "qty_total": qty_total, "unit": units.pop() if len(units) == 1 else "",
        "words": amount_in_words(invoice.total), "bank": bank, "terms": INVOICE_TERMS,
        "is_purchase": invoice.invoice_type in ("PURCHASE", "PURCHASE_RETURN")})


@login_required
@require_POST
def invoice_post(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        typed = (request.POST.get("number") or "").strip()
        if typed and not invoice.number and invoice.invoice_type in SALE_TYPES:
            invoice.number = services.check_number(typed, invoice.invoice_type, invoice.date, False, exclude_pk=invoice.pk)
            invoice.save(update_fields=["number"])
        invoice = services.post_invoice(invoice, request.user)
        messages.success(request, f"Posted {invoice.number}.")
        _post_warnings(request, invoice)
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
    return redirect("invoice_detail", pk=pk)


@login_required
@require_POST
def invoice_convert(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        services.convert_proforma(invoice)
        messages.success(request, "Converted to a draft sale bill. Post it to give it its invoice number.")
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
    return redirect("invoice_detail", pk=pk)


def _reason(request):
    """The reason typed for a cancel / delete (second step of the two-step delete). Empty = refuse."""
    r = request.POST.get("reason", "").strip()
    if not r:
        messages.error(request, "Nothing was changed. Please give a reason for cancelling or deleting.")
    return r


@login_required
@require_POST
def invoice_cancel(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    if not _reason(request):
        return redirect("invoice_detail", pk=pk)
    try:
        services.cancel_invoice(invoice, request.user)
        messages.success(request, f"Cancelled {invoice.number}. A reversing entry was made.")
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
    return redirect("invoice_detail", pk=pk)


@login_required
@require_POST
def invoice_delete(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    if invoice.status != "DRAFT":
        messages.error(request, "Only drafts can be deleted. Cancel a posted bill instead.")
        return redirect("invoice_detail", pk=pk)
    invoice.delete()
    messages.success(request, "Draft deleted.")
    return redirect("invoice_list")


# ---------------------------------------------------------------- parties & ledger
@login_required
def party_list(request):
    """Parties in two groups, like Wings / Tally: Sundry Debtors (customers) and Sundry Creditors (suppliers)."""
    q = request.GET.get("q", "").strip()
    t = request.GET.get("t")
    tab = "creditors" if t == "creditors" else "debtors" if t == "debtors" else ""     # "" = choose first
    parties = Party.objects.select_related("account")
    if q:
        parties = parties.filter(Q(name__icontains=q) | Q(city__icontains=q) | Q(phone__icontains=q))
    everyone = [(p, services.account_balance(p.account)) for p in parties]
    debtors = [r for r in everyone if not r[0].is_creditor]
    creditors = [r for r in everyone if r[0].is_creditor]
    rows = creditors if tab == "creditors" else debtors if tab else []
    from . import reminders
    rows = [(p, b, reminders.balance_links(request.company, p, b)) for p, b in rows]
    from . import messaging
    return render(request, "billing/party_list.html", {
        "live": messaging.live(), "rows": rows, "q": q, "tab": tab,
        "n_debtors": len(debtors), "n_creditors": len(creditors),
        "debtor_total": sum((b for _, b in debtors), ZERO),
        "creditor_total": sum((b for _, b in creditors), ZERO),
        "receivable": sum((b for _, b in everyone if b > 0), ZERO),
        "payable": sum((-b for _, b in everyone if b < 0), ZERO)})


_PARTY_TEXT = ("name", "gstin", "state_code", "address_line", "city", "pincode", "phone", "email")


def _party_save(request, party, form):
    """Validate the posted party form and save it (raises ValidationError with the problem)."""
    name = form["name"]
    if not name:
        raise ValidationError("Enter the party name.")
    clash = Party.objects.filter(name__iexact=name)
    if party.pk:
        clash = clash.exclude(pk=party.pk)
    if clash.exists():
        raise ValidationError(f"A party called '{name}' already exists.")
    for key in _PARTY_TEXT:
        setattr(party, key, form[key])
    party.kind = "SUPPLIER" if form["kind"] == "SUPPLIER" else "CUSTOMER"
    party.credit_days = int(_num(form["credit_days"], "Credit days"))
    party.credit_limit = _num(form["credit_limit"], "Credit limit")
    from .models import PriceList
    pl = (form.get("price_list") or "").strip()
    party.price_list = PriceList.objects.filter(pk=pl).first() if pl.isdigit() else None
    party.opening_balance = _num(form["opening_balance"], "Opening balance")
    if party.opening_balance < 0:
        raise ValidationError("Opening balance cannot be negative. Use the Cr option instead.")
    party.opening_side = "CR" if form["opening_side"] == "CR" else "DR"
    party.is_active = bool(form.get("is_active"))
    party.clean()
    party.save()
    return party


def safe_next(request, default=None):
    """Where to go after saving: the page the user came from (only our own pages are allowed)."""
    n = request.GET.get("next") or request.POST.get("next") or ""
    return n if n.startswith("/") and not n.startswith("//") else default


def _party_form(party=None, post=None):
    keys = list(_PARTY_TEXT) + ["kind", "credit_days", "credit_limit", "opening_balance", "opening_side", "price_list"]
    if post is not None:
        form = {k: post.get(k, "").strip() for k in keys}
        form["is_active"] = bool(post.get("is_active")) if party and party.pk else True
        return form
    if party is None:
        return {**{k: "" for k in keys}, "kind": "CUSTOMER", "opening_side": "DR", "credit_days": "0",
                "credit_limit": "0", "opening_balance": "0", "is_active": True}
    form = {k: str(getattr(party, k) or "") for k in keys if k != "price_list"}
    form["price_list"] = str(party.price_list_id or "")
    form["kind"] = "SUPPLIER" if party.is_creditor else "CUSTOMER"
    form["is_active"] = party.is_active
    return form


@login_required
def party_new(request):
    party = Party()
    form = _party_form(None, request.POST if request.method == "POST" else None)
    if request.method == "GET" and request.GET.get("t") == "creditors":
        form["kind"] = "SUPPLIER"
    if request.method == "POST":
        try:
            party = _party_save(request, party, form)
            messages.success(request, f"Added {party.name}.")
            return redirect(safe_next(request) or "party_list")
        except ValidationError as e:
            messages.error(request, _errs(e))
    return render(request, "billing/party_form.html", {"form": form, "edit": False, "states": STATES, "price_lists": _price_lists()})


@login_required
def party_edit(request, pk):
    party = get_object_or_404(Party, pk=pk)
    form = _party_form(party, request.POST if request.method == "POST" else None)
    if request.method == "POST":
        try:
            party = _party_save(request, party, form)
            messages.success(request, f"Saved {party.name}.")
            return redirect(safe_next(request) or reverse("party_ledger", args=[party.pk]))
        except ValidationError as e:
            messages.error(request, _errs(e))
    return render(request, "billing/party_form.html", {"form": form, "edit": True, "party": party, "states": STATES, "price_lists": _price_lists()})


def _parse_date(value, default):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return default


@login_required
def party_ledger(request, pk):
    party = get_object_or_404(Party.objects.select_related("account"), pk=pk)
    today = localdate()
    fy_year = today.year if today.month >= 4 else today.year - 1
    start = _parse_date(request.GET.get("from"), date(fy_year, 4, 1))
    end = _parse_date(request.GET.get("to"), today)
    div_id = request.GET.get("division", "")
    division = Division.objects.filter(pk=div_id).first() if div_id.isdigit() else None
    stmt = services.ledger_statement(party.account, start, end, division)
    for row in stmt["rows"]:
        row["bal_txt"] = drcr(row["balance"])
    return render(request, "billing/party_ledger.html", {
        "party": party, "start": start, "end": end, "rows": stmt["rows"],
        "divisions": Division.objects.all(), "division": division, "ranges": ledger_ranges(today),
        "total_debit": sum((r["debit"] for r in stmt["rows"]), ZERO), "total_credit": sum((r["credit"] for r in stmt["rows"]), ZERO),
        "opening_txt": drcr(stmt["opening"]), "closing_txt": drcr(stmt["closing"]),
        "company": request.company, "open_bills": _open_bills(party, today),
        "live": __import__("billing.messaging", fromlist=["x"]).live(),
        "remind": __import__("billing.reminders", fromlist=["x"]).balance_links(
            request.company, party, services.account_balance(party.account))})


def _open_bills(party, today):
    """Unpaid bills of a party, oldest first, with the opening balance still to be settled."""
    direction = "PAYMENT" if party.is_creditor else "RECEIPT"
    kind = "PURCHASE" if party.is_creditor else "SALE"
    rows = []
    for b in Invoice.objects.filter(party=party, invoice_type=kind, status="POSTED", is_proforma=False).order_by("date", "id"):
        due = services.invoice_outstanding(b)
        if due > 0:
            due_on = b.date + timedelta(days=party.credit_days or 0)
            rows.append({"pk": b.pk, "number": b.number, "date": b.date, "due_on": due_on, "total": b.total,
                         "paid": b.total - due, "due": due, "late": max((today - due_on).days, 0)})
    opening = services.opening_outstanding(party, direction)
    return {"rows": rows, "opening": opening, "total_due": opening + sum((r["due"] for r in rows), ZERO),
            "total_bills": opening + sum((r["total"] for r in rows), ZERO), "total_paid": sum((r["paid"] for r in rows), ZERO)}


# ---------------------------------------------------------------- payments
def _chosen_allocations(post, party, direction):
    """Bills the user picked in the payment form: [(invoice, amount)]. Empty list = nothing picked."""
    bill_type = "SALE" if direction == "RECEIPT" else "PURCHASE"
    out = []
    for key, value in post.items():
        if not key.startswith("alloc_") or not (value or "").strip():
            continue
        amt = _num(value, "Bill amount")
        if amt <= 0:
            continue
        inv = Invoice.objects.filter(pk=key[6:] if key[6:].isdigit() else 0, party=party,
                                     invoice_type=bill_type, status="POSTED").first()
        if inv is None:
            raise ValidationError("A chosen bill does not belong to this party.")
        due = services.invoice_outstanding(inv)
        if amt > due:
            raise ValidationError(f"{inv.number}: only {inv_fmt(due)} is outstanding on this bill.")
        out.append((inv, amt))
    return out


def _extra_lines(post):
    """The '+' lines of the payment form: [{"name", "amount", "gst_rate", "note"}]. Blank lines are ignored."""
    out = []
    names, amts, gsts, notes = (post.getlist(k) for k in ("x_name", "x_amount", "x_gst", "x_note"))
    for n, name in enumerate(names):
        amt_txt = amts[n] if n < len(amts) else ""
        if not name.strip() and not amt_txt.strip():
            continue
        amt = _num(amt_txt, "Extra line amount")
        if amt <= 0:
            raise ValidationError("Every extra line needs an amount above zero.")
        out.append({"name": name.strip(), "amount": amt, "gst_rate": _num(gsts[n] if n < len(gsts) else "", "GST %"),
                    "note": (notes[n] if n < len(notes) else "").strip()})
    return out


def inv_fmt(value):
    return "Rs " + inr(value)


@login_required
def payment_bills(request):
    """Open bills of a party, for the payment form's drop-down list."""
    direction = request.GET.get("direction", "RECEIPT")
    bill_type = "SALE" if direction == "RECEIPT" else "PURCHASE"
    party = Party.objects.filter(pk=request.GET.get("party") if (request.GET.get("party") or "").isdigit() else 0).first()
    bills = []
    rep = request.GET.get("replace") or ""
    mine = {}
    if rep.isdigit():
        mine = {a.invoice_id: a.amount for a in PaymentAllocation.objects.filter(payment_id=rep, payment__cancelled_at__isnull=True)}
    opening = None
    if party:
        old_pay = Payment.objects.filter(pk=rep).first() if rep.isdigit() else None
        op_due = services.opening_outstanding(party, direction, old_pay)
        if op_due > 0:
            opening = {"due": str(op_due), "due_txt": inr(op_due)}
        for b in Invoice.objects.filter(party=party, invoice_type=bill_type, status="POSTED").order_by("date", "id"):
            due = services.invoice_outstanding(b) + mine.get(b.pk, ZERO)
            if due > 0:
                bills.append({"id": b.pk, "number": b.number, "date": b.date.strftime("%d-%m-%Y"),
                              "total": inr(b.total), "due": str(due), "due_txt": inr(due)})
    return JsonResponse({"bills": bills, "opening": opening})


def _payment_prefill(old):
    """Values to put back in the form when a payment is being replaced."""
    initial = {"date": old.date.isoformat(), "direction": old.direction, "party": str(old.party_id),
               "amount": str(old.amount), "mode": old.mode, "bank": str(old.bank_id or ""),
               "reference": old.reference, "narration": old.narration, "division": str(old.division_id or "")}
    allocs = {str(a.invoice_id): str(a.amount) for a in old.allocations.all()}
    if old.opening_amount:
        allocs["opening"] = str(old.opening_amount)
    extras, has_gst = [], False
    for l in old.voucher.lines.select_related("account"):
        acct = l.account
        if (acct.code or "").startswith(("IN_", "OUT_")):
            has_gst = True
        elif acct.code == "CASH" or Party.objects.filter(account=acct).exists() \
                or BankAccount.objects.filter(account=acct).exists():
            continue
        else:
            extras.append({"name": acct.name, "amount": str(l.credit or l.debit), "gst": "0", "note": ""})
    return initial, allocs, ([] if has_gst else extras), has_gst


@login_required
def payment_new(request):
    initial = {"date": localdate().isoformat(), "direction": request.GET.get("direction", "RECEIPT"),
               "party": request.GET.get("party", "")}
    rep = request.POST.get("replace") if request.method == "POST" else request.GET.get("replace")
    old = Payment.objects.filter(pk=rep if (rep or "").isdigit() else 0, cancelled_at__isnull=True).first()
    allocs, extras, gst_note = {}, [], False
    if old and request.method != "POST":
        initial, allocs, extras, gst_note = _payment_prefill(old)
    if request.method == "POST":
        try:
            party = Party.objects.get(pk=int(request.POST.get("party")))
        except (TypeError, ValueError, Party.DoesNotExist):
            party = None
            messages.error(request, "Choose a party.")
        if party:
            try:
                amount = _num(request.POST.get("amount"), "Amount")
                on_date = date.fromisoformat(request.POST.get("date", ""))
                direction = request.POST.get("direction")
                mode = request.POST.get("mode", "CASH")
                if direction not in Payment.Direction.values or mode not in Payment.Mode.values:
                    raise ValidationError("Check the type and mode.")
                bank = BankAccount.objects.filter(pk=request.POST.get("bank") or 0).first()
                with transaction.atomic():      # editing: changed in place, same voucher number; all or nothing
                    if old:
                        if old.voucher.lines.filter(cleared_on__isnull=False).exists():
                            raise ValidationError("This payment is reconciled with the bank statement. Undo the reconciliation first.")
                        old.allocations.all().delete()        # frees its bills so they can be set again
                    chosen = _chosen_allocations(request.POST, party, direction)
                    extra = _extra_lines(request.POST)
                    extra_total = sum((Decimal(x["amount"]) for x in extra), ZERO)
                    part = max(amount - extra_total, ZERO)
                    raw_open = (request.POST.get("opening_alloc") or "").strip()
                    op_due = services.opening_outstanding(party, direction, old)
                    if raw_open:
                        opening_amt = _num(raw_open, "Opening balance amount")
                    elif not chosen:
                        opening_amt = min(op_due, part)             # nothing ticked: the opening balance is the oldest, settle it first
                    else:
                        opening_amt = ZERO
                    if opening_amt > op_due:
                        raise ValidationError(f"Only Rs {inr(op_due)} of the opening balance is outstanding.")
                    alloc_list = chosen if chosen else services.auto_allocate(party, direction, max(part - opening_amt, ZERO))
                    unallocated = amount - extra_total - opening_amt - sum((a for _, a in alloc_list), ZERO)
                    if unallocated > Decimal("0.005") and request.POST.get("advance") != "1":
                        raise ValidationError(
                            f"The amount is Rs {inr(unallocated)} more than the bills it is set against. "
                            "Reduce the amount, add the extra as an item with +, or tick 'Keep the rest as an advance'.")
                    services.record_payment(
                        party=party, direction=direction, amount=amount, on_date=on_date, mode=mode,
                        reference=request.POST.get("reference", "").strip(),
                        narration=request.POST.get("narration", "").strip(),
                        allocations=alloc_list, bank=bank, user=request.user, extra=extra, existing=old,
                        division=_division_of(request.POST.get("division")), opening=opening_amt)
                messages.success(request, (f"Updated {old.voucher.number}: now " if old else "Recorded ") + f"{amount} for {party.name}.")
                return redirect("party_ledger", pk=party.pk)
            except ValueError:
                messages.error(request, "Enter a valid date.")
            except ValidationError as e:
                messages.error(request, " ".join(e.messages))
        initial.update({k: request.POST.get(k, "") for k in
                        ("date", "direction", "party", "amount", "mode", "bank", "reference", "narration", "advance", "division")})
        allocs = {k[6:]: v for k, v in request.POST.items() if k.startswith("alloc_") and v}
        extras = []
        for n, name in enumerate(request.POST.getlist("x_name")):
            g = lambda k: (request.POST.getlist(k) + [""] * (n + 1))[n]
            extras.append({"name": name, "amount": g("x_amount"), "gst": g("x_gst"), "note": g("x_note")})
    return render(request, "billing/payment_form.html", {
        "replacing": old, "gst_note": gst_note, "divisions": _divisions(),
        "extras_json": json.dumps(extras).replace("<", "\\u003c"), "head_names": [a.name for a in services.other_head_accounts()],
        "allocs_json": json.dumps(allocs).replace("<", "\\u003c"),
        "parties": Party.objects.filter(is_active=True), "initial": initial,
        "banks": BankAccount.objects.filter(is_active=True), "directions": Payment.Direction.choices, "modes": Payment.Mode.choices,
        "recent": Payment.objects.select_related("party").order_by("-id")[:10]})


@login_required
def division_list(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()[:100]
        if not name:
            messages.error(request, "Type the brand or client name.")
        elif Division.objects.filter(name__iexact=name).exists():
            messages.error(request, f"'{name}' already exists.")
        else:
            Division.objects.create(name=name, note=request.POST.get("note", "").strip()[:200])
            messages.success(request, f"Added division {name}.")
        return redirect("division_list")
    today = localdate()
    summary, _ = services.division_summary(fy_start(today), today)
    figures = {r["id"]: r for r in summary}
    rows = [{"d": d, "f": figures.get(d.pk)} for d in Division.objects.all()]
    return render(request, "billing/division_list.html", {"rows": rows})


@login_required
@require_POST
def division_toggle(request, pk):
    d = get_object_or_404(Division, pk=pk)
    d.is_active = not d.is_active
    d.save(update_fields=["is_active"])
    messages.success(request, f"{d.name} is now {'active' if d.is_active else 'hidden from the forms'}.")
    return redirect("division_list")


@login_required
def report_division(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), fy_start(today))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    div_id = request.GET.get("division", "")
    division = Division.objects.filter(pk=div_id).first() if div_id.isdigit() else None
    summary, total = services.division_summary(start, end)
    detail = None
    if division is not None or div_id == "none":
        flt = {"division": division} if division else {"division__isnull": True}
        detail = {
            "bills": Invoice.objects.filter(status="POSTED", is_proforma=False, date__range=(start, end), **flt)
                     .select_related("party").order_by("date", "id"),
            "payments": Payment.objects.filter(cancelled_at__isnull=True, date__range=(start, end), **flt)
                        .select_related("party").order_by("date", "id"),
            "expenses": Expense.objects.filter(cancelled_at__isnull=True, date__range=(start, end), **flt)
                        .select_related("head").order_by("date", "id"),
        }
        z = ZERO
        sg = {"SALE": 1, "SALE_RETURN": -1, "PURCHASE": 1, "PURCHASE_RETURN": -1}
        for kind, label in (("S", "sales"), ("P", "purch")):
            names = ("SALE", "SALE_RETURN") if kind == "S" else ("PURCHASE", "PURCHASE_RETURN")
            detail[label + "_taxable"] = sum((sg[b.invoice_type] * b.taxable_value for b in detail["bills"] if b.invoice_type in names), z)
            detail[label + "_total"] = sum((sg[b.invoice_type] * b.total for b in detail["bills"] if b.invoice_type in names), z)
        detail["received"] = sum((p.amount for p in detail["payments"] if p.direction == "RECEIPT"), z)
        detail["paid"] = sum((p.amount for p in detail["payments"] if p.direction != "RECEIPT"), z)
        detail["expenses_total"] = sum((e.amount for e in detail["expenses"]), z)
        summary = [r for r in summary if r["id"] == (division.pk if division else None)]
    return render(request, "billing/report_division.html", {
        "summary": summary, "total": total, "start": start, "end": end, "division": division,
        "div_id": div_id, "detail": detail, "divisions": Division.objects.all(),
        "company": request.company, "periods": _period_links(today)})


@login_required
def voucher_list(request):
    qs = Voucher.objects.annotate(total=Sum("lines__debit"))
    q, vt = request.GET.get("q", "").strip(), request.GET.get("type", "")
    start, end = request.GET.get("from", ""), request.GET.get("to", "")
    if q:
        qs = qs.filter(Q(number__icontains=q) | Q(narration__icontains=q))
    if vt in Voucher.Type.values:
        qs = qs.filter(voucher_type=vt)
    if start:
        qs = qs.filter(date__gte=_parse_date(start, date(2000, 1, 1)))
    if end:
        qs = qs.filter(date__lte=_parse_date(end, date(2100, 1, 1)))
    page = excel_export.pager(qs.order_by("-date", "-id"), 40).get_page(request.GET.get("page"))
    rows = []
    for v in page:
        p = services.plan_voucher_delete(v)
        rows.append({"v": v, "label": p["label"], "blocked": p["problems"]})
    grand = qs.aggregate(s=Sum("lines__debit"))["s"] or ZERO
    return render(request, "billing/voucher_list.html", {
        "grand": grand, "rows": rows, "page": page, "q": q, "vt": vt, "start": start, "end": end, "types": Voucher.Type.choices})


@login_required
@require_POST
def voucher_delete(request):
    ids = [i for i in request.POST.getlist("ids") if i.isdigit()]
    vouchers = list(Voucher.objects.filter(pk__in=ids).order_by("id"))
    if not vouchers:
        messages.error(request, "Tick the vouchers you want to delete.")
        return redirect("voucher_list")
    if request.POST.get("confirm") != "1":
        plans = [services.plan_voucher_delete(v) for v in vouchers]
        return render(request, "billing/voucher_delete.html", {
            "ok": [p for p in plans if not p["problems"]], "blocked": [p for p in plans if p["problems"]],
            "ids": [v.pk for v in vouchers]})
    if not _reason(request):
        return redirect("voucher_list")
    done, failed = [], []
    for v in vouchers:
        if not Voucher.objects.filter(pk=v.pk).exists():
            continue                                   # already removed together with its document
        try:
            done.append(services.delete_voucher(v))
        except ValidationError as e:
            failed.append(f"{v.number}: " + " ".join(e.messages))
    if done:
        messages.success(request, "Deleted: " + "; ".join(done))
    for f in failed:
        messages.error(request, f)
    return redirect("voucher_list")


@login_required
def payment_list(request):
    qs = Payment.objects.select_related("party").prefetch_related("allocations__invoice")
    q = request.GET.get("q", "").strip()
    if q:
        qs = qs.filter(Q(party__name__icontains=q) | Q(reference__icontains=q) | Q(narration__icontains=q))
    page = excel_export.pager(qs.order_by("-date", "-id"), 30).get_page(request.GET.get("page"))
    live = qs.filter(cancelled_at__isnull=True)
    received = live.filter(direction="RECEIPT").aggregate(s=Sum("amount"))["s"] or ZERO
    paid = live.exclude(direction="RECEIPT").aggregate(s=Sum("amount"))["s"] or ZERO
    return render(request, "billing/payment_list.html", {"page": page, "q": q, "received": received, "paid": paid})


@login_required
@require_POST
def payment_cancel(request, pk):
    payment = get_object_or_404(Payment, pk=pk)
    if not _reason(request):
        return redirect("payment_list")
    try:
        services.cancel_payment(payment, request.user)
        messages.success(request, "Payment cancelled. The bills it settled are unpaid again.")
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
    return redirect("payment_list")


# ---------------------------------------------------------------- stored bills (scans / photos)
ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MB per file


@login_required
def document_list(request):
    qs = Attachment.objects.select_related("party", "invoice")
    q, kind = request.GET.get("q", "").strip(), request.GET.get("kind", "")
    if kind in Attachment.Kind.values:
        qs = qs.filter(kind=kind)
    if q:
        qs = qs.filter(Q(original_name__icontains=q) | Q(title__icontains=q)
                       | Q(party__name__icontains=q) | Q(invoice__number__icontains=q))
    page = excel_export.pager(qs, 24).get_page(request.GET.get("page"))
    return render(request, "billing/document_list.html", {
        "page": page, "q": q, "kind": kind, "kinds": Attachment.Kind.choices})


@login_required
def document_upload(request):
    invoice = None
    if request.GET.get("invoice", "").isdigit():
        invoice = Invoice.objects.select_related("party").filter(pk=request.GET["invoice"]).first()
    initial = {"party": request.GET.get("party", "") or (str(invoice.party_id) if invoice else ""),
               "kind": request.GET.get("kind", ""), "doc_date": localdate().isoformat()}
    if invoice and not initial["kind"]:
        initial["kind"] = "PURCHASE_BILL" if invoice.invoice_type in PURCHASE_TYPES else "SALE_COPY"

    if request.method == "POST":
        files = request.FILES.getlist("files")
        party = Party.objects.filter(pk=request.POST.get("party") or 0).first()
        kind = request.POST.get("kind")
        error = None
        if not files:
            error = "Choose at least one file or take a photo."
        elif kind not in Attachment.Kind.values:
            error = "Choose what kind of document this is."
        else:
            for f in files:
                ext = os.path.splitext(f.name)[1].lower()
                if ext not in ALLOWED_EXT:
                    error = f"{f.name}: only PDF, JPG, PNG or WEBP files are allowed."
                elif f.size > MAX_UPLOAD_BYTES:
                    error = f"{f.name}: file is larger than 15 MB."
                if error:
                    break
        if error:
            messages.error(request, error)
            initial.update({k: request.POST.get(k, "") for k in ("party", "kind", "title", "doc_date", "notes")})
        else:
            doc_date = _parse_date(request.POST.get("doc_date"), localdate())
            for f in files:
                Attachment.objects.create(
                    file=f, original_name=f.name[:255], size_bytes=f.size, kind=kind,
                    title=request.POST.get("title", "").strip(), doc_date=doc_date,
                    party=party or (invoice.party if invoice else None), invoice=invoice,
                    notes=request.POST.get("notes", "").strip(), uploaded_by=request.user)
            messages.success(request, f"Saved {len(files)} file(s).")
            return redirect("invoice_detail", pk=invoice.pk) if invoice else redirect("document_list")

    return render(request, "billing/document_form.html", {
        "parties": Party.objects.filter(is_active=True), "kinds": Attachment.Kind.choices,
        "initial": initial, "invoice": invoice})


@login_required
def document_file(request, pk):
    """Files are NOT public. They are only served to logged-in users through this view."""
    att = get_object_or_404(Attachment, pk=pk)
    return FileResponse(att.file.open("rb"), filename=att.original_name)


# ---------------------------------------------------------------- e-invoice / e-way bill
def _errs(e):
    return "; ".join(e.messages)


@login_required
@require_POST
def invoice_einvoice(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        compliance.generate_einvoice(invoice, request.user)
        messages.success(request, "E-invoice generated.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("invoice_detail", pk=pk)


@login_required
@require_POST
def invoice_irn_cancel(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        compliance.cancel_irn(invoice, request.POST.get("reason", ""),
                              request.POST.get("remarks", "").strip(), request.user)
        messages.success(request, "E-invoice (IRN) cancelled.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("invoice_detail", pk=pk)


@login_required
@require_POST
def invoice_ewb(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    p = request.POST
    try:
        # Transport details are logistics, not accounts, so they may be set after posting.
        invoice.vehicle_no = p.get("vehicle_no", "").strip().upper()
        invoice.transporter_name = p.get("transporter_name", "").strip()
        invoice.transporter_gstin = _clean_transporter_id(p.get("transporter_gstin"))
        invoice.lr_no = p.get("lr_no", "").strip()
        invoice.lr_date = _parse_date(p.get("lr_date"), None)
        try:
            invoice.distance_km = int(p.get("distance_km") or 0)
        except ValueError:
            raise ValidationError("Distance must be a whole number.")
        invoice.save(update_fields=["vehicle_no", "transporter_name", "transporter_gstin",
                                    "lr_no", "lr_date", "distance_km"])
        compliance.generate_ewb(invoice, request.user)
        messages.success(request, "E-way bill generated.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("invoice_detail", pk=pk)


@login_required
@require_POST
def invoice_ewb_cancel(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    try:
        compliance.cancel_ewb(invoice, request.POST.get("reason", ""),
                              request.POST.get("remarks", "").strip(), request.user)
        messages.success(request, "E-way bill cancelled.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("invoice_detail", pk=pk)


# ---------------------------------------------------------------- expenses
DEFAULT_HEADS = [
    "Transportation / Freight", "Loading & Unloading", "Packing Material", "Rent",
    "Salaries & Wages", "Electricity", "Telephone & Internet", "Repairs & Maintenance",
    "Printing & Stationery", "Tea & Refreshments", "Bank Charges", "Ironed Vacuum Table", "Miscellaneous"]


def _ensure_heads():
    if not ExpenseHead.objects.exists():
        for name in DEFAULT_HEADS:
            ExpenseHead.objects.create(name=name)


@login_required
def expense_list(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), today.replace(day=1))
    end = _parse_date(request.GET.get("to"), today)
    head_id = request.GET.get("head", "")
    qs = Expense.objects.select_related("head", "party").prefetch_related("attachments") \
        .filter(date__range=(start, end))
    if head_id.isdigit():
        qs = qs.filter(head_id=head_id)

    if request.GET.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="expenses_{start}_{end}.csv"'
        resp.write("\ufeff")  # so Excel reads it correctly
        w = csv.writer(resp)
        w.writerow(["Date", "Head", "Amount", "GST in amount", "Supplier GSTIN", "Bill no.", "Credit claimed", "Mode",
                        "Paid to / Party", "Reference", "Narration", "Status"])
        for e in qs:
            w.writerow([e.date.isoformat(), e.head.name, e.amount, e.gst_total, e.supplier_gstin, e.bill_no,
                        "Yes" if (e.gst_total and e.itc_eligible) else "No", e.get_mode_display(),
                        e.payee or (e.party.name if e.party else ""), e.reference, e.narration,
                        "Cancelled" if e.cancelled_at else ""])
        return resp

    live = qs.filter(cancelled_at__isnull=True)
    grand_gst = sum((e.gst_total for e in live), ZERO)
    return render(request, "billing/expense_list.html", {
        "grand_gst": grand_gst,
        "expenses": qs, "start": start, "end": end, "head_id": head_id,
        "heads": ExpenseHead.objects.all(),
        "by_head": live.values("head__name").annotate(total=Sum("amount")).order_by("-total"),
        "total": live.aggregate(t=Sum("amount"))["t"] or ZERO,
        "credit_total": sum((e.gst_total for e in live if e.itc_eligible), ZERO)})


@login_required
def expense_new(request):
    _ensure_heads()
    initial = {"date": localdate().isoformat(), "mode": "CASH", "gst_rate": "0"}
    if request.method == "POST":
        p = request.POST
        try:
            try:
                head = ExpenseHead.objects.get(pk=int(p.get("head")), is_active=True)
            except (TypeError, ValueError, ExpenseHead.DoesNotExist):
                raise ValidationError("Choose an expense head.")
            try:
                on_date = date.fromisoformat(p.get("date", ""))
            except ValueError:
                raise ValidationError("Enter a valid date.")
            mode = p.get("mode")
            if mode not in Expense.Mode.values:
                raise ValidationError("Choose how it was paid.")
            party = Party.objects.filter(pk=p.get("party") or 0).first()
            receipt = request.FILES.get("receipt")
            if receipt:
                if os.path.splitext(receipt.name)[1].lower() not in ALLOWED_EXT:
                    raise ValidationError("Receipt must be a PDF, JPG, PNG or WEBP file.")
                if receipt.size > MAX_UPLOAD_BYTES:
                    raise ValidationError("Receipt is larger than 15 MB.")

            expense = services.record_expense(
                head=head, amount=amount, on_date=on_date, mode=mode, party=party,
                payee=p.get("payee", "").strip(), reference=p.get("reference", "").strip(),
                narration=p.get("narration", "").strip(), user=request.user,
                bank=BankAccount.objects.filter(pk=p.get("bank") or 0).first(),
                gst_rate=_num(p.get("gst_rate"), "GST rate"), supplier_gstin=_clean_gstin(p.get("supplier_gstin"), "Supplier GSTIN"),
                bill_no=p.get("bill_no", ""), itc_eligible=not p.get("itc_blocked"),
                division=_division_of(p.get("division")))
            if receipt:
                Attachment.objects.create(
                    file=receipt, original_name=receipt.name[:255], size_bytes=receipt.size,
                    kind="EXPENSE", title=f"{head.name} {amount}", doc_date=on_date,
                    party=party, expense=expense, uploaded_by=request.user)
            messages.success(request, f"Saved expense: {head.name}, {amount}.")
            return redirect("expense_list")
        except ValidationError as e:
            messages.error(request, _errs(e))
            initial.update({k: p.get(k, "") for k in
                            ("date", "head", "amount", "mode", "bank", "party", "payee", "reference", "narration",
                             "gst_rate", "supplier_gstin", "bill_no", "itc_blocked", "division")})
    return render(request, "billing/expense_form.html", {
        "divisions": _divisions(),
        "heads": ExpenseHead.objects.filter(is_active=True),
        "parties": Party.objects.filter(is_active=True), "banks": BankAccount.objects.filter(is_active=True),
        "modes": Expense.Mode.choices, "initial": initial, "gst_rates": ["0", "5", "12", "18", "28"]})


@login_required
@require_POST
def expense_head_add(request):
    name = request.POST.get("name", "").strip()[:100]
    if not name:
        messages.error(request, "Type a name for the new head.")
    elif ExpenseHead.objects.filter(name__iexact=name).exists():
        messages.error(request, f"'{name}' already exists.")
    else:
        ExpenseHead.objects.create(name=name)
        messages.success(request, f"Added head: {name}.")
    return redirect("expense_new")


@login_required
@require_POST
def expense_cancel(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    if not _reason(request):
        return redirect("expense_list")
    try:
        services.cancel_expense(expense, request.user)
        messages.success(request, "Expense cancelled. A reversing ledger entry was made.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("expense_list")


# ---------------------------------------------------------------- reports
@login_required
def reports_home(request):
    return render(request, "billing/reports_home.html")


def ledger_ranges(today):
    """Quick date ranges for ledger pages: [(label, from, to)]."""
    fy = date(today.year if today.month >= 4 else today.year - 1, 4, 1)
    first = today.replace(day=1)
    last_end = first - timedelta(days=1)
    q_start_month = ((today.month - 1) // 3) * 3 + 1
    q_start = date(today.year, q_start_month, 1)
    pq_end = q_start - timedelta(days=1)
    pq_start = date(pq_end.year, ((pq_end.month - 1) // 3) * 3 + 1, 1)
    return [("Today", today, today), ("This month", first, today),
            ("Last month", last_end.replace(day=1), last_end),
            ("This quarter", q_start, today), ("Last quarter", pq_start, pq_end),
            ("This financial year", fy, today),
            ("Last financial year", date(fy.year - 1, 4, 1), fy - timedelta(days=1)),
            ("Last 365 days", today - timedelta(days=365), today),
            ("All dates", date(2000, 1, 1), today)]


def _period_links(today):
    fy = fy_start(today)
    first_this = today.replace(day=1)
    last_month_end = first_this - timedelta(days=1)
    return [("This financial year", fy, today),
            ("Last financial year", date(fy.year - 1, 4, 1), fy - timedelta(days=1)),
            ("This month", first_this, today),
            ("Last month", last_month_end.replace(day=1), last_month_end)]


def _two_sided(left, right):
    """Pair up the two columns of a report (each a list of (label, amount, bold)) and add the totals row."""
    from itertools import zip_longest
    rows = list(zip_longest(left, right, fillvalue=("", None, False)))
    return rows


@login_required
def report_pl(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), fy_start(today))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    r = reports.profit_and_loss(start, end)
    # Left side: costs and expenses (debit). Right side: income (credit). Net profit / loss balances them.
    left = [("Opening stock", r["opening_stock"], False), ("Purchases (net of returns, without GST)", r["purchases"], False)]
    left += [(name, amt, False) for name, amt in r["expenses"]]
    right = [("Sales (net of returns, without GST)", r["sales"], False), ("Closing stock", r["closing_stock"], False)]
    right += [(name, amt, False) for name, amt in r["other_income"]]
    if r["net"] >= 0:
        left.append(("Net profit", r["net"], True))
    else:
        right.append(("Net loss", -r["net"], True))
    total_left = sum((x[1] for x in left), ZERO)
    total_right = sum((x[1] for x in right), ZERO)
    return render(request, "billing/report_pl.html", {
        "r": r, "start": start, "end": end, "rows": _two_sided(left, right),
        "total_left": total_left, "total_right": total_right,
        "company": request.company, "periods": _period_links(today)})


@login_required
def report_bs(request):
    today = localdate()
    as_on = _parse_date(request.GET.get("on"), today)
    services.sync_opening_control()
    r = reports.balance_sheet(as_on)
    detail = request.GET.get("detail") == "1"
    left = [(name, amt, False) for name, amt in r["capital"]]
    left += [("Profit of earlier years", r["retained"], False), ("Profit for this financial year", r["current"], False),
             ("Sundry creditors (we owe)", r["total_creditors"], True)]
    if detail:
        left += [("   " + name, amt, False) for name, amt in r["creditors"]]
    left += [(name, amt, False) for name, amt in r["liabilities"]]
    right = [("Closing stock", r["stock"], False), ("Sundry debtors (they owe us)", r["total_debtors"], True)]
    if detail:
        right += [("   " + name, amt, False) for name, amt in r["debtors"]]
    if r["loans"]:
        right += [("Loans & Advances (Asset)", r["total_loans"], True)]
        right += [("   " + name, amt, False) for name, amt in r["loans"]]
    if r["misc"]:
        right += [("Miscellaneous Expenditure (Asset)", r["total_misc"], True)]
        right += [("   " + name, amt, False) for name, amt in r["misc"]]
    right += [(name, amt, False) for name, amt in r["assets"]]
    return render(request, "billing/report_bs.html", {
        "r": r, "as_on": as_on, "company": request.company, "rows": _two_sided(left, right), "detail": detail,
        "fy_end": date(fy_start(today).year + 1, 3, 31),
        "last_fy_end": fy_start(today) - timedelta(days=1), "today": today})


@login_required
def report_tb(request):
    today = localdate()
    as_on = _parse_date(request.GET.get("on"), today)
    services.sync_opening_control()
    from . import trial_tree
    return render(request, "billing/report_tb.html", {
        "r": trial_tree.build(as_on), "as_on": as_on, "today": today, "company": request.company})


@login_required
def stock_value(request):
    if request.method == "POST":
        try:
            amount = _num(request.POST.get("amount"), "Stock value")
            if amount < 0:
                raise ValidationError("Stock value cannot be negative.")
            on_date = date.fromisoformat(request.POST.get("date", ""))
            if request.POST.get("kind") == "OPENING":      # opening stock of the year that contains this date = value on the day before it starts
                on_date = fy_start(on_date) - timedelta(days=1)
        except ValueError:
            messages.error(request, "Enter a valid date.")
        except ValidationError as e:
            messages.error(request, _errs(e))
        else:
            StockValue.objects.create(date=on_date, amount=amount, created_by=request.user,
                                      note=request.POST.get("note", "").strip()[:200])
            messages.success(request, f"Saved {'opening' if request.POST.get('kind') == 'OPENING' else 'closing'} stock {amount} as on {on_date:%d-%m-%Y}.")
            return redirect("stock_value")
    return render(request, "billing/stock_value.html", {
        "opening_on": fy_start(localdate()) - timedelta(days=1),
        "opening_value": reports.stock_at(fy_start(localdate()) - timedelta(days=1)),
        "closing_value": reports.stock_at(localdate()),
        "values": StockValue.objects.all()[:30], "today": localdate(), "fy_start": fy_start(localdate()),
        "tracking": stock_book.enabled()})


# ---------------------------------------------------------------- companies
@login_required
@require_POST
def company_switch(request):
    """Change the company the user is working in (only among the ones they may open)."""
    chosen = request.POST.get("company", "")
    company = next((c for c in request.companies if str(c.pk) == chosen), None)
    if company is None:
        messages.error(request, "You do not have access to that company.")
    else:
        request.session["company_id"] = company.pk
        messages.success(request, f"Now working in {company.name}.")
    # A bill or party of the old company does not exist in the new one, so always go home.
    return redirect("dashboard")


@login_required
def company_new(request):
    if not request.user.is_superuser:
        messages.error(request, "Only an administrator can add a company.")
        return redirect("dashboard")
    form = {k: "" for k in ("name", "gstin", "state_code", "address_line", "city", "pincode", "phone", "email")}
    if request.method == "POST":
        form = {k: request.POST.get(k, "").strip() for k in form}
        form["gstin"] = form["gstin"].upper()
        problems = []
        if len(form["name"]) < 2:
            problems.append("Enter the company name.")
        if not GSTIN_RE.match(form["gstin"]):
            problems.append("GSTIN is not valid (15 characters, e.g. 36ABCDE1234F1Z5).")
        elif gstin_check.error_for(form["gstin"]):
            problems.append("GSTIN: " + gstin_check.error_for(form["gstin"]))
        elif form["gstin"][:2] != form["state_code"]:
            problems.append("The state must match the first 2 digits of the GSTIN.")
        if form["state_code"] not in dict(STATES):
            problems.append("Choose the state.")
        if not form["address_line"] or len(form["city"]) < 3 or not (form["pincode"].isdigit() and len(form["pincode"]) == 6):
            problems.append("Address, city (3+ letters) and a 6-digit pincode are needed.")
        if problems:
            for p in problems:
                messages.error(request, p)
        else:
            company = Company.objects.create(**form)
            company.users.add(request.user)
            request.session["company_id"] = company.pk
            messages.success(request, f"Company '{company.name}' created. You are now working in it.")
            return redirect("dashboard")
    return render(request, "billing/company_form.html", {"form": form, "states": STATES})


# ---------------------------------------------------------------- items, sizes / colours and barcodes
def _variant_qty():
    """{variant_id: quantity in stock} from the stock book."""
    return {r["variant_id"]: r["q"] for r in
            StockMovement.objects.filter(variant__isnull=False).values("variant_id").annotate(q=Sum("qty"))}


def _barcode_taken(code, exclude_pk=None):
    qs = ItemVariant.objects.filter(item__in=Item.objects.all(), barcode=code)
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.exists()


def _make_barcode(variant):
    if not variant.barcode:
        variant.barcode = barcodes.for_number(variant.pk)
        variant.save(update_fields=["barcode"])


@login_required
def item_list(request):
    q = request.GET.get("q", "").strip()
    items = Item.objects.filter(is_active=True).prefetch_related("variants")
    if q:
        items = items.filter(Q(name__icontains=q) | Q(design_no__icontains=q) | Q(hsn_code__icontains=q))
    return render(request, "billing/item_list.html", {"items": items, "q": q})


@login_required
def item_new(request):
    initial = {"unit": "PCS", "gst_rate": "5", "sale_price": "0", "purchase_price": "0"}
    if request.method == "POST":
        p = request.POST
        initial.update({k: p.get(k, "") for k in ("name", "design_no", "hsn_code", "unit", "gst_rate", "sale_price", "purchase_price")})
        try:
            name = p.get("name", "").strip()
            if len(name) < 2:
                raise ValidationError("Type the item name.")
            if p.get("unit") not in Item.Unit.values:
                raise ValidationError("Choose the unit.")
            item = Item(name=name, design_no=p.get("design_no", "").strip(), hsn_code=p.get("hsn_code", ""),
                        unit=p.get("unit"), gst_rate=_num(p.get("gst_rate"), "GST rate"),
                        sale_price=_num(p.get("sale_price"), "Sale price"),
                        purchase_price=_num(p.get("purchase_price"), "Purchase price"))
            item.clean()
            item.save()
            messages.success(request, f"Added {item}. Now add its sizes and colours.")
            return redirect("item_variants", pk=item.pk)
        except ValidationError as e:
            messages.error(request, _errs(e))
    return render(request, "billing/item_new.html", {"initial": initial, "units": Item.Unit.choices})


@login_required
def item_variants(request, pk):
    item = get_object_or_404(Item, pk=pk)
    qty = _variant_qty()
    rows = [{"v": v, "qty": qty.get(v.pk, ZERO), "ean": barcodes.is_ean13(v.barcode)} for v in item.variants.all()]
    return render(request, "billing/item_variants.html", {"item": item, "rows": rows})


@login_required
@require_POST
def variant_add(request, pk):
    item = get_object_or_404(Item, pk=pk)
    size, color = request.POST.get("size", "").strip()[:20], request.POST.get("color", "").strip()[:40]
    code = request.POST.get("barcode", "").strip()[:50]
    if not (size or color):
        messages.error(request, "Type a size or a colour.")
    elif item.variants.filter(size__iexact=size, color__iexact=color).exists():
        messages.error(request, "That size and colour already exists for this item.")
    else:
        if code:
            code = barcodes.normalize(code) or code
        if code and _barcode_taken(code):
            messages.error(request, f"The barcode {code} is already used by another variant.")
            return redirect("item_variants", pk=item.pk)
        v = ItemVariant.objects.create(item=item, size=size, color=color, barcode=code)
        _make_barcode(v)
        messages.success(request, f"Added {v.label}, barcode {v.barcode}.")
    return redirect("item_variants", pk=item.pk)


@login_required
@require_POST
def variant_bulk(request, pk):
    """Sizes x colours in one go: 'S, M, L' and 'Red, Blue' make six variants."""
    item = get_object_or_404(Item, pk=pk)
    split = lambda t: [x.strip() for x in t.replace("\n", ",").split(",") if x.strip()]
    sizes, colors = split(request.POST.get("sizes", "")), split(request.POST.get("colors", ""))
    if not sizes and not colors:
        messages.error(request, "Type the sizes and/or colours, separated by commas.")
        return redirect("item_variants", pk=item.pk)
    made = 0
    for size in sizes or [""]:
        for color in colors or [""]:
            if len(item.variants.filter(size__iexact=size, color__iexact=color)) or made >= 200:
                continue
            _make_barcode(ItemVariant.objects.create(item=item, size=size[:20], color=color[:40]))
            made += 1
    messages.success(request, f"Added {made} variant(s) with barcodes.")
    return redirect("item_variants", pk=item.pk)


@login_required
@require_POST
def variant_barcodes(request, pk):
    item = get_object_or_404(Item, pk=pk)
    n = 0
    for v in item.variants.filter(barcode=""):
        _make_barcode(v)
        n += 1
    messages.success(request, f"Made {n} barcode(s).")
    return redirect("item_variants", pk=item.pk)


@login_required
@require_POST
def variant_delete(request, pk, vid):
    item = get_object_or_404(Item, pk=pk)
    v = get_object_or_404(ItemVariant, pk=vid, item=item)
    if InvoiceLine.objects.filter(variant=v).exists() or StockMovement.objects.filter(variant=v).exists():
        v.is_active = False
        v.save(update_fields=["is_active"])
        messages.success(request, f"{v.label} has been used in bills, so it was hidden instead of deleted.")
    else:
        v.delete()
        messages.success(request, "Removed.")
    return redirect("item_variants", pk=item.pk)


@login_required
def barcode_labels(request):
    """A printable sheet of labels: barcode, item, size / colour and price."""
    ids = request.GET.getlist("item")
    items = Item.objects.filter(is_active=True)
    if ids:
        items = items.filter(pk__in=[i for i in ids if i.isdigit()])
    try:
        copies = max(1, min(int(request.GET.get("copies", 1)), 100))
    except ValueError:
        copies = 1
    labels, skipped = [], []
    for it in items.prefetch_related("variants"):
        for v in it.variants.all():
            if not v.is_active:
                continue
            if not barcodes.is_ean13(v.barcode):
                skipped.append(f"{it} {v.label}")
                continue
            svg = barcodes.svg(v.barcode, bar_width=1.5, height=48)
            labels.extend([{"item": it, "v": v, "svg": svg}] * copies)
    return render(request, "billing/barcode_labels.html", {"labels": labels, "skipped": skipped, "copies": copies,
                                                            "item_ids": ids})


@login_required
def barcode_lookup(request):
    """Used by the bill form: scan or type a barcode and get the item and size / colour back."""
    code = request.GET.get("code", "").strip()
    code = barcodes.normalize(code) or code
    v = (ItemVariant.objects.filter(item__in=Item.objects.filter(is_active=True), barcode=code, is_active=True)
         .select_related("item").first()) if code else None
    if v is None:
        return JsonResponse({"found": False})
    return JsonResponse({"found": True, "item": v.item_id, "variant": v.pk, "label": v.label})


@login_required
def stock_variants(request):
    q = request.GET.get("q", "").strip()
    qty = _variant_qty()
    variants = ItemVariant.objects.filter(item__in=Item.objects.filter(is_active=True), is_active=True).select_related("item")
    if q:
        variants = variants.filter(Q(item__name__icontains=q) | Q(item__design_no__icontains=q) | Q(size__icontains=q)
                                   | Q(color__icontains=q) | Q(barcode__icontains=q))
    rows = [{"v": v, "qty": qty.get(v.pk, ZERO)} for v in variants.order_by("item__name", "size", "color")]
    return render(request, "billing/stock_variants.html", {
        "rows": rows, "q": q, "tracking": stock_book.enabled(), "total": sum((r["qty"] for r in rows), ZERO)})


# ---------------------------------------------------------------- team: who can do what in this company
def _role_of(company, user):
    if user.is_superuser:
        return permissions.OWNER
    row = CompanyRole.objects.filter(company=company, user=user).first()
    return row.role if row else permissions.OWNER


@login_required
def team_list(request):
    c = request.company
    members = [{"user": u, "role": _role_of(c, u), "me": u.pk == request.user.pk}
               for u in c.users.order_by("username")]
    return render(request, "billing/team.html", {"members": members, "roles": permissions.ROLES, "company": c})


def _owner_count(company, excluding=None):
    n = 0
    for u in company.users.all():
        if excluding is not None and u.pk == excluding:
            continue
        if _role_of(company, u) == permissions.OWNER:
            n += 1
    return n


@login_required
@require_POST
def team_add(request):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.password_validation import validate_password
    User = get_user_model()
    c = request.company
    username = request.POST.get("username", "").strip()
    password = request.POST.get("password", "")
    role = request.POST.get("role", "")
    try:
        if role not in dict(permissions.ROLES):
            raise ValidationError("Choose a role.")
        user = User.objects.filter(username__iexact=username).first()
        if user is None:
            if not username or len(username) > 150:
                raise ValidationError("Type a username.")
            validate_password(password)
            user = User.objects.create_user(username=username, password=password)
            made = " (new login created)"
        else:
            made = " (existing login)"
        c.users.add(user)
        CompanyRole.objects.update_or_create(company=c, user=user, defaults={"role": role})
        messages.success(request, f"{user.username} can now work in {c.name} as {dict(permissions.ROLES)[role].split(' (')[0]}{made}.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("team_list")


@login_required
@require_POST
def team_update(request, pk):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.password_validation import validate_password
    c = request.company
    user = get_object_or_404(c.users, pk=pk)
    role = request.POST.get("role", "")
    new_password = request.POST.get("password", "")
    try:
        if role not in dict(permissions.ROLES):
            raise ValidationError("Choose a role.")
        if user.is_superuser and role != permissions.OWNER:
            raise ValidationError("An administrator is always an owner.")
        if role != permissions.OWNER and _role_of(c, user) == permissions.OWNER and _owner_count(c, excluding=user.pk) == 0:
            raise ValidationError("There must be at least one owner in this company.")
        if new_password:
            validate_password(new_password, user)
            user.set_password(new_password)
            user.save()
        CompanyRole.objects.update_or_create(company=c, user=user, defaults={"role": role})
        messages.success(request, f"Updated {user.username}.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("team_list")


@login_required
@require_POST
def team_remove(request, pk):
    c = request.company
    user = get_object_or_404(c.users, pk=pk)
    if user.pk == request.user.pk:
        messages.error(request, "You cannot remove yourself.")
    elif _role_of(c, user) == permissions.OWNER and _owner_count(c, excluding=user.pk) == 0:
        messages.error(request, "There must be at least one owner in this company.")
    else:
        c.users.remove(user)
        CompanyRole.objects.filter(company=c, user=user).delete()
        messages.success(request, f"{user.username} no longer has access to {c.name}.")
    return redirect("team_list")


# ---------------------------------------------------------------- stock
@login_required
def stock_list(request):
    as_on = _parse_date(request.GET.get("on"), localdate())
    q = request.GET.get("q", "").strip()
    summ = stock_book.summary(as_on)
    items = Item.objects.filter(is_active=True)
    if q:
        items = items.filter(Q(name__icontains=q) | Q(design_no__icontains=q) | Q(hsn_code__icontains=q))
    rows = []
    for it in items:
        s = summ.get(it.id)
        rows.append({"item": it, "qty": s["qty"] if s else ZERO,
                     "avg": s["avg_cost"] if s and s["avg_cost"] is not None else it.purchase_price,
                     "value": s["value"] if s else ZERO})
    return render(request, "billing/stock_list.html", {
        "rows": rows, "as_on": as_on, "q": q, "tracking": stock_book.enabled(),
        "total": sum((r["qty"] for r in rows), ZERO),
        "negative": sum(1 for r in rows if r["qty"] < 0)})


@login_required
def stock_item(request, pk):
    item = get_object_or_404(Item, pk=pk)
    moves = list(StockMovement.objects.filter(item=item).select_related("invoice"))
    balances = stock_calc.running_balance([(m.date, m.qty) for m in moves])
    return render(request, "billing/stock_item.html", {
        "item": item, "rows": list(zip(moves, balances)), "tracking": stock_book.enabled(),
        "closing": balances[-1] if balances else Decimal("0")})


@login_required
def stock_adjust(request):
    """Add an opening-stock / adjustment entry, or (?edit=<id>) change one."""
    editing = None
    eid = request.POST.get("id") if request.method == "POST" else request.GET.get("edit")
    if eid and str(eid).isdigit():
        editing = StockMovement.objects.filter(pk=eid, kind__in=("OPENING", "ADJUSTMENT"), invoice__isnull=True).first()
    initial = {"date": localdate().isoformat(), "kind": request.GET.get("kind", "OPENING")}
    if editing and request.method == "GET":
        initial = {"date": editing.date.isoformat(), "kind": editing.kind, "item": str(editing.item_id),
                   "qty": f"{editing.qty:f}", "unit_cost": f"{editing.unit_cost:f}", "note": editing.note}
    if request.method == "POST":
        p = request.POST
        try:
            try:
                item = Item.objects.get(pk=int(p.get("item")))
            except (TypeError, ValueError, Item.DoesNotExist):
                raise ValidationError("Choose an item.")
            kind = p.get("kind")
            if kind not in ("OPENING", "ADJUSTMENT"):
                raise ValidationError("Choose opening stock or adjustment.")
            qty, cost = _num(p.get("qty"), "Quantity"), _num(p.get("unit_cost"), "Cost")
            try:
                on_date = date.fromisoformat(p.get("date", ""))
            except ValueError:
                raise ValidationError("Enter a valid date.")
            amount = _num(p.get("amount"), "Amount")
            if qty == 0:
                raise ValidationError("Quantity cannot be zero.")
            if kind == "OPENING":
                if qty < 0 or cost < 0:
                    raise ValidationError("Opening stock needs a positive quantity.")
            else:
                cost = Decimal("0")  # adjustments are valued at the average cost
            with transaction.atomic():
                if editing:
                    services.assert_unlocked(on_date, editing.date)
                    old_item = editing.item
                    editing.item, editing.date, editing.qty, editing.kind = item, on_date, qty, kind
                    editing.unit_cost, editing.note = cost, p.get("note", "").strip()[:200]
                    editing.save()
                    if stock_book.enabled():
                        stock_book.check_no_negative({item.pk, old_item.pk})
                else:
                    services.assert_unlocked(on_date)
                    StockMovement.objects.create(item=item, date=on_date, qty=qty, kind=kind, unit_cost=cost,
                                                 note=p.get("note", "").strip()[:200], created_by=request.user)
                    if stock_book.enabled():
                        stock_book.check_no_negative({item.pk})
            messages.success(request, f"Saved {kind.lower()} for {item.name}.")
            return redirect("stock_item", pk=item.pk)
        except ValidationError as e:
            messages.error(request, _errs(e))
            initial.update({k: p.get(k, "") for k in ("item", "kind", "date", "qty", "unit_cost", "amount", "note")})
    return render(request, "billing/stock_form.html", {
        "items": Item.objects.filter(is_active=True), "initial": initial, "editing": editing})


@login_required
@require_POST
def stock_move_delete(request, pk):
    move = get_object_or_404(StockMovement, pk=pk, kind__in=("OPENING", "ADJUSTMENT"), invoice__isnull=True)
    if not _reason(request):
        return redirect("stock_item", pk=move.item_id)
    item_id = move.item_id
    try:
        with transaction.atomic():
            services.assert_unlocked(move.date)
            move.delete()
            if stock_book.enabled():
                stock_book.check_no_negative({item_id})
        messages.success(request, "Entry deleted.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("stock_item", pk=item_id)


@login_required
@require_POST
def stock_toggle(request):
    if not request.user.is_staff:
        messages.error(request, "Only staff can change this setting.")
        return redirect("stock_list")
    company = request.company
    company.track_stock = not company.track_stock
    company.save(update_fields=["track_stock"])
    if company.track_stock:
        count = stock_book.rebuild()
        messages.success(request, f"Stock tracking is ON. Built the stock book from {count} posted bill(s).")
    else:
        messages.success(request, "Stock tracking is OFF. Reports use the stock value you type in.")
    return redirect("stock_list")


@login_required
@require_POST
def stock_rebuild(request):
    count = stock_book.rebuild()
    messages.success(request, f"Rebuilt the stock book from {count} posted bill(s). Opening stock and adjustments were kept.")
    return redirect("stock_list")


# ---------------------------------------------------------------- profit by item / customer
@login_required
def report_profit(request, by):
    today = localdate()
    start = _parse_date(request.GET.get("from"), fy_start(today))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    result = reports.profit_by(start, end, "item" if by == "item" else "party")
    label = "item" if by == "item" else "customer"

    if request.GET.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="profit_by_{label}_{start}_{end}.csv"'
        resp.write("\ufeff")
        w = csv.writer(resp)
        w.writerow([label.title(), "Quantity", "Sales (ex GST)", "Cost", "Profit", "Margin %"])
        for r in result["rows"]:
            w.writerow([r["name"], r["qty"], r["sales"], r["cost"], r["profit"], r["margin"] if r["margin"] is not None else ""])
        return resp

    return render(request, "billing/report_profit.html", {
        "r": result, "by": by, "label": label, "start": start, "end": end,
        "periods": _period_links(today), "tracking": stock_book.enabled(), "company": request.company})


# ---------------------------------------------------------------- receivable / payable ageing
@login_required
def report_ageing(request):
    kind = "payable" if request.GET.get("kind") == "payable" else "receivable"
    today = localdate()
    per_party = {}
    bills = Invoice.objects.filter(invoice_type="PURCHASE" if kind == "payable" else "SALE", status="POSTED") \
        .select_related("party").order_by("date", "id")
    for inv in bills:
        due = services.invoice_outstanding(inv)
        if due <= 0:
            continue
        p = per_party.setdefault(inv.party_id, {"party": inv.party, "cols": [ZERO] * 4, "total": ZERO, "oldest": inv.date})
        p["cols"][age_bucket((today - inv.date).days)] += due
        p["total"] += due
    direction = "PAYMENT" if kind == "payable" else "RECEIPT"
    for p in Party.objects.filter(is_active=True, opening_balance__gt=0):
        if (p.is_creditor) != (kind == "payable"):
            continue
        op = services.opening_outstanding(p, direction)
        if op > 0:
            r = per_party.setdefault(p.pk, {"party": p, "cols": [ZERO] * 4, "total": ZERO, "oldest": None})
            r["opening"] = op
            r["total"] += op
    for r in per_party.values():
        r.setdefault("opening", ZERO)
    rows = sorted(per_party.values(), key=lambda r: -r["total"])
    return render(request, "billing/report_ageing.html", {
        "opening_total": sum((r["opening"] for r in rows), ZERO),
        "rows": rows, "kind": kind, "labels": AGE_LABELS, "today": today,
        "col_totals": [sum((r["cols"][i] for r in rows), ZERO) for i in range(4)],
        "grand": sum((r["total"] for r in rows), ZERO)})


# ---------------------------------------------------------------- GST returns
def _month(request):
    today = localdate()
    try:
        y, m = (int(x) for x in request.GET.get("month", "").split("-"))
        date(y, m, 1)
    except ValueError:
        y, m = today.year, today.month
    return y, m


def _need_openpyxl(request):
    try:
        import openpyxl  # noqa: F401
        return True
    except ImportError:
        messages.error(request, "Excel export needs one more package. In the terminal run: pip install openpyxl  and restart the server.")
        return False


def _download(content, filename, content_type):
    resp = HttpResponse(content, content_type=content_type)
    resp["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@login_required
def gst_home(request):
    y, m = _month(request)
    data = gst_returns.gstr1(y, m, request.company)
    tables = [("4", "B2B invoices", "b2b", 1), ("5", "B2C large invoices", "b2cl", 1),
              ("7", "B2C small (net of returns)", "b2cs", 1), ("9B", "Credit notes, registered", "cdnr", -1),
              ("9B", "Credit notes, unregistered", "cdnur", -1)]
    summary = [{"no": no, "title": title, "rows": len(data[key]),
                **{k: sum((r[k] for r in data[key]), ZERO) for k in gstr_calc.TAX}} for no, title, key, _ in tables]
    return render(request, "billing/gst_home.html", {
        "d": data, "summary": summary, "month": f"{y}-{m:02d}", "label": date(y, m, 1).strftime("%B %Y"),
        "company": request.company})


@login_required
def gstr1_xlsx(request):
    if not _need_openpyxl(request):
        return redirect("gst_home")
    y, m = _month(request)
    c = request.company
    data = gst_returns.gstr1(y, m, c)
    content = gst_excel.gstr1_workbook(data, c.name, c.gstin, date(y, m, 1).strftime("%B %Y"))
    return _download(content, f"GSTR1_{c.gstin}_{m:02d}{y}.xlsx", XLSX)


@login_required
def gstr1_json(request):
    y, m = _month(request)
    c = request.company
    data = gst_returns.gstr1(y, m, c)
    payload = gstr_calc.gstr1_json(data, c.gstin, f"{m:02d}{y}")
    return _download(json.dumps(payload, indent=1), f"GSTR1_{c.gstin}_{m:02d}{y}.json", "application/json")


@login_required
def gstr3b_view(request):
    y, m = _month(request)
    return render(request, "billing/gstr3b.html", {
        "t": gst_returns.gstr3b(y, m, request.company), "month": f"{y}-{m:02d}",
        "label": date(y, m, 1).strftime("%B %Y"), "company": request.company,
        "states": dict(STATES)})


@login_required
def gstr3b_xlsx(request):
    if not _need_openpyxl(request):
        return redirect("gstr3b")
    y, m = _month(request)
    c = request.company
    content = gst_excel.gstr3b_workbook(gst_returns.gstr3b(y, m, c), c.name, c.gstin, date(y, m, 1).strftime("%B %Y"))
    return _download(content, f"GSTR3B_{c.gstin}_{m:02d}{y}.xlsx", XLSX)


# ---------------------------------------------------------------- GST: yearly summary
@login_required
def gst_year(request):
    today = localdate()
    default = today.year if today.month >= 4 else today.year - 1
    try:
        fy = int(request.GET.get("fy", default))
    except ValueError:
        fy = default
    rows = gst_returns.year_rows(fy, request.company)
    totals = {k: sum((r[k] for r in rows), ZERO) for k in ("taxable", "output_tax", "itc_new", "cash")}
    return render(request, "billing/gst_year.html", {
        "rows": rows, "totals": totals, "fy": fy, "fy_label": f"{fy}-{str(fy + 1)[-2:]}",
        "years": range(default - 3, default + 1), "company": request.company})


# ---------------------------------------------------------------- GST: paying the tax (set-off entries)
@login_required
def gst_pay(request):
    y, m = _month(request)
    start, end = gst_returns.month_bounds(y, m)
    as_on = _parse_date(request.GET.get("as_on"), end)
    if request.method == "POST":
        try:
            as_on = date.fromisoformat(request.POST.get("as_on", ""))
            on_date = date.fromisoformat(request.POST.get("date", ""))
            mode = request.POST.get("mode", "BANK")
            if mode not in ("CASH", "BANK", "UPI", "CHEQUE"):
                raise ValidationError("Choose how the tax was paid.")
            s = services.record_gst_settlement(
                as_on, on_date, mode=mode, bank=BankAccount.objects.filter(pk=request.POST.get("bank") or 0).first(),
                reference=request.POST.get("reference", "").strip(), user=request.user,
                old_dues=_num(request.POST.get("old_dues"), "Earlier GST dues"))
            messages.success(request, f"GST payment recorded: credit used {s.itc_used}, paid {s.cash_paid}.")
            return redirect("gst_pay")
        except ValueError:
            messages.error(request, "Enter valid dates.")
        except ValidationError as e:
            messages.error(request, _errs(e))
    liability, credit, plan = services.gst_position(as_on)
    old_owed = max(-services.account_balance(services.system_account("GST_PAYABLE"), as_on), ZERO)
    return render(request, "billing/gst_pay.html", {
        "old_owed": old_owed,
        "as_on": as_on, "liability": liability, "credit": credit, "plan": plan, "today": localdate(),
        "banks": BankAccount.objects.filter(is_active=True), "month": f"{y}-{m:02d}",
        "history": GstSettlement.objects.all()[:20], "company": request.company})


@login_required
@require_POST
def gst_pay_cancel(request, pk):
    s = get_object_or_404(GstSettlement, pk=pk)
    try:
        services.cancel_gst_settlement(s, request.user)
        messages.success(request, "GST payment cancelled. A reversing entry was made.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("gst_pay")


# ---------------------------------------------------------------- GST: GSTR-2B reconciliation
def _read_2b_file(f):
    """Returns (return_period, docs) from an uploaded GSTR-2B .json or .xlsx file."""
    name = f.name.lower()
    if name.endswith(".json"):
        try:
            return gstr2b_calc.parse_json(json.loads(f.read().decode("utf-8-sig")))
        except (ValueError, AttributeError, TypeError):
            raise ValidationError("This is not a GSTR-2B JSON file from the GST portal.")
    if name.endswith(".xlsx"):
        try:
            import openpyxl
        except ImportError:
            raise ValidationError("Excel files need one more package. Run: pip install openpyxl  and restart the server.")
        try:
            wb = openpyxl.load_workbook(f, read_only=True, data_only=True)
        except Exception:
            raise ValidationError("Could not open this Excel file.")
        sheets = {ws.title: [tuple(r) for r in ws.iter_rows(values_only=True)] for ws in wb.worksheets}
        return "", gstr2b_calc.parse_sheets(sheets)      # the month is then taken from the form
    raise ValidationError("Upload the .json or .xlsx file downloaded from the GST portal.")


@login_required
def gstr2b_list(request):
    y, m = _month(request)
    if request.method == "POST":
        f = request.FILES.get("file")
        try:
            if not f:
                raise ValidationError("Choose the GSTR-2B file.")
            if f.size > MAX_UPLOAD_BYTES:
                raise ValidationError("The file is larger than 15 MB.")
            period, docs = _read_2b_file(f)
            if not docs:
                raise ValidationError("No supplier invoices were found in this file.")
            if not period:
                period = request.POST.get("month", "").replace("-", "")
                if len(period) == 6 and period[:4].isdigit():
                    period = period[4:] + period[:4]        # YYYYMM -> MMYYYY
            if not (len(period) == 6 and period.isdigit() and 1 <= int(period[:2]) <= 12):
                raise ValidationError("Choose the return month for this file.")
            up = Gstr2bUpload.objects.create(
                return_period=period, file_name=f.name[:255], source="JSON" if f.name.lower().endswith("json") else "EXCEL",
                docs=gst_returns.docs_to_json(docs), uploaded_by=request.user)
            messages.success(request, f"Loaded {len(docs)} supplier document(s) for {period[:2]}-{period[2:]}.")
            return redirect("gstr2b_detail", pk=up.pk)
        except ValidationError as e:
            messages.error(request, _errs(e))
    return render(request, "billing/gstr2b_list.html", {
        "uploads": Gstr2bUpload.objects.all(), "month": f"{y}-{m:02d}", "company": request.company})


@login_required
def gstr2b_detail(request, pk):
    up = get_object_or_404(Gstr2bUpload, pk=pk)
    results, summary, start, end = gst_returns.reconcile_2b(up)
    status = request.GET.get("status", "")
    shown = [r for r in results if not status or r["status"] == status]
    if request.GET.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="GSTR2B_recon_{up.return_period}.csv"'
        resp.write("\ufeff")
        w = csv.writer(resp)
        w.writerow(["Result", "Supplier GSTIN", "Supplier", "Bill no.", "Date", "Books taxable", "Books GST",
                    "2B taxable", "2B GST", "ITC availability in 2B"])
        for r in shown:
            b, g = r["book"], r["gst"]
            one = b or g
            w.writerow([gstr2b_calc.STATUS_LABEL[r["status"]], one["gstin"], one["name"], one["number"], one["date"] or "",
                        b["taxable"] if b else "", (b["igst"] + b["cgst"] + b["sgst"]) if b else "",
                        g["taxable"] if g else "", (g["igst"] + g["cgst"] + g["sgst"]) if g else "",
                        g["itc"] if g else ""])
        return resp
    return render(request, "billing/gstr2b_detail.html", {
        "up": up, "results": shown, "summary": summary, "status": status, "start": start, "end": end,
        "labels": gstr2b_calc.STATUS_LABEL, "status_order": gstr2b_calc.ORDER, "company": request.company})


@login_required
@require_POST
def gstr2b_delete(request, pk):
    get_object_or_404(Gstr2bUpload, pk=pk).delete()
    messages.success(request, "Removed the uploaded GSTR-2B file.")
    return redirect("gstr2b_list")


# ---------------------------------------------------------------- banking: books, contra, reconciliation
@login_required
def banking_home(request):
    today = localdate()
    cash = services.system_account("CASH")
    services.default_bank()
    banks = [{"bank": b, "balance": services.account_balance(b.account)}
             for b in BankAccount.objects.filter(is_active=True)]
    pending = PostDatedCheque.objects.filter(status="PENDING")
    due = pending.filter(cheque_date__lte=today + timedelta(days=7)).select_related("party")
    return render(request, "billing/banking_home.html", {
        "cash_balance": services.account_balance(cash), "banks": banks, "due": due, "today": today,
        "pending_in": pending.filter(direction="RECEIVED").aggregate(t=Sum("amount"))["t"] or ZERO,
        "pending_out": pending.filter(direction="ISSUED").aggregate(t=Sum("amount"))["t"] or ZERO})


@login_required
def bank_new(request):
    form = {"name": "", "bank_name": "", "account_no": "", "ifsc": "", "branch": "", "opening_balance": "", "opening_side": "DR"}
    if request.method == "POST":
        form = {k: request.POST.get(k, "").strip() for k in form}
        try:
            if not form["name"]:
                raise ValidationError("Give the bank account a name.")
            opening = _num(form["opening_balance"], "Opening balance")
            if opening < 0:
                raise ValidationError("Opening balance cannot be negative. Use CR for an overdraft.")
            services.default_bank()   # keeps the original bank ledger as a bank before adding another
            BankAccount.objects.create(
                name=form["name"], bank_name=form["bank_name"], account_no=form["account_no"],
                ifsc=form["ifsc"].upper(), branch=form["branch"], opening_balance=opening,
                opening_side="CR" if form["opening_side"] == "CR" else "DR")
            messages.success(request, f"Added bank account {form['name']}.")
            return redirect(safe_next(request) or "banking_home")
        except ValidationError as e:
            messages.error(request, _errs(e))
    return render(request, "billing/bank_form.html", {"form": form})


@login_required
def bank_edit(request, pk):
    """Change a bank account's printed details (name, number, IFSC, branch). Balances are not touched."""
    bank = get_object_or_404(BankAccount, pk=pk)
    form = {"name": bank.name, "bank_name": bank.bank_name, "account_no": bank.account_no,
            "ifsc": bank.ifsc, "branch": bank.branch,
            "opening_balance": str(bank.opening_balance), "opening_side": bank.opening_side}
    if request.method == "POST":
        form = {k: request.POST.get(k, "").strip() for k in form}
        try:
            if not form["name"]:
                raise ValidationError("Give the bank account a name.")
            opening = _num(form["opening_balance"], "Opening balance")
            if opening < 0:
                raise ValidationError("Opening balance cannot be negative. Use CR for an overdraft.")
            side = "CR" if form["opening_side"] == "CR" else "DR"
            if (opening, side) != (bank.opening_balance, bank.opening_side) and request.company.books_locked_till:
                raise ValidationError("The books are locked. Unlock them (Accounts > Year-end lock) before changing an opening balance.")
            bank.name, bank.bank_name, bank.account_no = form["name"], form["bank_name"], form["account_no"]
            bank.ifsc, bank.branch = form["ifsc"].upper(), form["branch"]
            bank.opening_balance, bank.opening_side = opening, side
            bank.save()
            messages.success(request, f"Saved {bank.name}.")
            return redirect(safe_next(request) or "banking_home")
        except ValidationError as e:
            messages.error(request, _errs(e))
    return render(request, "billing/bank_form.html", {"form": form, "edit": bank})


def _book(request, account, title, bank=None):
    today = localdate()
    start = _parse_date(request.GET.get("from"), today.replace(day=1))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    stmt = banking.book_statement(account, start, end)
    from . import reminders
    people = {p.account_id: p for p in Party.objects.all()}
    for r in stmt["rows"]:
        r["bal_txt"] = drcr(r["balance"])
        party = next((people[a] for a in r["account_ids"] if a in people), None)
        r["party"] = party
        r["msg"] = reminders.entry_links(request.company, party, r) if party else None
    from . import messaging
    return render(request, "billing/book.html", {
        "live": messaging.live(), "title": title, "bank": bank, "start": start, "end": end, "s": stmt,
        "opening_txt": drcr(stmt["opening"]), "closing_txt": drcr(stmt["closing"]),
        "company": request.company, "periods": _period_links(today)})


@login_required
def cash_book(request):
    return _book(request, services.system_account("CASH"), "Cash book")


@login_required
def bank_book(request, pk):
    bank = get_object_or_404(BankAccount, pk=pk)
    return _book(request, bank.account, f"Bank book - {bank.name}", bank)


@login_required
def daybook(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), today)
    end = _parse_date(request.GET.get("to"), start)
    if start > end:
        start, end = end, start
    vtype = request.GET.get("type", "")
    entries = banking.daybook(start, end, vtype)
    return render(request, "billing/daybook.html", {
        "entries": entries, "start": start, "end": end, "vtype": vtype, "types": Voucher.Type.choices,
        "company": request.company, "today": today, "yesterday": today - timedelta(days=1),
        "month_start": today.replace(day=1),
        "total": sum((e["total"] for e in entries), ZERO)})


@login_required
def contra_new(request):
    accounts = banking.money_accounts()
    by_key = {k: a for k, _, a in accounts}
    initial = {"date": localdate().isoformat(), "src": "cash", "dst": accounts[1][0] if len(accounts) > 1 else ""}
    if request.method == "POST":
        p = request.POST
        try:
            src, dst = by_key.get(p.get("src")), by_key.get(p.get("dst"))
            if src is None or dst is None:
                raise ValidationError("Choose both accounts.")
            try:
                on_date = date.fromisoformat(p.get("date", ""))
            except ValueError:
                raise ValidationError("Enter a valid date.")
            banking.record_contra(src, dst, _num(p.get("amount"), "Amount"), on_date,
                                  p.get("reference", "").strip(), p.get("narration", "").strip(), request.user)
            messages.success(request, f"Transferred {p.get('amount')} from {src.name} to {dst.name}.")
            return redirect("banking_home")
        except ValidationError as e:
            messages.error(request, _errs(e))
            initial.update({k: p.get(k, "") for k in ("date", "src", "dst", "amount", "reference", "narration")})
    return render(request, "billing/contra_form.html", {
        "accounts": [(k, label) for k, label, _ in accounts], "initial": initial})


@login_required
def bank_reconcile(request, pk):
    bank = get_object_or_404(BankAccount, pk=pk)
    as_on = _parse_date(request.POST.get("on") or request.GET.get("on"), localdate())
    if request.method == "POST":
        ids = [int(x) for x in request.POST.getlist("line") if x.isdigit()]
        if not ids:
            messages.error(request, "Tick at least one entry.")
        elif request.POST.get("action") == "unclear":
            n = banking.unmark_cleared(bank.account, ids)
            messages.success(request, f"{n} entr{'y' if n == 1 else 'ies'} marked as not cleared.")
        else:
            on_date = _parse_date(request.POST.get("cleared_on"), as_on)
            n = banking.mark_cleared(bank.account, ids, on_date)
            messages.success(request, f"{n} entr{'y' if n == 1 else 'ies'} marked as cleared on {on_date:%d-%m-%Y}.")
        return redirect(f"{request.path}?on={as_on:%Y-%m-%d}&stmt={request.POST.get('stmt', '')}")

    summary = banking.reconcile_summary(bank.account, as_on)
    stmt_raw = request.GET.get("stmt", "").strip()
    statement, difference = None, None
    if stmt_raw:
        try:
            statement = Decimal(stmt_raw)
            difference = statement - summary["expected_bank"]
        except InvalidOperation:
            messages.error(request, "The statement balance is not a number.")
    return render(request, "billing/reconcile.html", {
        "bank": bank, "as_on": as_on, "s": summary, "stmt": stmt_raw, "statement": statement,
        "difference": difference, "cleared": banking.recently_cleared(bank.account, as_on)})


# ---------------------------------------------------------------- post-dated cheques
@login_required
def pdc_list(request):
    today = localdate()
    status = request.GET.get("status", "PENDING")
    direction = request.GET.get("direction", "")
    qs = PostDatedCheque.objects.select_related("party", "bank")
    if status in PostDatedCheque.Status.values:
        qs = qs.filter(status=status)
    if direction in PostDatedCheque.Direction.values:
        qs = qs.filter(direction=direction)
    rows = [{"c": c, "state": banking_calc.cheque_state(c.cheque_date, today, c.status)} for c in qs]
    return render(request, "billing/pdc_list.html", {
        "rows": rows, "status": status, "direction": direction, "today": today,
        "statuses": PostDatedCheque.Status.choices, "directions": PostDatedCheque.Direction.choices,
        "total": sum((r["c"].amount for r in rows), ZERO)})


@login_required
def pdc_new(request):
    initial = {"direction": request.GET.get("direction", "RECEIVED"), "party": request.GET.get("party", "")}
    if request.method == "POST":
        p = request.POST
        try:
            direction = p.get("direction")
            if direction not in PostDatedCheque.Direction.values:
                raise ValidationError("Choose received or issued.")
            party = Party.objects.filter(pk=p.get("party") or 0).first()
            if party is None:
                raise ValidationError("Choose a party.")
            amount = _num(p.get("amount"), "Amount")
            if amount <= 0:
                raise ValidationError("Amount must be more than zero.")
            cheque_no = p.get("cheque_no", "").strip()
            if not cheque_no:
                raise ValidationError("Enter the cheque number.")
            try:
                cheque_date = date.fromisoformat(p.get("cheque_date", ""))
            except ValueError:
                raise ValidationError("Enter the date written on the cheque.")
            PostDatedCheque.objects.create(
                direction=direction, party=party, cheque_no=cheque_no, cheque_date=cheque_date, amount=amount,
                drawee_bank=p.get("drawee_bank", "").strip(), narration=p.get("narration", "").strip(),
                bank=BankAccount.objects.filter(pk=p.get("bank") or 0).first(), created_by=request.user)
            messages.success(request, f"Cheque {cheque_no} saved. It will be booked when you mark it as cleared.")
            return redirect("pdc_list")
        except ValidationError as e:
            messages.error(request, _errs(e))
            initial.update({k: p.get(k, "") for k in ("direction", "party", "cheque_no", "cheque_date", "drawee_bank", "bank", "amount", "narration")})
    return render(request, "billing/pdc_form.html", {
        "parties": Party.objects.filter(is_active=True), "banks": BankAccount.objects.filter(is_active=True),
        "directions": PostDatedCheque.Direction.choices, "initial": initial})


@login_required
def pdc_detail(request, pk):
    cheque = get_object_or_404(PostDatedCheque.objects.select_related("party", "bank", "payment"), pk=pk)
    return render(request, "billing/pdc_detail.html", {
        "c": cheque, "banks": BankAccount.objects.filter(is_active=True), "today": localdate()})


@login_required
@require_POST
def pdc_action(request, pk, action):
    cheque = get_object_or_404(PostDatedCheque, pk=pk)
    try:
        if action == "clear":
            on_date = _parse_date(request.POST.get("on"), localdate())
            bank = BankAccount.objects.filter(pk=request.POST.get("bank") or 0).first()
            banking.realise_pdc(cheque, on_date, bank, request.user)
            messages.success(request, f"Cheque {cheque.cheque_no} cleared and booked in the ledger.")
        elif action in ("bounce", "cancel"):
            banking.close_pdc(cheque, "BOUNCED" if action == "bounce" else "CANCELLED", request.POST.get("note", "").strip())
            messages.success(request, f"Cheque {cheque.cheque_no} marked {'bounced' if action == 'bounce' else 'cancelled'}. Nothing was booked, so there is nothing to reverse.")
        else:
            messages.error(request, "Unknown action.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("pdc_detail", pk=pk)


# ---------------------------------------------------------------- quotations, orders, delivery notes
ORDER_TITLES = {"QUOTATION": "QUOTATION", "SALES_ORDER": "SALES ORDER",
                "DELIVERY_NOTE": "DELIVERY NOTE", "PURCHASE_ORDER": "PURCHASE ORDER"}


def _rows_from_post(p):
    rows = []
    for item_id, desc, qty, rate, disc in zip(p.getlist("item"), p.getlist("desc"), p.getlist("qty"),
                                              p.getlist("rate"), p.getlist("disc")):
        if not item_id:
            continue
        try:
            item = Item.objects.get(pk=int(item_id))
        except (ValueError, Item.DoesNotExist):
            raise ValidationError("An item in the list is not valid.")
        qty, rate, disc = _num(qty, "Quantity"), _num(rate, "Rate"), _num(disc, "Discount")
        if qty <= 0:
            raise ValidationError(f"{item.name}: quantity must be more than zero.")
        if rate < 0 or not (0 <= disc <= 100):
            raise ValidationError(f"{item.name}: check the rate and discount.")
        rows.append((item, desc.strip(), qty, rate, disc))
    return rows


@login_required
def order_list(request):
    qs = Order.objects.select_related("party")
    doc, status, q = request.GET.get("type", ""), request.GET.get("status", ""), request.GET.get("q", "").strip()
    if doc in Order.Type.values:
        qs = qs.filter(doc_type=doc)
    if status in Order.Status.values:
        qs = qs.filter(status=status)
    if q:
        qs = qs.filter(Q(number__icontains=q) | Q(party__name__icontains=q) | Q(reference__icontains=q))
    page = excel_export.pager(qs, 25).get_page(request.GET.get("page"))
    states = orders.states_for(list(page))
    grand = qs.exclude(status="CANCELLED").aggregate(s=Sum("total"))["s"] or ZERO
    return render(request, "billing/order_list.html", {
        "grand": grand,
        "page": page, "rows": [{"o": o, "state": states[o.id]} for o in page], "doc": doc, "status": status, "q": q,
        "types": Order.Type.choices, "statuses": Order.Status.choices})


@login_required
def order_new(request):
    doc_type = request.POST.get("doc_type") or request.GET.get("type") or "SALES_ORDER"
    if doc_type not in Order.Type.values:
        doc_type = "SALES_ORDER"
    is_purchase = doc_type == "PURCHASE_ORDER"
    prefill = {"fields": {}, "rows": []}
    if request.method == "POST":
        p = request.POST
        try:
            party = Party.objects.filter(pk=p.get("party") or 0).first()
            if party is None:
                raise ValidationError("Choose a party.")
            try:
                on_date = date.fromisoformat(p.get("date", ""))
            except ValueError:
                raise ValidationError("Enter a valid date.")
            pos = p.get("place_of_supply", "")
            if pos not in dict(STATES):
                raise ValidationError("Choose the place of supply.")
            order = orders.create_order(
                doc_type, party, on_date, pos, _rows_from_post(p), request.user,
                due_date=_parse_date(p.get("due_date"), None), reference=p.get("reference", "").strip(),
                remarks=p.get("remarks", "").strip(), vehicle_no=p.get("vehicle_no", "").strip(),
                transport=p.get("transport", "").strip())
            messages.success(request, f"{order.get_doc_type_display()} {order.number} saved.")
            return redirect("order_detail", pk=order.pk)
        except ValidationError as e:
            messages.error(request, _errs(e))
            prefill = {"fields": {k: p.get(k, "") for k in ("party", "date", "place_of_supply", "due_date", "reference", "remarks", "vehicle_no", "transport")},
                       "rows": [{"item": i, "desc": d, "qty": q, "rate": r, "disc": dc}
                                for i, d, q, r, dc in zip(p.getlist("item"), p.getlist("desc"), p.getlist("qty"),
                                                          p.getlist("rate"), p.getlist("disc"))]}
    parties = list(Party.objects.filter(is_active=True, kind="SUPPLIER") if is_purchase
                   else Party.objects.filter(is_active=True).exclude(kind="SUPPLIER"))
    items = list(Item.objects.filter(is_active=True))
    return render(request, "billing/order_form.html", {
        "company": request.company, "doc_type": doc_type, "doc_label": dict(Order.Type.choices)[doc_type],
        "parties": parties, "item_list": items,
        "party_states": {p.id: p.state_code for p in parties}, "party_prices": _party_prices(parties), "party_ship": _party_ship(parties),
        "slab": rates.slab_config(request.company),
        "item_data": {i.id: {"hsn": i.hsn_code, "unit": i.unit, "gst": str(i.gst_rate), "sale": str(i.sale_price),
                             "purchase": str(i.purchase_price)} for i in items},
        "states": STATES, "today": localdate(), "prefill": prefill})


@login_required
@require_POST
def order_to_delivery_note(request, pk):
    order = get_object_or_404(Order, pk=pk)
    try:
        dn = orders.to_delivery_note(order, request.user)
        messages.success(request, f"Delivery note {dn.number} made from {order.number}.")
        return redirect("order_detail", pk=dn.pk)
    except ValidationError as e:
        messages.error(request, _errs(e))
        return redirect("order_detail", pk=pk)


@login_required
def order_detail(request, pk):
    order = get_object_or_404(Order.objects.select_related("party", "parent"), pk=pk)
    prog = orders.progress(order)
    return render(request, "billing/order_detail.html", {
        "o": order, "company": request.company, "prog": prog, "title": ORDER_TITLES[order.doc_type],
        "state": orders.states_for([order])[order.id], "pos_name": dict(STATES).get(order.place_of_supply, ""),
        "can_bill": order.status == "OPEN" and any(p["remaining"] > 0 for p in prog),
        "total_qty": sum((p["line"].qty for p in prog), Decimal("0")),
        "show_prices": order.doc_type != "DELIVERY_NOTE" or request.GET.get("prices") == "1",
        "can_challan": order.status == "OPEN" and order.doc_type in ("QUOTATION", "SALES_ORDER"),
        "bills": order.invoices.all(), "children": order.children.all(),
        "is_purchase": order.doc_type == "PURCHASE_ORDER"})


@login_required
def order_bill(request, pk):
    order = get_object_or_404(Order.objects.select_related("party"), pk=pk)
    prog = orders.progress(order)
    is_purchase = order.doc_type == "PURCHASE_ORDER"
    if request.method == "POST":
        try:
            quantities = {p["line"].id: _num(request.POST.get(f"qty_{p['line'].id}"), "Quantity") for p in prog}
            try:
                bill_date = date.fromisoformat(request.POST.get("date", ""))
            except ValueError:
                raise ValidationError("Enter a valid bill date.")
            invoice = orders.create_bill_from_order(order, quantities, bill_date, request.POST.get("bill_no", ""), request.user)
        except ValidationError as e:
            messages.error(request, _errs(e))
        except IntegrityError:
            messages.error(request, "A bill with that number already exists for this party.")
        else:
            messages.success(request, "Draft bill created. Check it, then post it.")
            return redirect("invoice_detail", pk=invoice.pk)
    return render(request, "billing/order_bill.html", {
        "o": order, "prog": prog, "today": localdate(), "is_purchase": is_purchase})


@login_required
@require_POST
def order_to_sales_order(request, pk):
    try:
        so = orders.quotation_to_sales_order(get_object_or_404(Order, pk=pk), request.user)
        messages.success(request, f"Sales order {so.number} created from the quotation.")
        return redirect("order_detail", pk=so.pk)
    except ValidationError as e:
        messages.error(request, _errs(e))
        return redirect("order_detail", pk=pk)


@login_required
@require_POST
def order_cancel(request, pk):
    try:
        orders.cancel_order(get_object_or_404(Order, pk=pk))
        messages.success(request, "Cancelled.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("order_detail", pk=pk)


@login_required
@require_POST
def order_close(request, pk):
    try:
        orders.close_order(get_object_or_404(Order, pk=pk))
        messages.success(request, "Closed. Any quantity not yet billed is ignored.")
    except ValidationError as e:
        messages.error(request, _errs(e))
    return redirect("order_detail", pk=pk)


@login_required
def order_pending(request):
    kind = "purchase" if request.GET.get("kind") == "purchase" else "sales"
    rows = orders.pending_lines(kind)
    return render(request, "billing/order_pending.html", {
        "rows": rows, "kind": kind, "today": localdate(),
        "total_qty": sum((r["pending"] for r in rows), ZERO)})


# ---------------------------------------------------------------- HSN-wise sales / purchases
@login_required
def report_hsn(request):
    g = request.GET
    kind = "purchase" if g.get("kind") == "purchase" else "sales"
    view = "year" if g.get("view") == "year" else "month"
    measure = g.get("measure") if g.get("measure") in hsn_calc.MEASURES else "taxable"
    today = localdate()
    rows = reports.hsn_rows(kind)
    years = sorted({hsn_calc.fy_start_year(r["date"]) for r in rows} | {hsn_calc.fy_start_year(today)}, reverse=True)
    try:
        fy = int(g.get("fy"))
    except (TypeError, ValueError):
        fy = hsn_calc.fy_start_year(today)
    hsn = g.get("hsn", "").strip()
    try:
        rate = Decimal(g["rate"]) if g.get("rate", "").strip() else None
    except (InvalidOperation, ValueError):
        rate = None

    ctx = {"kind": kind, "rate": g.get("rate", "") if rate is not None else "", "view": view, "measure": measure, "measures": hsn_calc.MEASURES, "fy": fy,
           "years": [(y, hsn_calc.fy_label(y)) for y in years], "hsn": hsn, "company": request.company,
           "is_qty": measure == "qty", "fy_text": hsn_calc.fy_label(fy)}
    if hsn:
        ctx["detail"] = hsn_calc.build_hsn_detail(rows, hsn, fy, rate)
    elif view == "year":
        ctx["data"] = hsn_calc.build_year_report(rows, measure)
    else:
        ctx["data"] = hsn_calc.build_month_report(rows, fy, measure)

    if g.get("format") == "csv":
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="hsn_{kind}_{view}_{hsn_calc.fy_label(fy)}.csv"'
        resp.write("\ufeff")
        w = csv.writer(resp)
        if hsn:
            w.writerow(["Month", "Quantity", "Taxable value", "GST", "Invoice value"])
            for m in ctx["detail"]["months"]:
                w.writerow([m["label"], m["qty"], m["taxable"], m["tax"], m["total"]])
            t = ctx["detail"]["totals"]
            w.writerow(["Total", t["qty"], t["taxable"], t["tax"], t["total"]])
        else:
            data = ctx["data"]
            w.writerow(["HSN", "GST rate", "Items"] + (data["years"] if view == "year" else data["months"]) + ["Total"])
            for r in data["rows"]:
                w.writerow([r["hsn"], r["rate_text"], r["items"]] + r["cells"] + [r["total"]])
            w.writerow(["Total", "", ""] + data["col_totals"] + [data["grand"]])
        return resp
    return render(request, "billing/report_hsn.html", ctx)
