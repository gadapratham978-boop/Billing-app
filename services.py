"""
All business logic lives here, not in views, so the same code serves
the admin, the mobile/web screens, and the GSP integration later.
"""
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum

from .gst_calc import ZERO, calc_line, invoice_totals, is_intra_state, q2, split_gst
from django.utils import timezone

from . import stock as stock_book
from . import tenancy
from .models import (Account, BankAccount, Company, DocumentSeries, Expense, ExpenseHead, GstSettlement, Invoice, Party,
                     Payment, PaymentAllocation, PostDatedCheque, Voucher, VoucherLine)


# ---------------------------------------------------------------- financial year & numbering
def financial_year(d) -> str:
    """India FY runs 1 April - 31 March. 2026-08-10 -> '2026-27'."""
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def next_number(doc_type: str, on_date, prefix: str) -> str:
    """
    Gapless, race-safe number like INV/26-27/00001 (15 chars; e-invoice limit is 16).
    Voucher numbers (doc_type starting 'V_') reuse the lowest number that is free, so a number
    freed by deleting a voucher is given out again.
    """
    fy = financial_year(on_date)
    with transaction.atomic():
        series, _ = DocumentSeries.objects.select_for_update().get_or_create(
            doc_type=doc_type, financial_year=fy, defaults={"prefix": prefix})
        n = None
        if doc_type.startswith("V_") and series.last_number:
            lead = f"{series.prefix}/{fy[2:]}/"
            taken = set()
            for num in Voucher.objects.filter(voucher_type=doc_type[2:], number__startswith=lead).values_list("number", flat=True):
                tail = num[len(lead):]
                if tail.isdigit():
                    taken.add(int(tail))
            n = next((i for i in range(1, series.last_number + 1) if i not in taken), None)
        if n is None:
            series.last_number += 1
            series.save(update_fields=["last_number"])
            n = series.last_number
    return f"{series.prefix}/{fy[2:]}/{n:05d}"


INVOICE_PREFIX = {"SALE": "INV", "SALE_RETURN": "CN", "PURCHASE_RETURN": "DN"}

import re as _re
_NUMBER_RE = _re.compile(r"^[A-Za-z0-9/-]{1,16}$")


def check_number(number, invoice_type, on_date, proforma=False, exclude_pk=None):
    """Validate a number typed by hand. Raises ValidationError, with a clear message if it is already used."""
    number = (number or "").strip()
    if not _NUMBER_RE.match(number):
        raise ValidationError("The bill number may have only letters, digits, / and -, up to 16 characters.")
    if not proforma and number[0] in "0-/":
        raise ValidationError("A GST invoice number cannot start with 0, - or /.")
    fy = financial_year(on_date)
    used = Invoice.objects.filter(financial_year=fy, number__iexact=number, is_proforma=proforma)
    if proforma:
        pass
    elif invoice_type in INVOICE_PREFIX:
        used = used.filter(invoice_type=invoice_type)
    if exclude_pk:
        used = used.exclude(pk=exclude_pk)
    clash = used.first()
    if clash:
        raise ValidationError(
            f"Bill number {number} is already used by another {'proforma' if proforma else 'bill'} "
            f"({clash.party.name}, {clash.date:%d-%m-%Y}). Every bill number must be different.")
    return number


def _free_number(doc_type, on_date, prefix, invoice_type, proforma=False):
    """Next automatic number, skipping any number someone already typed in by hand."""
    for _ in range(1000):
        cand = next_number(doc_type, on_date, prefix)
        try:
            check_number(cand, invoice_type, on_date, proforma)
        except ValidationError:
            continue
        return cand
    raise ValidationError("Could not find a free bill number. Check the numbers already used.")


def new_proforma_number(on_date):
    return _free_number("PROFORMA", on_date, "PF", "SALE", proforma=True)


def convert_proforma(invoice):
    """Turn a proforma into an ordinary draft sale bill (gets its real number when posted)."""
    if not invoice.is_proforma or invoice.status != Invoice.Status.DRAFT:
        raise ValidationError("Only an open proforma bill can be converted.")
    invoice.is_proforma = False
    invoice.number = None
    invoice.save()
    return invoice
VOUCHER_PREFIX = {"SALES": "SV", "PURCHASE": "PV", "CREDIT_NOTE": "CNV", "DEBIT_NOTE": "DNV",
                  "RECEIPT": "RCT", "PAYMENT": "PAY", "EXPENSE": "EXP", "CONTRA": "CTR", "JOURNAL": "JV"}


# ---------------------------------------------------------------- system accounts
SYSTEM_ACCOUNTS = {
    "SALES": ("Sales", Account.Group.INCOME),
    "SALES_RETURN": ("Sales Returns", Account.Group.INCOME),
    "PURCHASES": ("Purchases", Account.Group.EXPENSE),
    "PURCHASE_RETURN": ("Purchase Returns", Account.Group.EXPENSE),
    "OUT_CGST": ("Output CGST", Account.Group.LIABILITY),
    "OUT_SGST": ("Output SGST", Account.Group.LIABILITY),
    "OUT_IGST": ("Output IGST", Account.Group.LIABILITY),
    "IN_CGST": ("Input CGST", Account.Group.ASSET),
    "IN_SGST": ("Input SGST", Account.Group.ASSET),
    "IN_IGST": ("Input IGST", Account.Group.ASSET),
    "ROUND_OFF": ("Round Off", Account.Group.EXPENSE),
    "CASH": ("Cash in Hand", Account.Group.ASSET),
    "BANK": ("Bank Account", Account.Group.ASSET),
}


def system_account(code: str) -> Account:
    name, group = SYSTEM_ACCOUNTS[code]
    acct, _ = Account.objects.get_or_create(
        code=code, defaults={"name": name, "group": group, "is_system": True})
    return acct


# ---------------------------------------------------------------- invoice calculation
def recalculate_invoice(invoice: Invoice) -> Invoice:
    company = tenancy.current_company()
    if company is None:
        raise ValidationError("No company is selected.")
    # GST rule: compare the SUPPLIER's state with the place of supply.
    # Sales: we are the supplier. Purchases: the party is the supplier.
    if invoice.invoice_type in ("SALE", "SALE_RETURN"):
        supplier_state = company.state_code
    else:
        supplier_state = invoice.party.state_code
    intra = is_intra_state(supplier_state, invoice.place_of_supply)
    results = []
    for line in invoice.lines.all():
        r = calc_line(line.qty, line.rate, line.discount_pct, line.gst_rate, intra)
        line.taxable_value = r["taxable"]
        line.cgst_amount, line.sgst_amount, line.igst_amount = r["cgst"], r["sgst"], r["igst"]
        line.line_total = r["line_total"]
        line.save()
        results.append(r)
    t = invoice_totals(results)
    invoice.is_igst = not intra
    invoice.taxable_value, invoice.cgst, invoice.sgst, invoice.igst = (
        t["taxable"], t["cgst"], t["sgst"], t["igst"])
    invoice.round_off, invoice.total = t["round_off"], t["total"]
    invoice.save()
    return invoice


# ---------------------------------------------------------------- posting to the ledger
# party_side: which side the party's ledger is hit. Everything else takes the opposite side.
POSTING = {
    "SALE":            dict(voucher="SALES",       party_side="DR", base="SALES",           tax="OUT"),
    "SALE_RETURN":     dict(voucher="CREDIT_NOTE", party_side="CR", base="SALES_RETURN",    tax="OUT"),
    "PURCHASE":        dict(voucher="PURCHASE",    party_side="CR", base="PURCHASES",       tax="IN"),
    "PURCHASE_RETURN": dict(voucher="DEBIT_NOTE",  party_side="DR", base="PURCHASE_RETURN", tax="IN"),
}


def _invoice_entries(inv: Invoice):
    spec = POSTING[inv.invoice_type]
    party_side = spec["party_side"]
    other = "CR" if party_side == "DR" else "DR"
    blocked = spec["tax"] == "IN" and not inv.itc_eligible      # input credit not allowed: GST is part of the cost
    base = inv.taxable_value + (inv.cgst + inv.sgst + inv.igst if blocked else ZERO)
    entries = [(inv.party.account, party_side, inv.total),
               (system_account(spec["base"]), other, base)]
    if not blocked:
        for kind, amount in (("CGST", inv.cgst), ("SGST", inv.sgst), ("IGST", inv.igst)):
            if amount:
                entries.append((system_account(f"{spec['tax']}_{kind}"), other, amount))
    if inv.round_off:
        side = other if inv.round_off > 0 else party_side
        entries.append((system_account("ROUND_OFF"), side, abs(inv.round_off)))
    return entries


def _write_voucher(voucher_type, on_date, narration, entries, user=None) -> Voucher:
    debit = sum((e[2] for e in entries if e[1] == "DR"), ZERO)
    credit = sum((e[2] for e in entries if e[1] == "CR"), ZERO)
    if debit != credit:
        raise ValidationError(f"Voucher not balanced: debit {debit} vs credit {credit}")
    voucher = Voucher.objects.create(
        voucher_type=voucher_type,
        number=next_number("V_" + voucher_type, on_date, VOUCHER_PREFIX[voucher_type]),
        date=on_date, narration=narration, created_by=user)
    VoucherLine.objects.bulk_create([
        VoucherLine(voucher=voucher, account=e[0],
                    debit=e[2] if e[1] == "DR" else ZERO,
                    credit=e[2] if e[1] == "CR" else ZERO,
                    memo=e[3] if len(e) > 3 else "")
        for e in entries])
    return voucher


@transaction.atomic
def post_invoice(invoice: Invoice, user=None) -> Invoice:
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status != Invoice.Status.DRAFT:
        raise ValidationError("Only draft invoices can be posted.")
    if invoice.is_proforma:
        raise ValidationError("A proforma bill cannot be posted. Convert it to a sale bill first.")
    if not invoice.lines.exists():
        raise ValidationError("Add at least one item line.")
    if invoice.invoice_type in ("PURCHASE", "PURCHASE_RETURN") and not invoice.number:
        raise ValidationError("Enter the supplier's bill number.")

    recalculate_invoice(invoice)
    if invoice.invoice_type in INVOICE_PREFIX and invoice.number:
        check_number(invoice.number, invoice.invoice_type, invoice.date, False, exclude_pk=invoice.pk)

    if invoice.invoice_type in INVOICE_PREFIX and not invoice.number:
        invoice.number = _free_number(
            invoice.invoice_type, invoice.date, INVOICE_PREFIX[invoice.invoice_type], invoice.invoice_type)

    spec = POSTING[invoice.invoice_type]
    narration = f"{invoice.get_invoice_type_display()} {invoice.number} - {invoice.party.name}"
    if invoice.narration:
        narration += f". {invoice.narration}"
    invoice.voucher = _write_voucher(
        spec["voucher"], invoice.date, narration[:300],
        _invoice_entries(invoice), user)
    invoice.status = Invoice.Status.POSTED
    invoice.created_by = user
    invoice.save()
    if stock_book.enabled():
        stock_book.apply_invoice(invoice)
    return invoice


@transaction.atomic
def cancel_invoice(invoice: Invoice, user=None) -> Invoice:
    """Never delete a posted bill. Reverse it, so the audit trail stays intact."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.status != Invoice.Status.POSTED:
        raise ValidationError("Only posted invoices can be cancelled.")
    if invoice.irn and not invoice.irn_cancelled_at:
        raise ValidationError("Cancel the IRN on the e-invoice portal first (allowed within 24 hours).")
    if invoice.ewb_no and not invoice.ewb_cancelled_at:
        raise ValidationError("Cancel the e-way bill first.")
    if invoice.allocations.exists():
        raise ValidationError("Payments are allocated to this invoice. Remove them first.")

    flipped = [(acct, "CR" if side == "DR" else "DR", amt)
               for acct, side, amt in _invoice_entries(invoice)]
    _write_voucher(POSTING[invoice.invoice_type]["voucher"], invoice.date,
                   f"CANCELLED: {invoice.number}", flipped, user)
    invoice.status = Invoice.Status.CANCELLED
    invoice.save()
    stock_book.remove_invoice(invoice)
    return invoice


# ---------------------------------------------------------------- payments
def invoice_outstanding(invoice: Invoice) -> Decimal:
    paid = invoice.allocations.aggregate(s=Sum("amount"))["s"] or ZERO
    return invoice.total - paid


def default_bank() -> BankAccount:
    """The bank used when none is chosen. The first time, it adopts the original 'Bank Account' ledger."""
    bank = BankAccount.objects.filter(is_active=True).order_by("-is_default", "id").first()
    if bank:
        return bank
    acct = system_account("BANK")
    return BankAccount.objects.create(name=acct.name, account=acct, is_default=True,
                                      opening_balance=acct.opening_balance, opening_side=acct.opening_side)


def money_account(mode, bank=None) -> Account:
    """Cash goes to the cash ledger; cheque, UPI and bank transfers go to the chosen (or default) bank."""
    if mode == "CASH":
        return system_account("CASH")
    return (bank or default_bank()).account


def auto_allocate(party, direction, amount):
    """Settle the oldest unpaid bills first. Any excess stays as an advance on the ledger."""
    bill_type = "SALE" if direction == "RECEIPT" else "PURCHASE"
    remaining, allocations = Decimal(amount), []
    for bill in Invoice.objects.filter(party=party, invoice_type=bill_type, status="POSTED").order_by("date", "id"):
        if remaining <= 0:
            break
        due = invoice_outstanding(bill)
        if due > 0:
            part = min(due, remaining)
            allocations.append((bill, part))
            remaining -= part
    return allocations


def other_head_accounts():
    """Accounts that may be chosen for the 'other items' lines of a payment (no party, bank, cash or GST accounts)."""
    return (Account.objects.filter(party__isnull=True, bank__isnull=True)
            .exclude(code__in=["CASH", "IN_CGST", "IN_SGST", "IN_IGST", "OUT_CGST", "OUT_SGST", "OUT_IGST"])
            .order_by("name"))


def _extra_account(name, direction):
    """Find the ledger account for a typed or chosen head. A new name creates one (expense for payments, income for receipts)."""
    name = (name or "").strip()
    if not name:
        raise ValidationError("Choose or type a head for every extra line.")
    acct = Account.objects.filter(name__iexact=name).first()
    if acct is not None:
        if Party.objects.filter(account=acct).exists() or BankAccount.objects.filter(account=acct).exists() \
                or acct.code == "CASH":
            raise ValidationError(f"'{name}' is a party, bank or cash account. Use a different head for extra lines.")
        if (acct.code or "").startswith(("IN_", "OUT_")):
            raise ValidationError("For GST, type the GST % in the line instead of choosing a GST account.")
        return acct
    if direction == "PAYMENT":
        head, _ = ExpenseHead.objects.get_or_create(name=name[:100])
        return head.account
    return Account.objects.create(name=name[:200], group=Account.Group.INCOME)


@transaction.atomic
def record_payment(party, direction, amount, on_date, mode="CASH",
                   reference="", narration="", allocations=None, user=None, bank=None, extra=None) -> Payment:
    """
    direction: 'RECEIPT' (money in from a customer) or 'PAYMENT' (money out to a supplier)
    allocations: optional list of (invoice, amount) pairs
    extra: optional list of {"name", "amount", "gst_rate", "note"}: part of the money that is not for the party's
           bills but for another head (income / expense, with the GST inside it if a rate is given).
    """
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError("Amount must be positive.")
    allocations = allocations or []
    extra = extra or []
    extra_total = sum((Decimal(x["amount"]) for x in extra), ZERO)
    party_part = amount - extra_total
    if party_part < 0:
        raise ValidationError("The extra lines add up to more than the payment amount.")
    if sum((Decimal(a) for _, a in allocations), ZERO) > party_part:
        raise ValidationError("Allocated more than the payment amount.")

    payment = Payment.objects.create(
        direction=direction, party=party, date=on_date, amount=amount,
        mode=mode, reference=reference, narration=narration,
        bank=None if mode == "CASH" else bank)

    for invoice, alloc in allocations:
        alloc = Decimal(alloc)
        if invoice.party_id != party.id:
            raise ValidationError("Invoice belongs to a different party.")
        if alloc > invoice_outstanding(invoice):
            raise ValidationError(f"{invoice.number}: allocation exceeds outstanding.")
        PaymentAllocation.objects.create(payment=payment, invoice=invoice, amount=alloc)

    money = money_account(mode, bank)
    company = tenancy.current_company()
    # The party's ledger gets only its own part. Every "other item" goes to its own income head (receipt)
    # or expense head (payment), so it shows in Profit & Loss. GST inside it goes to Output / Input GST.
    side = "CR" if direction == "RECEIPT" else "DR"
    if direction == "RECEIPT":
        entries = [(money, "DR", amount)]
    else:
        entries = [(money, "CR", amount)]
    if party_part > 0:
        entries.append((party.account, side, party_part))
    extra_text = []
    for x in extra:
        amt, rate = Decimal(x["amount"]), Decimal(x.get("gst_rate") or 0)
        if amt <= 0:
            raise ValidationError("Every extra line needs an amount above zero.")
        if not (0 <= rate <= 40):
            raise ValidationError("GST % must be between 0 and 40.")
        acct = _extra_account(x.get("name"), direction)
        gst = q2(amt * rate / (100 + rate)) if rate > 0 else ZERO
        claim_input = direction == "PAYMENT" and bool(party.gstin)     # input credit needs the supplier's GSTIN
        if gst and (direction == "RECEIPT" or claim_input):
            igst, cgst, sgst = split_gst(gst, party.state_code == company.state_code)
            entries.append((acct, side, amt - gst))
            prefix = "OUT_" if direction == "RECEIPT" else "IN_"
            for code, a in (("CGST", cgst), ("SGST", sgst), ("IGST", igst)):
                if a:
                    entries.append((system_account(prefix + code), side, a))
        else:
            entries.append((acct, side, amt))     # no GST split: the whole amount goes to the head
        note = (x.get("note") or "").strip()
        extra_text.append(f"{acct.name} {amt}" + (f" ({note})" if note else ""))
    text = narration or f"{direction.title()} - {party.name} ({mode})"
    if extra_text:
        text += " | Other: " + "; ".join(extra_text)
    payment.voucher = _write_voucher(direction, on_date, text[:300], entries, user)
    payment.save()
    return payment


@transaction.atomic
def cancel_payment(payment, user=None) -> Payment:
    """Reverse a payment: a reversing voucher is made and the bills it settled become unpaid again."""
    payment = Payment.objects.select_for_update().get(pk=payment.pk)
    if payment.cancelled_at:
        raise ValidationError("This payment is already cancelled.")
    lines = list(payment.voucher.lines.select_related("account"))
    if any(l.cleared_on for l in lines):
        raise ValidationError("This payment has been reconciled with the bank statement. Undo the reconciliation first.")
    flipped = [(l.account, "CR" if l.debit else "DR", l.debit or l.credit) for l in lines]
    _write_voucher(payment.direction, payment.date, f"CANCELLED: {payment.voucher.number}", flipped, user)
    payment.allocations.all().delete()
    payment.cancelled_at = timezone.now()
    payment.save(update_fields=["cancelled_at"])
    return payment


# ---------------------------------------------------------------- deleting vouchers (owner only)
import re as _re2
from django.core.exceptions import ObjectDoesNotExist


def _doc_of(voucher):
    for attr, kind in (("invoice", "invoice"), ("payment", "payment"), ("expense", "expense"), ("gst_settlement", "gst")):
        try:
            return kind, getattr(voucher, attr)
        except ObjectDoesNotExist:
            continue
    return None, None


def plan_voucher_delete(voucher):
    """What deleting this voucher would remove, and anything that blocks it. Nothing is changed."""
    kind, doc = _doc_of(voucher)
    problems, also, label = [], [], "Journal / other entry"
    if kind is None and (voucher.narration or "").startswith("CANCELLED:"):
        problems.append("This is the reversing entry of a cancelled document. Select that document's original voucher "
                        "instead, and both are removed together.")
    if kind == "invoice":
        label = f"{doc.get_invoice_type_display()} {doc.number or 'DRAFT'}" + (" (cancelled)" if doc.status == "CANCELLED" else "")
        if doc.irn and not doc.irn_cancelled_at:
            problems.append("It has a live IRN. Cancel the IRN on the GST portal first.")
        if doc.ewb_no and not doc.ewb_cancelled_at:
            problems.append("It has a live e-way bill. Cancel it first.")
        pays = list(doc.allocations.select_related("payment__voucher"))
        if pays:
            problems.append("Payments are set against this bill: " + ", ".join(
                sorted({a.payment.voucher.number for a in pays if a.payment.voucher_id})) + ". Delete those payments first.")
        rev = {"narration": f"CANCELLED: {doc.number}", "voucher_type": voucher.voucher_type, "date": doc.date}
    elif kind == "payment":
        label = f"{doc.get_direction_display()} - {doc.party.name}" + (" (cancelled)" if doc.cancelled_at else "")
        if PostDatedCheque.objects.filter(payment=doc).exists():
            problems.append("A post-dated cheque is linked to this payment. Reverse that cheque first.")
        rev = {"narration": f"CANCELLED: {voucher.number}", "voucher_type": doc.direction, "date": doc.date}
    elif kind == "expense":
        label = f"Expense - {doc.head.name}" + (" (cancelled)" if doc.cancelled_at else "")
        rev = {"narration": f"CANCELLED: {voucher.narration}"[:300], "voucher_type": "EXPENSE", "date": doc.date}
    elif kind == "gst":
        label = "GST payment" + (" (cancelled)" if getattr(doc, "cancelled_at", None) else "")
        rev = {"narration": f"CANCELLED: {voucher.narration}"[:300], "voucher_type": "JOURNAL", "date": doc.date}
    else:
        rev = None
    if rev:
        also = list(Voucher.objects.filter(**rev).exclude(pk=voucher.pk))
    for v in [voucher] + also:
        if v.lines.filter(cleared_on__isnull=False).exists():
            problems.append(f"{v.number} is reconciled with the bank statement. Undo the reconciliation first.")
    return {"voucher": voucher, "kind": kind, "doc": doc, "label": label, "also": also, "problems": problems}


def _trim_series(invoice_type, fy):
    """After deleting the newest bills, give their numbers back so numbering has no gap."""
    series = DocumentSeries.objects.filter(doc_type=invoice_type, financial_year=fy).first()
    if series is None:
        return
    pat = _re2.compile(rf"^{_re2.escape(series.prefix)}/{_re2.escape(fy[2:])}/(\d+)$")
    top = 0
    for n in Invoice.objects.filter(invoice_type=invoice_type, financial_year=fy).values_list("number", flat=True):
        m = pat.match(n or "")
        if m:
            top = max(top, int(m.group(1)))
    if top < series.last_number:
        series.last_number = top
        series.save(update_fields=["last_number"])


@transaction.atomic
def delete_voucher(voucher):
    """Delete a voucher together with the bill / payment / expense it belongs to. Returns a text description."""
    plan = plan_voucher_delete(voucher)
    if plan["problems"]:
        raise ValidationError(" ".join(plan["problems"]))
    kind, doc = plan["kind"], plan["doc"]
    number, label = voucher.number, plan["label"]
    trim = None
    if kind == "invoice":
        from .models import ComplianceLog
        ComplianceLog.objects.filter(invoice=doc).delete()
        if doc.invoice_type in INVOICE_PREFIX:
            trim = (doc.invoice_type, doc.financial_year)
        doc.delete()                       # lines and stock movements go with it
    elif kind == "payment":
        doc.allocations.all().delete()
        doc.delete()
    elif kind in ("expense", "gst"):
        doc.delete()
    for v in plan["also"]:
        v.delete()
    voucher.delete()
    if trim:
        _trim_series(*trim)
    return f"{number} ({label})"


# ---------------------------------------------------------------- ledger reports
def account_balance(account: Account, upto=None) -> Decimal:
    """Positive = debit balance (they owe us), negative = credit balance (we owe them)."""
    qs = VoucherLine.objects.filter(account=account)
    if upto:
        qs = qs.filter(voucher__date__lte=upto)
    agg = qs.aggregate(dr=Sum("debit"), cr=Sum("credit"))
    opening = account.opening_balance if account.opening_side == "DR" else -account.opening_balance
    return opening + (agg["dr"] or ZERO) - (agg["cr"] or ZERO)


def ledger_statement(account: Account, start, end) -> dict:
    """Party-ledger style statement with a running balance."""
    opening = account_balance(account, upto=start - timedelta(days=1))
    rows, running = [], opening
    lines = (VoucherLine.objects.filter(account=account, voucher__date__range=(start, end))
             .select_related("voucher").order_by("voucher__date", "voucher__id", "id"))
    for ln in lines:
        running += ln.debit - ln.credit
        rows.append({"date": ln.voucher.date, "voucher": ln.voucher.number,
                     "narration": ln.memo or ln.voucher.narration,
                     "debit": ln.debit, "credit": ln.credit, "balance": running})
    return {"opening": opening, "rows": rows, "closing": running}


# ---------------------------------------------------------------- expenses
def expense_gst_split(amount, gst_rate, supplier_gstin, company):
    """GST inside an expense amount that already includes GST -> (igst, cgst, sgst). Zeros if there is no GST."""
    rate = Decimal(gst_rate or 0)
    if rate <= 0 or not supplier_gstin:
        return ZERO, ZERO, ZERO
    gst = q2(Decimal(amount) * rate / (100 + rate))
    return split_gst(gst, supplier_gstin[:2] == company.state_code)


@transaction.atomic
def record_expense(head, amount, on_date, mode, party=None, payee="", reference="",
                   narration="", user=None, bank=None, gst_rate=0, supplier_gstin="", bill_no="",
                   itc_eligible=True) -> Expense:
    """
    Debit the expense head (and Input GST if credit can be claimed); credit cash/bank, or the party if bought on credit.
    The amount is what was paid, GST included. gst_rate says how much of it is GST.
    """
    from . import gstin as gstin_check
    amount = Decimal(amount)
    gst_rate = Decimal(gst_rate or 0)
    supplier_gstin = (supplier_gstin or "").strip().upper()
    if amount <= 0:
        raise ValidationError("Amount must be more than zero.")
    if mode == "CREDIT" and party is None:
        raise ValidationError("Choose the party this is payable to when buying on credit.")
    if not (0 <= gst_rate <= 40):
        raise ValidationError("GST rate must be between 0 and 40.")
    if supplier_gstin:
        problem = gstin_check.error_for(supplier_gstin)
        if problem:
            raise ValidationError("Supplier GSTIN: " + problem)
    if gst_rate > 0 and itc_eligible and not supplier_gstin:
        raise ValidationError("To claim input credit on this GST, enter the supplier's GSTIN "
                              "(or untick 'Input credit allowed' to treat the GST as cost).")
    company = tenancy.current_company()
    igst, cgst, sgst = expense_gst_split(amount, gst_rate, supplier_gstin, company)

    expense = Expense.objects.create(
        date=on_date, head=head, amount=amount, mode=mode, party=party, payee=payee,
        reference=reference, narration=narration, created_by=user,
        bank=bank if mode not in ("CASH", "CREDIT") else None,
        supplier_gstin=supplier_gstin, bill_no=(bill_no or "").strip()[:30], gst_rate=gst_rate,
        cgst=cgst, sgst=sgst, igst=igst, itc_eligible=itc_eligible)

    credit_account = party.account if mode == "CREDIT" else money_account(mode, bank)
    who = payee or (party.name if party else "")
    text = head.name + (f" - {who}" if who else "") + (f". {narration}" if narration else "")
    gst_total = cgst + sgst + igst
    entries = []
    if gst_total and itc_eligible:
        entries.append((head.account, "DR", amount - gst_total))
        for code, amt in (("IN_CGST", cgst), ("IN_SGST", sgst), ("IN_IGST", igst)):
            if amt:
                entries.append((system_account(code), "DR", amt))
    else:
        entries.append((head.account, "DR", amount))      # no credit: GST is part of the cost
    entries.append((credit_account, "CR", amount))
    expense.voucher = _write_voucher("EXPENSE", on_date, text[:300], entries, user)
    expense.save(update_fields=["voucher"])
    return expense


@transaction.atomic
def cancel_expense(expense, user=None) -> Expense:
    expense = Expense.objects.select_for_update().get(pk=expense.pk)
    if expense.cancelled_at:
        raise ValidationError("This expense is already cancelled.")
    flipped = [(ln.account, "CR" if ln.debit else "DR", ln.debit or ln.credit)
               for ln in expense.voucher.lines.select_related("account")]
    _write_voucher("EXPENSE", expense.date, f"CANCELLED: {expense.voucher.narration}"[:300], flipped, user)
    expense.cancelled_at = timezone.now()
    expense.save(update_fields=["cancelled_at"])
    return expense


# ---------------------------------------------------------------- paying GST (set-off of input credit)
def gst_position(as_on):
    """Tax payable (Output GST ledgers) and input credit available (Input GST ledgers) up to a date."""
    from . import gstr_calc as gc
    liability, credit = {}, {}
    for k in ("igst", "cgst", "sgst"):
        liability[k] = max(-account_balance(system_account("OUT_" + k.upper()), as_on), ZERO)
        credit[k] = max(account_balance(system_account("IN_" + k.upper()), as_on), ZERO)
    return liability, credit, gc.settlement_plan(liability, credit)


@transaction.atomic
def record_gst_settlement(as_on, on_date, mode="BANK", bank=None, reference="", user=None) -> GstSettlement:
    """
    Book a GST payment: input credit is set against output tax (credit side Input GST, debit side Output GST),
    and the remaining tax is paid in cash / from the bank.
    """
    liability, credit, plan = gst_position(as_on)
    if not plan["setoffs"] and not plan["cash"]:
        raise ValidationError("There is no GST payable or input credit to set off as on that date.")
    entries = []
    for c, l, amt in plan["setoffs"]:
        entries.append((system_account("OUT_" + l.upper()), "DR", amt))
        entries.append((system_account("IN_" + c.upper()), "CR", amt))
    cash_account = money_account(mode, bank)
    for l, amt in plan["cash"].items():
        entries.append((system_account("OUT_" + l.upper()), "DR", amt))
    if plan["cash_total"]:
        entries.append((cash_account, "CR", plan["cash_total"]))
    text = f"GST payment as on {as_on:%d-%m-%Y}" + (f", ref {reference}" if reference else "")
    voucher = _write_voucher("JOURNAL", on_date, text[:300], entries, user)
    return GstSettlement.objects.create(
        date=on_date, as_on=as_on, voucher=voucher, itc_used=plan["itc_used"], cash_paid=plan["cash_total"],
        reference=reference[:60], created_by=user,
        summary={"liability": {k: str(v) for k, v in liability.items()},
                 "credit": {k: str(v) for k, v in credit.items()},
                 "cash": {k: str(v) for k, v in plan["cash"].items()},
                 "carry": {k: str(v) for k, v in plan["carry"].items()},
                 "setoffs": [[c, l, str(a)] for c, l, a in plan["setoffs"]]})


@transaction.atomic
def cancel_gst_settlement(settlement, user=None) -> GstSettlement:
    settlement = GstSettlement.objects.select_for_update().get(pk=settlement.pk)
    if settlement.cancelled_at:
        raise ValidationError("This GST payment is already cancelled.")
    flipped = [(ln.account, "CR" if ln.debit else "DR", ln.debit or ln.credit)
               for ln in settlement.voucher.lines.select_related("account")]
    _write_voucher("JOURNAL", settlement.date, f"CANCELLED: {settlement.voucher.narration}"[:300], flipped, user)
    settlement.cancelled_at = timezone.now()
    settlement.save(update_fields=["cancelled_at"])
    return settlement
