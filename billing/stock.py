"""Database side of stock tracking. The maths lives in stock_calc."""
from decimal import Decimal

from . import stock_calc as sc
from . import tenancy
from .models import Invoice, Item, StockMovement

ZERO = Decimal("0.00")


def enabled() -> bool:
    """Quantities are always tracked (for reference and the negative-stock check); amounts never come from them."""
    c = tenancy.current_company()
    if c is None:
        return False
    if not c.track_stock:           # first time: switch on and build the stock book from the posted bills
        c.track_stock = True
        c.save(update_fields=["track_stock"])
        rebuild()
    return True


def _rows(as_on=None):
    qs = StockMovement.objects.all()
    if as_on:
        qs = qs.filter(date__lte=as_on)
    return list(qs.values_list("item_id", "date", "qty", "kind", "unit_cost"))


def _fallback():
    return dict(Item.objects.values_list("id", "purchase_price"))


def summary(as_on=None) -> dict:
    """{item_id: {qty, avg_cost, value}} as on the date (or now)."""
    return sc.summarize(_rows(as_on), None, _fallback())


def valuation(as_on) -> Decimal:
    return sum((v["value"] for v in summary(as_on).values()), ZERO)


def avg_costs(as_on=None) -> dict:
    """{item_id: average cost}, falling back to the item's purchase price."""
    fb = _fallback()
    out = dict(fb)
    for item_id, v in summary(as_on).items():
        if v["avg_cost"] is not None:
            out[item_id] = v["avg_cost"]
    return out


def negative_items(item_ids=None) -> list:
    """[(item, qty)] for items whose stock has gone below zero."""
    bad = [(i, v["qty"]) for i, v in summary().items() if v["qty"] < 0 and (item_ids is None or i in item_ids)]
    names = {it.id: it for it in Item.objects.filter(id__in=[i for i, _ in bad])}
    return [(names[i], q) for i, q in bad if i in names]


def check_no_negative(item_ids) -> None:
    """Raise ValidationError if stock of any of these items is below zero on any date (in date order,
    purchases before sales on the same day)."""
    from django.core.exceptions import ValidationError
    ids = {i for i in item_ids if i}
    if not ids:
        return
    moves = {}
    for item_id, d, q in StockMovement.objects.filter(item_id__in=ids).values_list("item_id", "date", "qty"):
        moves.setdefault(item_id, []).append((d, q))
    names = dict(Item.objects.filter(id__in=ids).values_list("id", "name"))
    for item_id, rows in moves.items():
        bal = ZERO
        for d, q in sorted(rows, key=lambda r: (r[0], -r[1])):
            bal += q
            if bal < 0:
                raise ValidationError(
                    f"Stock of {names.get(item_id, 'an item')} would go below zero ({bal:f} on {d:%d-%m-%Y}). "
                    f"Record the purchase or opening stock first, or reduce the quantity.")


def item_ids_of(invoice) -> set:
    return set(invoice.lines.values_list("item_id", flat=True))


def remove_invoice(invoice) -> None:
    StockMovement.objects.filter(invoice=invoice).delete()


def apply_invoice(invoice) -> None:
    """Turn a posted bill into stock movements (replaces any earlier ones for the same bill)."""
    remove_invoice(invoice)
    sign = sc.INVOICE_SIGN[invoice.invoice_type]
    kind = invoice.invoice_type
    rows = []
    for line in invoice.lines.select_related("item", "variant"):
        if not line.qty:
            continue
        cost = sc.unit_cost_of_line(line.taxable_value, line.qty) if kind in sc.COST_KINDS else ZERO
        rows.append(StockMovement(
            company_id=invoice.company_id or tenancy.current_id(), item=line.item, variant=line.variant, date=invoice.date, qty=sign * line.qty,
            kind=kind, unit_cost=cost, invoice=invoice,
            note=f"{invoice.get_invoice_type_display()} {invoice.number or ''}".strip()))
    StockMovement.objects.bulk_create(rows)


def rebuild() -> int:
    """Recreate every bill-driven movement from the posted bills. Manual rows are left alone."""
    StockMovement.objects.filter(invoice__isnull=False).delete()
    count = 0
    for inv in Invoice.objects.filter(status="POSTED").order_by("date", "id"):
        apply_invoice(inv)
        count += 1
    return count
