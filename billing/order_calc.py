"""Order progress helpers. Pure Python (no Django)."""
from decimal import Decimal

ZERO = Decimal("0")


def remaining(ordered: Decimal, billed: Decimal) -> Decimal:
    """Quantity still to bill (never below zero)."""
    return max(Decimal(ordered) - Decimal(billed), ZERO)


def order_state(status: str, ordered_total: Decimal, billed_total: Decimal) -> str:
    """What to show for an order: Cancelled, Closed, Billed, Partly billed or Open."""
    if status == "CANCELLED":
        return "Cancelled"
    if status == "CLOSED":
        return "Closed"
    if ordered_total > 0 and billed_total >= ordered_total:
        return "Billed"
    return "Partly billed" if billed_total > 0 else "Open"
