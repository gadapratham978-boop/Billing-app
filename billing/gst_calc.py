"""
Pure GST maths. No Django imports, so it is easy to unit test.

Rules used:
- Same state (company state == place of supply)  -> CGST + SGST (half each)
- Different state                                 -> IGST
- Every amount is rounded to 2 decimals, ROUND_HALF_UP
- Invoice total is rounded to the nearest rupee; the difference is "round off"
"""
from decimal import Decimal, ROUND_HALF_UP

TWO = Decimal("0.01")
ONE = Decimal("1")
ZERO = Decimal("0.00")


def q2(value) -> Decimal:
    return Decimal(value).quantize(TWO, rounding=ROUND_HALF_UP)


def is_intra_state(company_state_code: str, place_of_supply: str) -> bool:
    return str(company_state_code) == str(place_of_supply)


def calc_line(qty, rate, discount_pct, gst_rate, intra: bool, extra_discount=ZERO) -> dict:
    """extra_discount: this line's share of a whole-bill discount (taken off before GST is worked out)."""
    qty, rate = Decimal(qty), Decimal(rate)
    discount_pct, gst_rate = Decimal(discount_pct), Decimal(gst_rate)

    gross = q2(qty * rate)
    discount = q2(gross * discount_pct / 100)
    taxable = gross - discount - Decimal(extra_discount)

    if intra:
        half = q2(taxable * gst_rate / 200)
        cgst, sgst, igst = half, half, ZERO
    else:
        cgst, sgst, igst = ZERO, ZERO, q2(taxable * gst_rate / 100)

    return {
        "taxable": taxable,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "line_total": taxable + cgst + sgst + igst,
    }


def share_discount(nets: list, discount) -> list:
    """Spread a whole-bill discount over the lines in proportion to their value (the last line takes the rounding)."""
    discount, total = Decimal(discount), sum(nets, ZERO)
    if discount <= 0 or total <= 0:
        return [ZERO for _ in nets]
    out, used = [], ZERO
    for i, n in enumerate(nets):
        part = discount - used if i == len(nets) - 1 else q2(discount * n / total)
        out.append(part)
        used += part
    return out


def invoice_totals(line_results: list, adjustment=ZERO) -> dict:
    taxable = sum((r["taxable"] for r in line_results), ZERO)
    cgst = sum((r["cgst"] for r in line_results), ZERO)
    sgst = sum((r["sgst"] for r in line_results), ZERO)
    igst = sum((r["igst"] for r in line_results), ZERO)
    raw_total = taxable + cgst + sgst + igst + Decimal(adjustment)
    total = raw_total.quantize(ONE, rounding=ROUND_HALF_UP)
    return {
        "taxable": taxable,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "round_off": q2(total - raw_total),
        "total": q2(total),
    }


# ------------------------------------------------------------------ price-slab GST rate (garments)
PIECES_PER_UNIT = {"DZN": 12}


def slab_rate(hsn, unit, price, base_rate, enabled, limit, low, high, prefixes):
    """
    GST rate that depends on the price of one piece.
      price per piece up to and including `limit` -> `low`;  above it -> `high`.
    Only items whose HSN starts with one of `prefixes` are affected (empty list = every item);
    all others keep `base_rate` (the rate saved on the item). A dozen is priced per piece (price / 12).
    """
    base_rate = Decimal(base_rate)
    if not enabled:
        return base_rate
    if prefixes and not any(str(hsn).startswith(p) for p in prefixes):
        return base_rate
    per_piece = Decimal(price) / PIECES_PER_UNIT.get(unit, 1)
    return Decimal(low) if per_piece <= Decimal(limit) else Decimal(high)


def split_gst(gst_total, same_state: bool):
    """Split a GST amount into (igst, cgst, sgst): same state -> half CGST, half SGST; otherwise all IGST."""
    gst_total = q2(gst_total)
    if not same_state:
        return gst_total, ZERO, ZERO
    cgst = q2(gst_total / 2)
    return ZERO, cgst, gst_total - cgst
