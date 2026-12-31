"""How the Opening Balance Control is worked out: the balances carried forward from last year, with opening stock."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils.timezone import localdate

from . import report_calc as rc
from . import trial_tree
from .gst_calc import ZERO
from .views import _parse_date


@login_required
def report_obc(request):
    as_on = _parse_date(request.GET.get("on"), localdate())
    items, ostock, control = trial_tree.carry_forward(as_on)
    rows = [{"name": n, "group": g, "dr": v if v > 0 else ZERO, "cr": -v if v < 0 else ZERO} for n, g, v in items]
    if ostock:
        rows.append({"name": "Opening Stock", "group": "Stock (Stock value page)", "dr": ostock, "cr": ZERO})
    dr = sum((r["dr"] for r in rows), ZERO)
    cr = sum((r["cr"] for r in rows), ZERO)
    ctrl_dr, ctrl_cr = (control, ZERO) if control > 0 else (ZERO, -control)
    return render(request, "billing/report_obc.html", {
        "rows": rows, "as_on": as_on, "dr": dr, "cr": cr, "diff": dr - cr, "control": control,
        "ctrl_dr": ctrl_dr, "ctrl_cr": ctrl_cr, "total": max(dr + ctrl_dr, cr + ctrl_cr),
        "year_start": rc.fy_start(as_on), "company": request.company})
