"""Quotations, sales orders, delivery notes and purchase orders, and bills made from them."""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils.timezone import localdate

from . import order_calc as oc
from . import rates
from . import services, tenancy
from .gst_calc import calc_line, is_intra_state
from .models import Invoice, InvoiceLine, Order, OrderLine

ZERO = Decimal("0.00")
PREFIX = {"QUOTATION": "QT", "SALES_ORDER": "SO", "DELIVERY_NOTE": "DC", "PURCHASE_ORDER": "PO"}


def _price(order, company):
    """Work out tax and totals for display. (Rounding to whole rupees happens on the final bill.)"""
    supplier_state = order.party.state_code if order.doc_type == "PURCHASE_ORDER" else company.state_code
    intra = is_intra_state(supplier_state, order.place_of_supply)
    taxable = tax = ZERO
    for line in order.lines.all():
        r = calc_line(line.qty, line.rate, line.discount_pct, line.gst_rate, intra)
        line.taxable_value = r["taxable"]
        line.tax_amount = r["cgst"] + r["sgst"] + r["igst"]
        line.line_total = r["line_total"]
        line.save()
        taxable += line.taxable_value
        tax += line.tax_amount
    order.taxable_value, order.tax_total, order.total = taxable, tax, taxable + tax
    order.save(update_fields=["taxable_value", "tax_total", "total"])


@transaction.atomic
def create_order(doc_type, party, on_date, pos, rows, user=None, due_date=None,
                 reference="", remarks="", parent=None, vehicle_no="", transport="") -> Order:
    """rows: [(item, description, qty, rate, discount_pct)]"""
    company = tenancy.current_company()
    if company is None:
        raise ValidationError("No company is selected.")
    if doc_type not in PREFIX:
        raise ValidationError("Unknown document type.")
    if not rows:
        raise ValidationError("Add at least one item.")
    order = Order.objects.create(
        doc_type=doc_type, number=services.next_number("ORD_" + doc_type, on_date, PREFIX[doc_type]),
        date=on_date, party=party, place_of_supply=pos, due_date=due_date, reference=reference[:100],
        remarks=remarks[:300], parent=parent, created_by=user,
        vehicle_no=vehicle_no[:20].upper(), transport=transport[:100])
    for item, desc, qty, rate, disc in rows:
        OrderLine.objects.create(order=order, item=item, description=desc, hsn_code=item.hsn_code, unit=item.unit,
                                 qty=qty, rate=rate, discount_pct=disc, gst_rate=rates.line_rate(item, rate, company))
    _price(order, company)
    return order


# ------------------------------------------------------------------ progress
def billed_by_line(order_ids) -> dict:
    """{order_line_id: quantity already put on a bill}. Cancelled bills do not count; drafts do."""
    qs = (InvoiceLine.objects.filter(order_line__order_id__in=list(order_ids))
          .exclude(invoice__status="CANCELLED").values("order_line_id").annotate(q=Sum("qty")))
    return {r["order_line_id"]: r["q"] for r in qs}


def progress(order) -> list:
    lines = list(order.lines.select_related("item"))
    billed = billed_by_line([order.id])
    return [{"line": l, "billed": billed.get(l.id, ZERO), "remaining": oc.remaining(l.qty, billed.get(l.id, ZERO))}
            for l in lines]


def states_for(orders) -> dict:
    """{order_id: 'Open' | 'Partly billed' | 'Billed' | 'Closed' | 'Cancelled'} for a list page, in 2 queries."""
    ids = [o.id for o in orders]
    ordered = {r["order_id"]: r["q"] for r in
               OrderLine.objects.filter(order_id__in=ids).values("order_id").annotate(q=Sum("qty"))}
    billed = {r["order_line__order_id"]: r["q"] for r in
              InvoiceLine.objects.filter(order_line__order_id__in=ids).exclude(invoice__status="CANCELLED")
              .values("order_line__order_id").annotate(q=Sum("qty"))}
    return {o.id: oc.order_state(o.status, ordered.get(o.id, ZERO), billed.get(o.id, ZERO)) for o in orders}


def pending_lines(kind) -> list:
    """Lines of open orders that still have quantity to bill. kind: 'sales' or 'purchase'."""
    doc = "PURCHASE_ORDER" if kind == "purchase" else "SALES_ORDER"
    lines = list(OrderLine.objects.filter(order__doc_type=doc, order__status="OPEN")
                 .select_related("order__party", "item").order_by("order__due_date", "order__date", "id"))
    billed = billed_by_line({l.order_id for l in lines})
    rows = []
    for l in lines:
        done = billed.get(l.id, ZERO)
        left = oc.remaining(l.qty, done)
        if left > 0:
            rows.append({"line": l, "billed": done, "pending": left})
    return rows


# ------------------------------------------------------------------ conversions
@transaction.atomic
def create_bill_from_order(order, quantities, bill_date, bill_no="", user=None) -> Invoice:
    """
    Make a DRAFT bill from an order. quantities: {order_line_id: qty to bill now}.
    A sale bill for quotations, sales orders and delivery notes; a purchase bill for purchase orders.
    """
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.status != "OPEN":
        raise ValidationError("This document is not open, so it cannot be billed.")
    is_purchase = order.doc_type == "PURCHASE_ORDER"
    bill_no = (bill_no or "").strip()
    if is_purchase and not bill_no:
        raise ValidationError("Enter the supplier's bill number.")

    picked = []
    for p in progress(order):
        qty = Decimal(quantities.get(p["line"].id, 0) or 0)
        if qty < 0:
            raise ValidationError("Quantities cannot be negative.")
        if qty == 0:
            continue
        if qty > p["remaining"]:
            raise ValidationError(f"{p['line'].item.name}: only {p['remaining']:f} left to bill.")
        picked.append((p["line"], qty))
    if not picked:
        raise ValidationError("Enter a quantity for at least one item.")

    note = f"As per {order.get_doc_type_display().lower()} {order.number}"
    if order.reference:
        note += f" (ref {order.reference})"
    invoice = Invoice.objects.create(
        invoice_type="PURCHASE" if is_purchase else "SALE", date=bill_date, party=order.party,
        place_of_supply=order.place_of_supply, number=bill_no or None, source_order=order,
        notes=note[:300], created_by=user)
    for line, qty in picked:
        InvoiceLine.objects.create(
            invoice=invoice, item=line.item, description=line.description, hsn_code=line.hsn_code, unit=line.unit,
            qty=qty, rate=line.rate, discount_pct=line.discount_pct, gst_rate=line.gst_rate, order_line=line)
    services.recalculate_invoice(invoice)
    return invoice


@transaction.atomic
def quotation_to_sales_order(quotation, user=None) -> Order:
    quotation = Order.objects.select_for_update().get(pk=quotation.pk)
    if quotation.doc_type != "QUOTATION" or quotation.status != "OPEN":
        raise ValidationError("Only an open quotation can be turned into a sales order.")
    rows = [(l.item, l.description, l.qty, l.rate, l.discount_pct) for l in quotation.lines.select_related("item")]
    so = create_order("SALES_ORDER", quotation.party, localdate(), quotation.place_of_supply, rows, user,
                      reference=quotation.reference, remarks=quotation.remarks, parent=quotation)
    quotation.status = "CLOSED"
    quotation.save(update_fields=["status"])
    return so


@transaction.atomic
def to_delivery_note(order, user=None) -> Order:
    """Make a delivery note (challan) from an open quotation or sales order. The original stays open."""
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.doc_type not in ("QUOTATION", "SALES_ORDER") or order.status != "OPEN":
        raise ValidationError("A delivery note can be made from an open quotation or sales order.")
    rows = [(l.item, l.description, l.qty, l.rate, l.discount_pct) for l in order.lines.select_related("item")]
    return create_order("DELIVERY_NOTE", order.party, localdate(), order.place_of_supply, rows, user,
                        reference=order.reference, remarks=order.remarks, parent=order)


@transaction.atomic
def cancel_order(order) -> Order:
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.status != "OPEN":
        raise ValidationError("Only an open document can be cancelled.")
    if billed_by_line([order.id]):
        raise ValidationError("Bills have been made from this. Cancel or delete those bills first, or close it instead.")
    order.status = "CANCELLED"
    order.save(update_fields=["status"])
    return order


@transaction.atomic
def close_order(order) -> Order:
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.status != "OPEN":
        raise ValidationError("Only an open document can be closed.")
    order.status = "CLOSED"
    order.save(update_fields=["status"])
    return order
