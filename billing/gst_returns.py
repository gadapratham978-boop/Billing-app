"""Loads a month's bills from the database and prepares GSTR-1 / GSTR-3B data."""
from datetime import date, timedelta

from . import gstr_calc as gc
from .einvoice_payload import UQC
from datetime import datetime
from decimal import Decimal

from . import gstr2b_calc as g2b
from .models import Expense, Invoice

ALL_TYPES = ("SALE", "SALE_RETURN", "PURCHASE", "PURCHASE_RETURN")


def month_bounds(year: int, month: int):
    start = date(year, month, 1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start, end


def _load(start, end, types, statuses):
    qs = (Invoice.objects.filter(date__range=(start, end), invoice_type__in=types, status__in=statuses)
          .select_related("party").prefetch_related("lines__item").order_by("date", "id"))
    out = []
    for inv in qs:
        out.append({
            "type": inv.invoice_type, "status": inv.status, "number": inv.number, "date": inv.date,
            "party": inv.party.name, "gstin": inv.party.gstin, "pos": inv.place_of_supply,
            "supplier_state": inv.party.state_code, "itc_eligible": inv.itc_eligible, "reverse_charge": inv.reverse_charge, "total": inv.total,
            "lines": [{"hsn": l.hsn_code, "uqc": UQC.get(l.unit, "OTH"), "desc": l.item.name, "qty": l.qty,
                       "rate": l.gst_rate, "taxable": l.taxable_value, "igst": l.igst_amount,
                       "cgst": l.cgst_amount, "sgst": l.sgst_amount, "total": l.line_total}
                      for l in inv.lines.all()]})
    return out


def gstr1(year, month, company) -> dict:
    start, end = month_bounds(year, month)
    data = gc.build_gstr1(_load(start, end, gc.SALE_TYPES, ("POSTED", "CANCELLED")),
                          company.state_code, gc.b2cl_limit(start), company.hsn_min_digits)
    drafts = Invoice.objects.filter(date__range=(start, end), status="DRAFT",
                                    is_proforma=False, invoice_type__in=gc.SALE_TYPES).count()
    if drafts:
        data["warnings"].append(f"{drafts} sale bill(s) in this month are still drafts and are NOT included.")
    if company.einvoice_enabled:
        no_irn = Invoice.objects.filter(date__range=(start, end), status="POSTED", invoice_type="SALE",
                                        irn="").exclude(party__gstin="").count()
        if no_irn:
            data["warnings"].append(f"{no_irn} B2B bill(s) have no e-invoice IRN, though e-invoicing is switched on.")
    data["start"], data["end"] = start, end
    data["totals"] = gc.gstr1_totals(data)
    return data


ZERO = Decimal("0.00")
KEYS = ("igst", "cgst", "sgst")


def expense_credit(start, end):
    """GST on expenses in the period: (credit that can be claimed, credit that is blocked), each {igst,cgst,sgst}."""
    itc, blocked = dict.fromkeys(KEYS, ZERO), dict.fromkeys(KEYS, ZERO)
    for e in Expense.objects.filter(date__range=(start, end), cancelled_at__isnull=True):
        target = itc if e.itc_eligible else blocked
        for k in KEYS:
            target[k] += getattr(e, k)
    return itc, blocked


def gstr3b(year, month, company) -> dict:
    start, end = month_bounds(year, month)
    itc, blocked = expense_credit(start, end)
    t = gc.build_gstr3b(_load(start, end, ALL_TYPES, ("POSTED",)), company.state_code,
                        extra_itc=itc, extra_blocked=blocked)
    t["start"], t["end"] = start, end
    t["expense_itc"] = itc
    return t


def fy_months(fy_start_year: int):
    """April of the given year to March of the next, as (year, month) pairs."""
    return [(fy_start_year, m) for m in range(4, 13)] + [(fy_start_year + 1, m) for m in range(1, 4)]


def year_rows(fy_start_year: int, company):
    """12 monthly rows (April-March) with the credit carried from month to month."""
    docs, extra, blocked = [], [], []
    months = fy_months(fy_start_year)
    for y, m in months:
        start, end = month_bounds(y, m)
        docs.append(_load(start, end, ALL_TYPES, ("POSTED",)))
        itc, blk = expense_credit(start, end)
        extra.append(itc)
        blocked.append(blk)
    rows = gc.year_summary(docs, extra, blocked, company.state_code)
    for (y, m), r in zip(months, rows):
        r["label"] = date(y, m, 1).strftime("%b %Y")
        r["month"] = f"{y}-{m:02d}"
    return rows


# ------------------------------------------------------------------ GSTR-2B: the books side and storing uploads
def books_for_2b(start, end):
    """Purchase bills and expense bills that carry a supplier GSTIN, in the shape gstr2b_calc.match expects."""
    out = []
    qs = (Invoice.objects.filter(invoice_type__in=("PURCHASE", "PURCHASE_RETURN"), status="POSTED",
                                 date__range=(start, end)).select_related("party").exclude(party__gstin=""))
    for inv in qs:
        out.append({"gstin": inv.party.gstin, "name": inv.party.name, "number": inv.number, "date": inv.date,
                    "kind": "INV" if inv.invoice_type == "PURCHASE" else "CDN", "ntty": "C", "source": "Bill",
                    "link": inv.pk, "taxable": inv.taxable_value, "igst": inv.igst, "cgst": inv.cgst, "sgst": inv.sgst,
                    "itc": "Y" if inv.itc_eligible else "N"})
    for e in Expense.objects.filter(date__range=(start, end), cancelled_at__isnull=True).exclude(supplier_gstin=""):
        if not e.bill_no or e.gst_total == 0:
            continue
        out.append({"gstin": e.supplier_gstin, "name": e.payee or (e.party.name if e.party else e.head.name),
                    "number": e.bill_no, "date": e.date, "kind": "INV", "ntty": "C", "source": "Expense",
                    "link": None, "taxable": e.base_amount, "igst": e.igst, "cgst": e.cgst, "sgst": e.sgst,
                    "itc": "Y" if e.itc_eligible else "N"})
    return out


def docs_to_json(docs):
    rows = []
    for d in docs:
        r = dict(d)
        r["date"] = d["date"].isoformat() if d["date"] else ""
        for k in ("value", "taxable", "igst", "cgst", "sgst", "cess"):
            r[k] = str(d[k])
        rows.append(r)
    return rows


def docs_from_json(rows):
    docs = []
    for r in rows:
        d = dict(r)
        d["date"] = datetime.strptime(r["date"], "%Y-%m-%d").date() if r.get("date") else None
        for k in ("value", "taxable", "igst", "cgst", "sgst", "cess"):
            d[k] = Decimal(r[k])
        docs.append(d)
    return docs


def reconcile_2b(upload):
    """Compare a stored GSTR-2B with the books for its month. Returns (results, summary, start, end)."""
    mm, yy = int(upload.return_period[:2]), int(upload.return_period[2:])
    start, end = month_bounds(yy, mm)
    # bills a little before the month are included: a supplier may report them late
    books = books_for_2b(start - timedelta(days=62), end)
    results = g2b.match(books, docs_from_json(upload.docs))
    results = [r for r in results                              # an old bill missing from this month's 2B is not a problem here
               if not (r["status"] == g2b.NOT_IN_2B and not (start <= r["book"]["date"] <= end))]
    return results, g2b.summarize(results, start, end), start, end
