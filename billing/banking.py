"""Cash book, bank book, day book, contra, bank reconciliation and post-dated cheques."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from . import banking_calc as bc
from . import services
from .models import BankAccount, PostDatedCheque, Voucher, VoucherLine

ZERO = Decimal("0.00")


def money_accounts():
    """[(key, label, ledger account)] for cash and every active bank."""
    services.default_bank()   # makes sure the original bank ledger shows up as a bank
    out = [("cash", "Cash in hand", services.system_account("CASH"))]
    for b in BankAccount.objects.filter(is_active=True):
        out.append((f"bank:{b.pk}", b.name, b.account))
    return out


# ------------------------------------------------------------------ books
def book_statement(account, start, end) -> dict:
    """Cash / bank book: receipts (debits) and payments (credits) with the other side of each entry."""
    opening = services.account_balance(account, upto=start - timedelta(days=1))
    lines = list(VoucherLine.objects.filter(account=account, voucher__date__range=(start, end))
                 .select_related("voucher").order_by("voucher__date", "voucher_id", "id"))
    others = defaultdict(list)
    acc_ids = defaultdict(list)
    ids = {ln.voucher_id for ln in lines}
    if ids:
        for ol in VoucherLine.objects.filter(voucher_id__in=ids).exclude(account=account).select_related("account"):
            others[ol.voucher_id].append(ol.account.name)
            acc_ids[ol.voucher_id].append(ol.account_id)
    rows, running = [], opening
    for ln in lines:
        running += ln.debit - ln.credit
        rows.append({"line_id": ln.id, "date": ln.voucher.date, "voucher": ln.voucher.number,
                     "type": ln.voucher.get_voucher_type_display(),
                     "particulars": ", ".join(others[ln.voucher_id]), "narration": ln.voucher.narration, "account_ids": acc_ids[ln.voucher_id],
                     "receipt": ln.debit, "payment": ln.credit, "balance": running, "cleared_on": ln.cleared_on})
    return {"opening": opening, "rows": rows, "closing": running,
            "total_receipts": sum((r["receipt"] for r in rows), ZERO),
            "total_payments": sum((r["payment"] for r in rows), ZERO)}


def daybook(start, end, vtype="") -> list:
    qs = Voucher.objects.filter(date__range=(start, end)).prefetch_related("lines__account").order_by("date", "id")
    if vtype in Voucher.Type.values:
        qs = qs.filter(voucher_type=vtype)
    out = []
    for v in qs:
        lines = list(v.lines.all())
        out.append({"voucher": v, "lines": lines, "total": sum((ln.debit for ln in lines), ZERO)})
    return out


# ------------------------------------------------------------------ contra (cash <-> bank, bank <-> bank)
@transaction.atomic
def record_contra(src, dst, amount, on_date, reference="", narration="", user=None) -> Voucher:
    amount = Decimal(amount)
    if amount <= 0:
        raise ValidationError("Amount must be more than zero.")
    allowed = {a.id for _, _, a in money_accounts()}
    if src.id not in allowed or dst.id not in allowed:
        raise ValidationError("Transfers are only between cash and bank accounts.")
    if src.id == dst.id:
        raise ValidationError("Choose two different accounts.")
    text = f"Transfer {src.name} to {dst.name}"
    if reference:
        text += f" ({reference})"
    if narration:
        text += f". {narration}"
    return services._write_voucher("CONTRA", on_date, text[:300], [(dst, "DR", amount), (src, "CR", amount)], user)


# ------------------------------------------------------------------ bank reconciliation
def _uncleared(account, as_on):
    """Entries the bank had not processed by the date: never cleared, or cleared after it."""
    return (VoucherLine.objects.filter(account=account, voucher__date__lte=as_on)
            .filter(Q(cleared_on__isnull=True) | Q(cleared_on__gt=as_on))
            .select_related("voucher").order_by("voucher__date", "id"))


def reconcile_summary(account, as_on) -> dict:
    book = services.account_balance(account, upto=as_on)
    lines = list(_uncleared(account, as_on))
    deposits = sum((ln.debit for ln in lines), ZERO)
    payments = sum((ln.credit for ln in lines), ZERO)
    return {"book": book, "lines": lines, "deposits": deposits, "payments": payments,
            "expected_bank": bc.bank_balance(book, deposits, payments)}


def recently_cleared(account, as_on, days=60):
    return list(VoucherLine.objects.filter(account=account, cleared_on__isnull=False,
                                           cleared_on__gte=as_on - timedelta(days=days), cleared_on__lte=as_on)
                .select_related("voucher").order_by("-cleared_on", "-id"))


def mark_cleared(account, line_ids, on_date) -> int:
    return VoucherLine.objects.filter(id__in=line_ids, account=account).update(cleared_on=on_date)


def unmark_cleared(account, line_ids) -> int:
    return VoucherLine.objects.filter(id__in=line_ids, account=account).update(cleared_on=None)


# ------------------------------------------------------------------ post-dated cheques
@transaction.atomic
def realise_pdc(pdc, on_date, bank=None, user=None):
    """The cheque cleared: make the receipt/payment entry, settle the oldest bills, mark it cleared at the bank."""
    pdc = PostDatedCheque.objects.select_for_update().get(pk=pdc.pk)
    if pdc.status != "PENDING":
        raise ValidationError("Only a pending cheque can be marked as cleared.")
    bank = bank or pdc.bank or services.default_bank()
    direction = "RECEIPT" if pdc.direction == "RECEIVED" else "PAYMENT"
    payment = services.record_payment(
        party=pdc.party, direction=direction, amount=pdc.amount, on_date=on_date, mode="CHEQUE",
        reference=f"Cheque {pdc.cheque_no}",
        narration=(pdc.narration or f"Cheque {pdc.cheque_no} {pdc.drawee_bank}").strip()[:300],
        allocations=services.auto_allocate(pdc.party, direction, pdc.amount), user=user, bank=bank)
    VoucherLine.objects.filter(voucher=payment.voucher, account=bank.account).update(cleared_on=on_date)
    pdc.status, pdc.payment, pdc.cleared_on, pdc.bank = "CLEARED", payment, on_date, bank
    pdc.save(update_fields=["status", "payment", "cleared_on", "bank"])
    return pdc


@transaction.atomic
def close_pdc(pdc, status, note=""):
    """Bounced or cancelled/returned. Nothing was booked, so there is nothing to reverse."""
    pdc = PostDatedCheque.objects.select_for_update().get(pk=pdc.pk)
    if pdc.status != "PENDING":
        raise ValidationError("Only a pending cheque can be changed.")
    if status not in ("BOUNCED", "CANCELLED"):
        raise ValidationError("Unknown status.")
    pdc.status = status
    if note:
        pdc.narration = f"{pdc.narration} | {note}".strip(" |")[:300]
    pdc.save(update_fields=["status", "narration"])
    return pdc
