"""Safety and control (audit log) plus the extra reports and Home-page figures."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.db.models import Q, Sum
from django.shortcuts import render
from django.utils.timezone import localdate

from . import banking, excel_export, reports, services
from . import stock as stock_book
from .gst_calc import ZERO
from .models import AuditLog, Division, Invoice, InvoiceLine, VoucherLine
from .report_calc import fy_start
from .views import _parse_date, _period_links

SIGN = {"SALE": 1, "SALE_RETURN": -1, "PURCHASE": 1, "PURCHASE_RETURN": -1}
MONTHS = ["Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar"]


def _month_index(d):
    return (d.month - 4) % 12


# =============================================================== audit log
@login_required
def audit_log(request):
    qs = AuditLog.objects.all()
    q = request.GET.get("q", "").strip()
    user, model, action = request.GET.get("user", ""), request.GET.get("model", ""), request.GET.get("action", "")
    start, end = request.GET.get("from", ""), request.GET.get("to", "")
    if q:
        qs = qs.filter(Q(object_repr__icontains=q) | Q(detail__icontains=q) | Q(reason__icontains=q))
    if user:
        qs = qs.filter(username=user)
    if model:
        qs = qs.filter(model_name=model)
    if action:
        qs = qs.filter(action=action)
    if start:
        qs = qs.filter(when__date__gte=_parse_date(start, date(2000, 1, 1)))
    if end:
        qs = qs.filter(when__date__lte=_parse_date(end, date(2100, 1, 1)))
    page = excel_export.pager(qs, 50).get_page(request.GET.get("page"))
    base = AuditLog.objects.all()
    return render(request, "billing/audit_log.html", {
        "page": page, "q": q, "user_f": user, "model_f": model, "action_f": action, "start": start, "end": end,
        "users": base.order_by().values_list("username", flat=True).distinct(),
        "models": base.order_by().values_list("model_name", flat=True).distinct(),
        "actions": ["CREATE", "UPDATE", "CANCEL", "DELETE"], "count": qs.count(), "company": request.company})


# =============================================================== outstanding by division
@login_required
def report_outstanding_division(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), fy_start(today))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    names = {d.pk: d.name for d in Division.objects.all()}
    rows = {}
    bills = (Invoice.objects.filter(status="POSTED", is_proforma=False, date__range=(start, end),
                                    invoice_type__in=("SALE", "PURCHASE"))
             .annotate(settled=Sum("allocations__amount")).order_by())
    for b in bills:
        r = rows.setdefault(b.division_id, {"id": b.division_id, "name": names.get(b.division_id, "No division"),
                                            "sales": ZERO, "sales_out": ZERO, "purch": ZERO, "purch_out": ZERO, "count": 0})
        settled = b.settled or ZERO
        r["count"] += 1
        if b.invoice_type == "SALE":
            r["sales"] += b.total
            r["sales_out"] += max(b.total - settled, ZERO)
        else:
            r["purch"] += b.total
            r["purch_out"] += max(b.total - settled, ZERO)
    data = sorted(rows.values(), key=lambda r: (r["id"] is None, r["name"]))
    total = {k: sum((r[k] for r in data), ZERO) for k in ("sales", "sales_out", "purch", "purch_out")}
    total["count"] = sum(r["count"] for r in data)
    return render(request, "billing/report_outstanding_division.html", {
        "rows": data, "total": total, "start": start, "end": end, "company": request.company,
        "periods": _period_links(today)})


# =============================================================== cash flow
@login_required
def report_cashflow(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), fy_start(today))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    accounts = [a for _, _, a in banking.money_accounts()]
    opening = sum((services.account_balance(a, upto=start - timedelta(days=1)) for a in accounts), ZERO)
    inflow, outflow = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    lines = (VoucherLine.objects.filter(account__in=accounts, voucher__date__range=(start, end))
             .exclude(voucher__voucher_type="CONTRA").select_related("voucher"))
    for ln in lines:
        key = (ln.voucher.date.year, ln.voucher.date.month)
        inflow[key] += ln.debit
        outflow[key] += ln.credit
    rows, running = [], opening
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        i, o = inflow[(y, m)], outflow[(y, m)]
        running += i - o
        rows.append({"label": date(y, m, 1).strftime("%b %Y"), "inflow": i, "outflow": o, "net": i - o, "closing": running})
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    total = {"inflow": sum((r["inflow"] for r in rows), ZERO), "outflow": sum((r["outflow"] for r in rows), ZERO)}
    total["net"] = total["inflow"] - total["outflow"]
    return render(request, "billing/report_cashflow.html", {
        "rows": rows, "total": total, "opening": opening, "closing": running, "start": start, "end": end,
        "company": request.company, "periods": _period_links(today)})


# =============================================================== Home page figures
def dashboard_extras(today, fy_year):
    """Monthly sales / purchases, top customers, top items and GST for the Home page."""
    fy_from, fy_to = date(fy_year, 4, 1), date(fy_year + 1, 3, 31)
    months = [{"label": MONTHS[i], "sales": ZERO, "purch": ZERO} for i in range(12)]
    cust = defaultdict(lambda: ZERO)
    for d, kind, total, pname in (Invoice.objects.filter(status="POSTED", is_proforma=False, date__range=(fy_from, fy_to))
                                  .values_list("date", "invoice_type", "total", "party__name")):
        sign = SIGN.get(kind)
        if sign is None:
            continue
        row = months[_month_index(d)]
        if kind.startswith("SALE"):
            row["sales"] += sign * total
            cust[pname] += sign * total
        else:
            row["purch"] += sign * total
    peak = max([r["sales"] for r in months] + [r["purch"] for r in months] + [Decimal(1)])
    for r in months:
        r["s_pct"] = int(max(r["sales"], ZERO) * 100 / peak)
        r["p_pct"] = int(max(r["purch"], ZERO) * 100 / peak)
    month_total = {"sales": sum((r["sales"] for r in months), ZERO), "purch": sum((r["purch"] for r in months), ZERO)}

    top_c = sorted(cust.items(), key=lambda kv: kv[1], reverse=True)[:5]
    top_customers = [{"name": n, "amount": a} for n, a in top_c if a]

    items = defaultdict(lambda: [ZERO, ZERO])
    for name, kind, qty, taxable in (InvoiceLine.objects.filter(
            invoice__status="POSTED", invoice__is_proforma=False, invoice__date__range=(fy_from, fy_to),
            invoice__invoice_type__in=("SALE", "SALE_RETURN")).values_list(
            "item__name", "invoice__invoice_type", "qty", "taxable_value")):
        s = 1 if kind == "SALE" else -1
        items[name][0] += s * qty
        items[name][1] += s * taxable
    top_i = sorted(items.items(), key=lambda kv: kv[1][1], reverse=True)[:5]
    top_items = [{"name": n, "qty": v[0], "amount": v[1]} for n, v in top_i if v[1]]

    first = today.replace(day=1)
    out_m = in_m = ZERO
    for code in ("OUT_CGST", "OUT_SGST", "OUT_IGST"):
        a = VoucherLine.objects.filter(account=services.system_account(code), voucher__date__range=(first, today)
                                       ).aggregate(dr=Sum("debit"), cr=Sum("credit"))
        out_m += (a["cr"] or ZERO) - (a["dr"] or ZERO)
    for code in ("IN_CGST", "IN_SGST", "IN_IGST"):
        a = VoucherLine.objects.filter(account=services.system_account(code), voucher__date__range=(first, today)
                                       ).aggregate(dr=Sum("debit"), cr=Sum("credit"))
        in_m += (a["dr"] or ZERO) - (a["cr"] or ZERO)
    liability, credit, _plan = services.gst_position(today)
    owed, avail = sum(liability.values(), ZERO), sum(credit.values(), ZERO)
    gst = {"out_month": out_m, "in_month": in_m, "net_month": out_m - in_m, "owed": owed, "credit": avail,
           "payable": max(owed - avail, ZERO)}
    money = [{"key": k, "name": label, "balance": services.account_balance(acct)}
             for k, label, acct in banking.money_accounts()]
    tracking = stock_book.enabled()
    stock = {"value": reports.stock_at(today), "tracking": tracking,
             "qty": sum((v["qty"] for v in stock_book.summary(today).values()), ZERO) if tracking else None}
    return {"stock": stock, "money": money, "money_total": sum((m["balance"] for m in money), ZERO), "months": months, "month_total": month_total, "top_customers": top_customers,
            "top_customers_total": sum((c["amount"] for c in top_customers), ZERO),
            "top_items": top_items, "top_items_total": sum((i["amount"] for i in top_items), ZERO),
            "gst": gst, "chart_year": f"{fy_year}-{str(fy_year + 1)[2:]}"}
