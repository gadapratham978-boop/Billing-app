"""HSN-wise sales / purchase totals by month and by financial year. Pure Python (no Django)."""
from collections import defaultdict
from decimal import Decimal

ZERO = Decimal("0.00")
MEASURES = {"taxable": "Taxable value", "tax": "GST", "total": "Invoice value", "qty": "Quantity"}
MONTHS = ["Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar"]


def fy_start_year(d) -> int:
    return d.year if d.month >= 4 else d.year - 1


def fy_label(start_year: int) -> str:
    return f"{start_year}-{str(start_year + 1)[-2:]}"


def month_labels(start_year: int) -> list:
    return [f"{m} {start_year if i < 9 else start_year + 1}" for i, m in enumerate(MONTHS)]


def _month_index(d) -> int:
    return (d.month - 4) % 12          # April = 0 ... March = 11


def _items_text(names) -> str:
    names = sorted(names)
    return ", ".join(names[:3]) + (f" (+{len(names) - 3} more)" if len(names) > 3 else "")


def _signed(r, measure):
    return r["sign"] * r[measure]


def rate_text(rate) -> str:
    """5.00 -> '5%', 2.50 -> '2.5%'."""
    t = f"{Decimal(rate):f}"
    if "." in t:
        t = t.rstrip("0").rstrip(".")
    return (t or "0") + "%"


def build_month_report(rows, start_year, measure) -> dict:
    """One row per HSN and GST rate (the same HSN at two rates shows as two rows), one column per month."""
    cells = defaultdict(lambda: [ZERO] * 12)
    items = defaultdict(set)
    for r in rows:
        if fy_start_year(r["date"]) != start_year:
            continue
        key = (r["hsn"], r["rate"])
        cells[key][_month_index(r["date"])] += _signed(r, measure)
        items[key].add(r["item"])
    out = [{"hsn": h, "rate": rt, "rate_text": rate_text(rt), "items": _items_text(items[(h, rt)]), "cells": c, "total": sum(c, ZERO)}
           for (h, rt), c in sorted(cells.items(), key=lambda kv: (kv[0][0], kv[0][1]))]
    return {"months": month_labels(start_year), "rows": out,
            "col_totals": [sum((r["cells"][i] for r in out), ZERO) for i in range(12)],
            "grand": sum((r["total"] for r in out), ZERO)}


def build_year_report(rows, measure) -> dict:
    """One row per HSN and GST rate, one column per financial year that has data."""
    years = sorted({fy_start_year(r["date"]) for r in rows})
    cells = defaultdict(lambda: defaultdict(lambda: ZERO))
    items = defaultdict(set)
    for r in rows:
        key = (r["hsn"], r["rate"])
        cells[key][fy_start_year(r["date"])] += _signed(r, measure)
        items[key].add(r["item"])
    out = []
    for key in sorted(cells, key=lambda k: (k[0], k[1])):
        vals = [cells[key][y] for y in years]
        out.append({"hsn": key[0], "rate": key[1], "rate_text": rate_text(key[1]), "items": _items_text(items[key]),
                    "cells": vals, "total": sum(vals, ZERO)})
    return {"years": [fy_label(y) for y in years], "rows": out,
            "col_totals": [sum((r["cells"][i] for r in out), ZERO) for i in range(len(years))],
            "grand": sum((r["total"] for r in out), ZERO)}


def build_hsn_detail(rows, hsn, start_year, rate=None) -> dict:
    """Everything about one HSN code (at one GST rate if `rate` is given) in one financial year:
    each month's figures, the items under it, and a split by GST rate."""
    months = [{"label": lbl, "qty": ZERO, "taxable": ZERO, "tax": ZERO, "total": ZERO} for lbl in month_labels(start_year)]
    items, rates = {}, {}
    for r in rows:
        if r["hsn"] != hsn or fy_start_year(r["date"]) != start_year:
            continue
        rt = rates.setdefault(r["rate"], {"rate": r["rate"], "rate_text": rate_text(r["rate"]),
                                         "qty": ZERO, "taxable": ZERO, "tax": ZERO, "total": ZERO})
        for k in ("qty", "taxable", "tax", "total"):
            rt[k] += _signed(r, k)
        if rate is not None and r["rate"] != rate:
            continue
        m = months[_month_index(r["date"])]
        it = items.setdefault(r["item"], {"item": r["item"], "qty": ZERO, "taxable": ZERO, "tax": ZERO, "total": ZERO})
        for k in ("qty", "taxable", "tax", "total"):
            m[k] += _signed(r, k)
            it[k] += _signed(r, k)
    totals = {k: sum((m[k] for m in months), ZERO) for k in ("qty", "taxable", "tax", "total")}
    return {"months": months, "totals": totals, "items": sorted(items.values(), key=lambda x: -x["taxable"]),
            "rates": [rates[k] for k in sorted(rates)], "rate_text": rate_text(rate) if rate is not None else ""}
