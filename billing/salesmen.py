"""Salesmen / agents: list, add, and the sales + outstanding + commission report."""
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.timezone import localdate
from django.views.decorators.http import require_POST

from .gst_calc import ZERO
from .models import Invoice, Salesman
from .report_calc import fy_start
from .views import _parse_date, _period_links


@login_required
def salesman_list(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()[:100]
        try:
            pct = Decimal(request.POST.get("commission_pct") or "0")
            if pct < 0 or pct > 100:
                raise InvalidOperation
        except InvalidOperation:
            messages.error(request, "Commission must be a number between 0 and 100.")
            return redirect("salesman_list")
        if not name:
            messages.error(request, "Type the salesman's name.")
        elif Salesman.objects.filter(name__iexact=name).exists():
            messages.error(request, f"'{name}' already exists.")
        else:
            Salesman.objects.create(name=name, phone=request.POST.get("phone", "").strip()[:20], commission_pct=pct)
            messages.success(request, f"Added salesman {name}.")
        return redirect("salesman_list")
    return render(request, "billing/salesman_list.html", {"rows": Salesman.objects.all()})


@login_required
@require_POST
def salesman_toggle(request, pk):
    s = get_object_or_404(Salesman, pk=pk)
    s.is_active = not s.is_active
    s.save(update_fields=["is_active"])
    messages.success(request, f"{s.name} is now {'active' if s.is_active else 'hidden from the forms'}.")
    return redirect("salesman_list")


@login_required
def report_salesman(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), fy_start(today))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    names = {s.pk: s for s in Salesman.objects.all()}
    rows = {}
    bills = (Invoice.objects.filter(status="POSTED", is_proforma=False, date__range=(start, end),
                                    invoice_type__in=("SALE", "SALE_RETURN"))
             .annotate(settled=Sum("allocations__amount")).order_by())
    for b in bills:
        s = names.get(b.salesman_id)
        r = rows.setdefault(b.salesman_id, {"id": b.salesman_id, "name": s.name if s else "No salesman",
                                            "pct": s.commission_pct if s else ZERO, "count": 0,
                                            "taxable": ZERO, "sales": ZERO, "out": ZERO})
        sign = 1 if b.invoice_type == "SALE" else -1
        r["count"] += 1
        r["taxable"] += sign * b.taxable_value
        r["sales"] += sign * b.total
        if sign == 1:
            r["out"] += max(b.total - (b.settled or ZERO), ZERO)
    data = sorted(rows.values(), key=lambda r: (r["id"] is None, r["name"]))
    for r in data:
        r["commission"] = (r["taxable"] * r["pct"] / 100).quantize(Decimal("0.01"))
    total = {k: sum((r[k] for r in data), ZERO) for k in ("taxable", "sales", "out", "commission")}
    total["count"] = sum(r["count"] for r in data)
    return render(request, "billing/report_salesman.html", {
        "rows": data, "total": total, "start": start, "end": end, "company": request.company,
        "periods": _period_links(today)})
