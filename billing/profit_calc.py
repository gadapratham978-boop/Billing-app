"""Profit by item / by customer. Pure Python (no Django)."""
from decimal import Decimal

ZERO = Decimal("0.00")
Q2 = Decimal("0.01")


def profit_by(rows, costs, group="item") -> dict:
    """
    rows : dicts with item_id, item_name, party_id, party_name, sign (+1 sale, -1 sale return), qty, taxable
    costs: {item_id: cost per unit}
    Sales are without GST. Returns {"rows": [...], "totals": {...}} sorted by profit, best first.
    """
    agg = {}
    for r in rows:
        key = (r["item_id"], r["item_name"]) if group == "item" else (r["party_id"], r["party_name"])
        a = agg.setdefault(key, {"id": key[0], "name": key[1], "qty": ZERO, "sales": ZERO, "cost": ZERO})
        a["qty"] += r["sign"] * r["qty"]
        a["sales"] += r["sign"] * r["taxable"]
        a["cost"] += r["sign"] * r["qty"] * costs.get(r["item_id"], ZERO)

    out = []
    for a in agg.values():
        a["cost"] = a["cost"].quantize(Q2)
        a["profit"] = a["sales"] - a["cost"]
        a["margin"] = (a["profit"] / a["sales"] * 100).quantize(Q2) if a["sales"] else None
        out.append(a)
    out.sort(key=lambda a: a["profit"], reverse=True)

    t_sales = sum((a["sales"] for a in out), ZERO)
    t_cost = sum((a["cost"] for a in out), ZERO)
    totals = {"sales": t_sales, "cost": t_cost, "profit": t_sales - t_cost,
              "margin": ((t_sales - t_cost) / t_sales * 100).quantize(Q2) if t_sales else None,
              "qty": sum((a["qty"] for a in out), ZERO)}
    return {"rows": out, "totals": totals}


def weighted_cost(purchase_rows) -> dict:
    """
    Average cost per unit from purchase bills, for companies that do not track stock.
    purchase_rows: dicts with item_id, sign (+1 purchase, -1 purchase return), qty, taxable
    """
    qty, val = {}, {}
    for r in purchase_rows:
        qty[r["item_id"]] = qty.get(r["item_id"], ZERO) + r["sign"] * r["qty"]
        val[r["item_id"]] = val.get(r["item_id"], ZERO) + r["sign"] * r["taxable"]
    return {i: (val[i] / qty[i]).quantize(Decimal("0.0001")) for i in qty if qty[i] > 0}
