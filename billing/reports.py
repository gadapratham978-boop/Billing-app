"""Loads ledger data from the database and hands it to report_calc."""
from datetime import timedelta

from django.db.models import Sum

from . import profit_calc as pcalc
from . import report_calc as rc
from . import tenancy
from . import stock as stock_book
from .models import Account, InvoiceLine, Item, Party, StockValue, VoucherLine

ZERO = rc.ZERO


def load_accounts():
    party_ids = set(Party.objects.exclude(account__isnull=True).values_list("account_id", flat=True))
    out = []
    for a in Account.objects.all():
        opening = a.opening_balance if a.opening_side == "DR" else -a.opening_balance
        out.append(rc.Acct(a.id, a.name, a.code, a.group, opening, a.id in party_ids))
    return out


def movement(start=None, end=None) -> dict:
    """{account_id: debit - credit} for vouchers dated within start..end."""
    qs = VoucherLine.objects.all()
    if tenancy.current_id():
        qs = qs.filter(voucher__company_id=tenancy.current_id())
    if start:
        qs = qs.filter(voucher__date__gte=start)
    if end:
        qs = qs.filter(voucher__date__lte=end)
    return {r["account"]: (r["dr"] or ZERO) - (r["cr"] or ZERO)
            for r in qs.values("account").annotate(dr=Sum("debit"), cr=Sum("credit"))}


def stock_at(on_date):
    """Stock value on a date: always the latest amount typed in on the Stock value page (quantities are for reference only)."""
    sv = StockValue.objects.filter(date__lte=on_date).order_by("-date", "-id").first()
    return sv.amount if sv else ZERO


def _add(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = out.get(k, ZERO) + v
    return out


def profit_and_loss(start, end) -> dict:
    r = rc.build_profit_loss(load_accounts(), movement(start, end),
                             stock_at(start - timedelta(days=1)), stock_at(end))
    r["has_stock"] = StockValue.objects.exists()
    return r


def _balances(as_on):
    accts = load_accounts()
    fy0 = rc.fy_start(as_on)
    prev_end = fy0 - timedelta(days=1)
    mv_before, mv_current = movement(end=prev_end), movement(start=fy0, end=as_on)
    total_mv = _add(mv_before, mv_current)
    balances = {a.id: a.opening + total_mv.get(a.id, ZERO) for a in accts}
    return accts, balances, mv_before, mv_current, prev_end


def balance_sheet(as_on) -> dict:
    accts, balances, mv_before, mv_current, prev_end = _balances(as_on)
    s_before, s_end = stock_at(prev_end), stock_at(as_on)
    retained, current = rc.profit_parts(accts, mv_before, mv_current, s_before, s_end)
    r = rc.build_balance_sheet(accts, balances, s_end, retained, current)
    r["has_stock"] = StockValue.objects.exists()
    return r


def trial_balance(as_on) -> dict:
    accts, balances, *_ = _balances(as_on)
    return rc.build_trial_balance(accts, balances)


# ---------------------------------------------------------------- profit by item / customer
def _line_qs(types, status="POSTED"):
    qs = InvoiceLine.objects.filter(invoice__status=status, invoice__invoice_type__in=types) \
        .select_related("item", "invoice__party")
    if tenancy.current_id():
        qs = qs.filter(invoice__company_id=tenancy.current_id())
    return qs


def cost_basis(as_on) -> dict:
    """Cost per unit for each item: stock-book average if stock is tracked, else average purchase cost."""
    purchases = [{"item_id": l.item_id, "sign": 1 if l.invoice.invoice_type == "PURCHASE" else -1,
                  "qty": l.qty, "taxable": l.taxable_value}
                 for l in _line_qs(("PURCHASE", "PURCHASE_RETURN")).filter(invoice__date__lte=as_on)]
    costs = dict(Item.objects.values_list("id", "purchase_price"))   # used when an item was never bought
    costs.update(pcalc.weighted_cost(purchases))
    return costs


def profit_by(start, end, group) -> dict:
    rows = [{"item_id": l.item_id, "item_name": l.item.name, "party_id": l.invoice.party_id,
             "party_name": l.invoice.party.name,
             "sign": 1 if l.invoice.invoice_type == "SALE" else -1,
             "qty": l.qty, "taxable": l.taxable_value}
            for l in _line_qs(("SALE", "SALE_RETURN")).filter(invoice__date__range=(start, end))]
    return pcalc.profit_by(rows, cost_basis(end), group)


# ---------------------------------------------------------------- HSN-wise sales / purchases
def hsn_rows(kind) -> list:
    """Every posted bill line as a plain row. Returns and credit/debit notes count as minus."""
    purchase = kind == "purchase"
    types = ("PURCHASE", "PURCHASE_RETURN") if purchase else ("SALE", "SALE_RETURN")
    plus = "PURCHASE" if purchase else "SALE"
    return [{"hsn": l.hsn_code, "rate": l.gst_rate, "item": l.item.name, "date": l.invoice.date,
             "sign": 1 if l.invoice.invoice_type == plus else -1, "qty": l.qty, "taxable": l.taxable_value,
             "tax": l.cgst_amount + l.sgst_amount + l.igst_amount, "total": l.line_total}
            for l in _line_qs(types)]
