"""
Stock quantity and value maths. Pure Python (no Django).

Valuation method: weighted average cost.
  * Opening stock, purchases and purchase returns form the "cost pool".
  * Average cost = pool value / pool quantity.
  * Sales, sale returns and adjustments change the quantity only and are valued at that average.
  * Stock is never valued below zero (selling more than you hold does not make stock negative in money).
"""
from collections import defaultdict
from decimal import Decimal

ZERO = Decimal("0")
Q2 = Decimal("0.01")
Q4 = Decimal("0.0001")
COST_KINDS = {"OPENING", "PURCHASE", "PURCHASE_RETURN"}
INVOICE_SIGN = {"SALE": -1, "SALE_RETURN": 1, "PURCHASE": 1, "PURCHASE_RETURN": -1}


def summarize(movements, as_on=None, fallback=None) -> dict:
    """
    movements: iterable of (item_id, date, qty, kind, unit_cost)
    fallback:  {item_id: cost} used when an item has no purchase history yet
    Returns {item_id: {"qty", "avg_cost", "value"}}
    """
    fallback = fallback or {}
    qty = defaultdict(lambda: ZERO)
    pool_q = defaultdict(lambda: ZERO)
    pool_v = defaultdict(lambda: ZERO)
    for item_id, d, q, kind, cost in movements:
        if as_on is not None and d > as_on:
            continue
        qty[item_id] += q
        if kind in COST_KINDS:
            pool_q[item_id] += q
            pool_v[item_id] += q * cost

    out = {}
    for item_id, q in qty.items():
        if pool_q[item_id] > 0:
            avg = (pool_v[item_id] / pool_q[item_id]).quantize(Q4)
        else:
            avg = fallback.get(item_id)
        value = (max(q, ZERO) * avg).quantize(Q2) if avg is not None else Decimal("0.00")
        out[item_id] = {"qty": q, "avg_cost": avg, "value": value}
    return out


def unit_cost_of_line(taxable_value, qty) -> Decimal:
    """Cost per unit on a purchase line: value after discount, before GST."""
    return (Decimal(taxable_value) / Decimal(qty)).quantize(Q4) if qty else ZERO


def running_balance(movements):
    """movements: (date, qty) in order. Returns the running quantity after each."""
    bal, out = ZERO, []
    for _, q in movements:
        bal += q
        out.append(bal)
    return out
