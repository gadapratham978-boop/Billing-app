"""GST rate for a bill line, using the company's price-slab rule."""
from . import gst_calc


def prefixes_of(company) -> list:
    return [p.strip() for p in (company.slab_hsn_prefixes or "").split(",") if p.strip()]


def slab_config(company) -> dict:
    """The rule as plain values for the bill screens' JavaScript."""
    return {"enabled": bool(company.slab_enabled), "limit": str(company.slab_limit),
            "low": str(company.slab_low_rate), "high": str(company.slab_high_rate),
            "prefixes": prefixes_of(company)}


def line_rate(item, price, company):
    """GST rate for one bill line: by price slab where the rule applies, else the item's own rate."""
    return gst_calc.slab_rate(item.hsn_code, item.unit, price, item.gst_rate, company.slab_enabled,
                              company.slab_limit, company.slab_low_rate, company.slab_high_rate, prefixes_of(company))
