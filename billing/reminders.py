"""Payment reminders: overdue customers with a ready-to-send WhatsApp / SMS message."""
from datetime import timedelta
from decimal import Decimal
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.utils.timezone import localdate

from . import services
from .gst_calc import ZERO
from .helpers import inr
from .models import Invoice


def _phone(raw):
    digits = "".join(c for c in (raw or "") if c.isdigit())
    if len(digits) == 10:
        digits = "91" + digits
    return digits if len(digits) >= 11 else ""


def build(today, min_days=1, rate=ZERO):
    parties = {}
    bills = (Invoice.objects.filter(invoice_type="SALE", status="POSTED", is_proforma=False)
             .select_related("party").order_by("date", "id"))
    for inv in bills:
        due_amt = services.invoice_outstanding(inv)
        if due_amt <= 0:
            continue
        due_on = inv.date + timedelta(days=inv.party.credit_days or 0)
        late = (today - due_on).days
        if late < min_days:
            continue
        interest = (due_amt * rate / 100 * late / 365).quantize(Decimal("0.01")) if rate else ZERO
        p = parties.setdefault(inv.party_id, {"party": inv.party, "bills": [], "amount": ZERO, "interest": ZERO, "max_late": 0})
        p["bills"].append({"number": inv.number, "date": inv.date, "due_on": due_on, "late": late, "amount": due_amt, "interest": interest})
        p["amount"] += due_amt
        p["interest"] += interest
        p["max_late"] = max(p["max_late"], late)
    from .models import Party
    from .report_calc import fy_start
    for p in Party.objects.filter(is_active=True, opening_balance__gt=0):
        if p.is_creditor:
            continue
        op = services.opening_outstanding(p, "RECEIPT")
        late = (today - fy_start(today)).days          # brought forward: counted from the start of this financial year
        if op <= 0 or late < min_days:
            continue
        interest = (op * rate / 100 * late / 365).quantize(Decimal("0.01")) if rate else ZERO
        row = parties.setdefault(p.pk, {"party": p, "bills": [], "amount": ZERO, "interest": ZERO, "max_late": 0})
        row["bills"].insert(0, {"number": "Opening balance", "date": None, "due_on": None, "late": late, "amount": op, "interest": interest})
        row["amount"] += op
        row["interest"] += interest
        row["max_late"] = max(row["max_late"], late)
    return sorted(parties.values(), key=lambda r: -r["amount"])


def message(company, row):
    lines = [f"Dear {row['party'].name},", "",
             f"This is a friendly reminder from {company.name}. As per our records, these bills are overdue:"]
    for b in row["bills"]:
        if b["date"] is None:
            lines.append(f"- Balance brought forward: Rs {inr(b['amount'])}")
        else:
            lines.append(f"- {b['number']} dated {b['date']:%d-%m-%Y}: Rs {inr(b['amount'])} ({b['late']} days overdue)")
    lines.append(f"Total overdue: Rs {inr(row['amount'])}")
    if row["interest"]:
        lines.append(f"Interest for the delay: Rs {inr(row['interest'])}")
        lines.append(f"Total payable: Rs {inr(row['amount'] + row['interest'])}")
    lines += ["", "Kindly arrange the payment at the earliest. Please ignore this message if already paid.", "Thank you."]
    return "\n".join(lines)


@login_required
def reminder_list(request):
    today = localdate()
    try:
        min_days = max(int(request.GET.get("min_days", 1)), 0)
    except ValueError:
        min_days = 1
    try:
        rate = max(Decimal(request.GET.get("rate") or "0"), ZERO)
    except Exception:
        rate = ZERO
    rows = build(today, min_days, rate)
    for r in rows:
        r["text"] = message(request.company, r)
        ph = _phone(r["party"].phone)
        r["phone"] = ph
        r["wa"] = f"https://wa.me/{ph}?text={quote(r['text'])}" if ph else ""
        r["sms"] = f"sms:+{ph}?body={quote(r['text'])}" if ph else ""
    from . import messaging
    total = {"amount": sum((r["amount"] for r in rows), ZERO), "interest": sum((r["interest"] for r in rows), ZERO),
             "bills": sum(len(r["bills"]) for r in rows)}
    return render(request, "billing/reminder_list.html", {
        "rows": rows, "total": total, "live": messaging.live(), "min_days": min_days, "rate": rate if rate else "", "today": today,
        "company": request.company})


def _links(party, text):
    ph = _phone(party.phone)
    return {"wa": f"https://wa.me/{ph}?text={quote(text)}" if ph else "",
            "sms": f"sms:+{ph}?body={quote(text)}" if ph else ""}


def balance_text(company, party, balance):
    if balance > 0:
        return (f"Dear {party.name},\n\nThis is a reminder from {company.name}. As per our books your outstanding "
                f"balance is Rs {inr(balance)}. Kindly arrange the payment at the earliest. "
                f"Please ignore this message if already paid.\nThank you.")
    if balance < 0:
        return (f"Dear {party.name},\n\nThis is to confirm from {company.name} that, as per our books, a balance of "
                f"Rs {inr(-balance)} is payable to you. Please share your statement if it differs.\nThank you.")
    return f"Dear {party.name},\n\nYour account with {company.name} is fully settled. Thank you."


def entry_text(company, party, row):
    if row["receipt"]:
        return (f"Dear {party.name},\n\nWe have received Rs {inr(row['receipt'])} on {row['date']:%d-%m-%Y} "
                f"(voucher {row['voucher']}). Thank you.\n- {company.name}")
    return (f"Dear {party.name},\n\nWe have paid Rs {inr(row['payment'])} to you on {row['date']:%d-%m-%Y} "
            f"(voucher {row['voucher']}). Kindly confirm receipt.\n- {company.name}")


def balance_links(company, party, balance):
    """WhatsApp / SMS links for a party's current balance (Dr = they owe us, Cr = we owe them)."""
    return _links(party, balance_text(company, party, balance))


def entry_links(company, party, row):
    """WhatsApp / SMS acknowledgement for one cash-book entry (money received from / paid to a party)."""
    return _links(party, entry_text(company, party, row))


@login_required
@require_POST
def message_send(request):
    """'Send now': sends the message straight through the configured WhatsApp / SMS provider."""
    from . import messaging
    from .models import Party, VoucherLine
    from .views import safe_next
    back = safe_next(request, reverse("reminder_list"))
    channel, kind = request.POST.get("channel"), request.POST.get("kind")
    party = get_object_or_404(Party, pk=request.POST.get("party"))
    ph = _phone(party.phone)
    if not ph:
        messages.error(request, f"{party.name} has no valid phone number.")
        return redirect(back)
    company, amount = request.company, ""
    if kind == "overdue":
        row = next((r for r in build(localdate()) if r["party"].pk == party.pk), None)
        if not row:
            messages.error(request, f"{party.name} has nothing overdue now.")
            return redirect(back)
        text, amount = message(company, row), row["amount"]
    elif kind == "entry":
        ln = get_object_or_404(VoucherLine.objects.select_related("voucher"), pk=request.POST.get("line"))
        row = {"receipt": ln.debit, "payment": ln.credit, "date": ln.voucher.date, "voucher": ln.voucher.number}
        text, amount = entry_text(company, party, row), (ln.debit or ln.credit)
    else:
        bal = services.account_balance(party.account)
        text, amount = balance_text(company, party, bal), abs(bal)
    try:
        done = messaging.send(channel, ph, text, name=party.name, amount=inr(amount) if amount != "" else "", company=company.name)
        messages.success(request, f"{party.name}: {done}")
    except messaging.MessageError as e:
        messages.error(request, f"{party.name}: {e}")
    return redirect(back)
