"""GSTR-9 (annual return) working sheet, worked out from the books. A guide for filing, not a filed return."""
from collections import defaultdict
from datetime import date

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils.timezone import localdate

from . import gst_returns
from .gst_calc import ZERO

KEYS = ("taxable", "igst", "cgst", "sgst")


def _z():
    return dict.fromkeys(KEYS, ZERO)


def _add(target, line, sign=1):
    for k in KEYS:
        target[k] += sign * line[k]


def _total(*parts, minus=()):
    t = _z()
    for p in parts:
        for k in KEYS:
            t[k] += p[k]
    for p in minus:
        for k in KEYS:
            t[k] -= p[k]
    return t


def build(fy, company):
    start, end = date(fy, 4, 1), date(fy + 1, 3, 31)
    docs = gst_returns._load(start, end, ("SALE", "SALE_RETURN", "PURCHASE", "PURCHASE_RETURN"), ("POSTED",))
    b2c, b2b, credit, nil_out = _z(), _z(), _z(), _z()
    buy, buy_blocked, nil_in = _z(), _z(), _z()
    hsn = defaultdict(lambda: {"uqc": "", "desc": "", "qty": ZERO, **_z()})
    for d in docs:
        if d["type"] in ("SALE", "SALE_RETURN"):
            sign = 1 if d["type"] == "SALE" else -1
            for l in d["lines"]:
                if l["rate"] > 0:
                    if d["type"] == "SALE_RETURN":
                        _add(credit, l)
                    else:
                        _add(b2b if d["gstin"] else b2c, l)
                else:
                    _add(nil_out, l, sign)
                key = (l["hsn"], l["rate"])
                h = hsn[key]
                h["uqc"], h["desc"] = l["uqc"], l["desc"]
                h["qty"] += sign * l["qty"]
                _add(h, l, sign)
        else:
            sign = 1 if d["type"] == "PURCHASE" else -1
            for l in d["lines"]:
                if l["rate"] > 0:
                    _add(buy if d.get("itc_eligible", True) else buy_blocked, l, sign)
                else:
                    _add(nil_in, l, sign)
    exp_itc, exp_blocked = gst_returns.expense_credit(start, end)
    exp, exp_bl = _z(), _z()
    for k in ("igst", "cgst", "sgst"):
        exp[k], exp_bl[k] = exp_itc[k], exp_blocked[k]

    t4 = _total(b2c, b2b, minus=(credit,))
    itc_total = _total(buy, exp)
    blocked_total = _total(buy_blocked, exp_bl)
    months = gst_returns.year_rows(fy, company)
    paid = {"payable": sum((r["output_tax"] for r in months), ZERO), "cash": sum((r["cash"] for r in months), ZERO)}
    paid["itc"] = paid["payable"] - paid["cash"]
    sections = [
        {"title": "4. Outward supplies on which tax is payable", "rows": [
            ("4A", "Supplies to unregistered persons (B2C)", b2c), ("4B", "Supplies to registered persons (B2B)", b2b),
            ("4I", "Less: credit notes (sales returns)", credit)], "total": ("4N", "Total taxable outward supplies (net)", t4)},
        {"title": "5. Outward supplies with no tax (nil-rated / exempt)", "rows": [
            ("5", "Nil-rated and exempted sales (net of returns)", nil_out)], "total": ("", "Total", nil_out)},
        {"title": "6. Input tax credit availed", "rows": [
            ("6B", "Inputs from purchase bills (net of purchase returns)", buy),
            ("6B", "Input services and expenses", exp)], "total": ("6J", "Total ITC availed", itc_total)},
        {"title": "7. Credit not claimed (blocked / ineligible) - for information", "rows": [
            ("7", "Blocked credit on purchase bills", buy_blocked), ("7", "Blocked credit on expenses", exp_bl)],
         "total": ("", "Total blocked credit", blocked_total)},
        {"title": "Nil-rated purchases (inward supplies)", "rows": [("5", "Nil-rated and exempt inward supplies (net)", nil_in)],
         "total": ("", "Total", nil_in)},
    ]
    hsn_rows = [{"hsn": k[0], "rate": k[1], **v} for k, v in sorted(hsn.items(), key=lambda kv: (kv[0][0], kv[0][1]))]
    hsn_total = _total(*[{k: r[k] for k in KEYS} for r in hsn_rows])
    hsn_qty = sum((r["qty"] for r in hsn_rows), ZERO)
    return {"sections": sections, "paid": paid, "hsn_rows": hsn_rows, "hsn_total": hsn_total, "hsn_qty": hsn_qty,
            "start": start, "end": end}


@login_required
def report_gstr9(request):
    today = localdate()
    default = today.year if today.month >= 4 else today.year - 1
    try:
        fy = int(request.GET.get("fy", default))
    except ValueError:
        fy = default
    data = build(fy, request.company)
    return render(request, "billing/gstr9.html", {
        **data, "fy": fy, "fy_label": f"{fy}-{str(fy + 1)[-2:]}", "years": range(default - 4, default + 1),
        "company": request.company})
