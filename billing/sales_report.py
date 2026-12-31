"""Sales report: quantity, taxable value, GST and invoice value, net of returns."""
from collections import OrderedDict
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render
from django.utils.timezone import localdate
import csv

from . import reports
from .gst_calc import q2
from .helpers import STATES
from .gst_calc import ZERO
from .views import _parse_date, _period_links, fy_start

def _types(doc):
    return ("SALE_RETURN",) if doc == "return" else ("SALE",)


BY = {"item": "Item", "customer": "Customer", "month": "Month", "bill": "Bill"}


def build(start, end, by, doc="sale"):
    groups = OrderedDict()
    tot = {"qty": ZERO, "taxable": ZERO, "gst": ZERO, "total": ZERO}
    qs = reports._line_qs(_types(doc)).filter(invoice__date__range=(start, end), invoice__is_proforma=False) \
        .select_related("invoice", "invoice__party", "item").order_by("invoice__date", "invoice__id")
    for l in qs:
        inv = l.invoice
        sign = 1                      # sales and sales returns are reported separately, each as positive figures
        if by == "item":
            key = name = l.item.name
        elif by == "customer":
            key = name = inv.party.name
        elif by == "month":
            key = (inv.date.year, inv.date.month)
            name = inv.date.strftime("%b %Y")
        else:
            key = inv.pk
            name = f"{inv.number} ({inv.date:%d-%m-%Y}) - {inv.party.name}" + (" [return]" if inv.invoice_type == "SALE_RETURN" else "")
        g = groups.setdefault(key, {"name": name, "qty": ZERO, "taxable": ZERO, "gst": ZERO, "total": ZERO})
        gst = l.cgst_amount + l.sgst_amount + l.igst_amount
        for k, v in (("qty", l.qty), ("taxable", l.taxable_value), ("gst", gst), ("total", l.line_total)):
            g[k] += sign * v
            tot[k] += sign * v
    rows = list(groups.values())
    if by in ("item", "customer"):
        rows.sort(key=lambda r: -r["taxable"])
    return rows, tot


def detailed(start, end, per_bill=False, doc="sale"):
    """Every sale line, one by one (returns are negative)."""
    rows, merged = [], {}
    tot = {"qty": ZERO, "taxable": ZERO, "gst": ZERO, "total": ZERO}
    qs = reports._line_qs(_types(doc)).filter(invoice__date__range=(start, end), invoice__is_proforma=False) \
        .select_related("invoice", "invoice__party", "item", "variant").order_by("invoice__date", "invoice__id", "id")
    for l in qs:
        inv = l.invoice
        sign = 1                      # sales and sales returns are reported separately, each as positive figures
        gst = l.cgst_amount + l.sgst_amount + l.igst_amount
        item = l.item.name + (f" ({l.variant.label})" if l.variant_id else "")
        r = {"date": inv.date, "number": inv.number, "kind": "Return" if inv.invoice_type == "SALE_RETURN" else "Sale", "party": inv.party.name,
             "item": item, "qty": sign * l.qty, "rate": l.rate, "taxable": sign * l.taxable_value,
             "gst": sign * gst, "total": sign * l.line_total, "pk": inv.pk}
        for k in tot:
            tot[k] += r[k]
        if per_bill:                      # all lines of one bill folded into a single row
            g = merged.get(inv.pk)
            if g is None:
                g = merged[inv.pk] = dict(r, items=[], rates=set())
                rows.append(g)
            else:
                for k in ("qty", "taxable", "gst", "total"):
                    g[k] += r[k]
            if l.item.name not in g["items"]:
                g["items"].append(l.item.name)
            g["rates"].add(l.rate)
        else:
            rows.append(r)
    if per_bill:
        for g in rows:
            g["item"] = ", ".join(g["items"])
            g["rate"] = next(iter(g["rates"])) if len(g["rates"]) == 1 else None
    return rows, tot


def _sale_lines(start, end, doc="sale"):
    return reports._line_qs(_types(doc)).filter(invoice__date__range=(start, end), invoice__is_proforma=False) \
        .select_related("invoice", "invoice__party", "item", "variant").order_by("invoice__date", "invoice__id", "id")


def _pct(v):
    return f"{v.normalize():f}".rstrip("0").rstrip(".") if v else "0"


def gst_split(start, end, per_bill=True, doc="sale"):
    """Every sale with its GST split into CGST, SGST and IGST (one row per bill, or per item line). Returns are negative."""
    rows, merged = [], {}
    keys = ("qty", "taxable", "cgst", "sgst", "igst", "gst", "total")
    tot = {k: ZERO for k in keys}
    for l in _sale_lines(start, end, doc):
        inv = l.invoice
        sign = 1                      # sales and sales returns are reported separately, each as positive figures
        r = {"date": inv.date, "number": inv.number, "kind": "Return" if inv.invoice_type == "SALE_RETURN" else "Sale", "party": inv.party.name,
             "gstin": inv.party.gstin or "", "pk": inv.pk,
             "item": l.item.name + (f" ({l.variant.label})" if l.variant_id else ""), "rate": l.gst_rate,
             "qty": sign * l.qty, "taxable": sign * l.taxable_value, "cgst": sign * l.cgst_amount + ZERO,
             "sgst": sign * l.sgst_amount + ZERO, "igst": sign * l.igst_amount + ZERO}
        r["gst"] = r["cgst"] + r["sgst"] + r["igst"]
        r["total"] = sign * l.line_total
        for k in keys:
            tot[k] += r[k]
        if per_bill:
            g = merged.get(inv.pk)
            if g is None:
                g = merged[inv.pk] = dict(r, rates=[l.gst_rate])
                rows.append(g)
            else:
                for k in keys:
                    g[k] += r[k]
                if l.gst_rate not in g["rates"]:
                    g["rates"].append(l.gst_rate)
        else:
            rows.append(r)
    if per_bill:
        for g in rows:
            g["rate_text"] = ", ".join(_pct(x) + "%" for x in sorted(g["rates"]))
    else:
        for g in rows:
            g["rate_text"] = _pct(g["rate"]) + "%"
    return rows, tot


REG_KEYS = ("gross", "discount", "taxable", "tax", "cgst", "sgst", "igst", "adjustment", "round_off", "total")


def register(start, end, company, doc="sale"):
    """Full sales register: one row per bill with every figure (sales returns are negative)."""
    from .models import Invoice
    states = dict(STATES)
    source = states.get(company.state_code, company.state_code)
    rows, tot = [], {k: ZERO for k in REG_KEYS}
    qs = Invoice.objects.filter(status="POSTED", is_proforma=False, invoice_type__in=_types(doc),
                                date__range=(start, end)).select_related("party", "division").prefetch_related("lines") \
        .order_by("date", "id")
    for inv in qs:
        sign = 1                      # sales and sales returns are reported separately, each as positive figures
        gross = sum((q2(l.qty * l.rate) for l in inv.lines.all()), ZERO)
        r = {"pk": inv.pk, "kind": "Return" if inv.invoice_type == "SALE_RETURN" else "Sale",
             "itype": "Inter state" if inv.is_igst else "Within state", "source": source,
             "place": states.get(inv.place_of_supply, inv.place_of_supply), "date": inv.date, "number": inv.number or "",
             "party": inv.party.name, "gstin": inv.party.gstin or "",
             "gross": sign * gross, "discount": sign * (gross - inv.taxable_value), "taxable": sign * inv.taxable_value,
             "cgst": sign * inv.cgst, "sgst": sign * inv.sgst, "igst": sign * inv.igst,
             "adjustment": sign * inv.adjustment, "round_off": sign * inv.round_off, "total": sign * inv.total,
             "remarks": inv.notes, "division": inv.division.name if inv.division_id else "", "narration": inv.narration}
        r["tax"] = r["cgst"] + r["sgst"] + r["igst"]
        for k in REG_KEYS:
            r[k] += ZERO
            tot[k] += r[k]
        rows.append(r)
    return rows, tot


RBY = {"none": "Rate only", "month": "Month", "customer": "Customer", "item": "Item"}


def rate_wise(start, end, by="none", doc="sale"):
    """For each GST rate: the taxable value, then CGST rate + amount, SGST rate + amount, IGST rate + amount.
    Sales on which CGST/SGST was charged (same state) and sales on which IGST was charged are kept apart."""
    groups = OrderedDict()
    keys = ("intra", "cgst", "sgst", "inter", "igst", "gst", "total")
    tot = {k: ZERO for k in keys}
    for l in _sale_lines(start, end, doc):
        inv = l.invoice
        sign = 1                      # sales and sales returns are reported separately, each as positive figures
        if by == "month":
            gk, gname = (inv.date.year, inv.date.month), inv.date.strftime("%b %Y")
        elif by == "customer":
            gk = gname = inv.party.name
        elif by == "item":
            gk = gname = l.item.name
        else:
            gk, gname = "", ""
        g = groups.setdefault((gk, l.gst_rate), {"group": gname, "rate": l.gst_rate, **{k: ZERO for k in keys}})
        taxable = sign * l.taxable_value
        tax = {"cgst": sign * l.cgst_amount, "sgst": sign * l.sgst_amount, "igst": sign * l.igst_amount}
        g["inter" if inv.is_igst else "intra"] += taxable
        for k, v in tax.items():
            g[k] += v
        g["gst"] += tax["cgst"] + tax["sgst"] + tax["igst"]
        g["total"] += sign * l.line_total
    if by == "month":                         # oldest month first, then by rate
        rows = [g for _, g in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1]))]
    else:
        rows = sorted(groups.values(), key=lambda r: (r["group"].lower(), r["rate"]))
    for r in rows:
        half = r["rate"] / 2
        r["cgst_rate"] = r["sgst_rate"] = _pct(half) + "%" if r["intra"] else ""
        r["igst_rate"] = _pct(r["rate"]) + "%" if r["inter"] else ""
        r["rate_text"] = _pct(r["rate"]) + "%"
        for k in keys:
            tot[k] += r[k]
    return rows, tot


def _csv(name, header, body, total):
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{name}.csv"'
    resp.write("\ufeff")
    w = csv.writer(resp)
    w.writerow(header)
    for r in body:
        w.writerow(r)
    w.writerow(total)
    return resp


@login_required
def report_sales(request):
    today = localdate()
    start = _parse_date(request.GET.get("from"), fy_start(today))
    end = _parse_date(request.GET.get("to"), today)
    if start > end:
        start, end = end, start
    doc = "return" if request.GET.get("doc") == "return" else "sale"
    view = request.GET.get("view")
    view = view if view in ("detailed", "gst", "rates", "register") else "summary"
    by = request.GET.get("by", "item")
    if by not in BY:
        by = "item"
    rby = request.GET.get("rby", "none")
    if rby not in RBY:
        rby = "none"
    per_bill = request.GET.get("rows") == "bill" if view == "detailed" else request.GET.get("rows") != "line"
    csv_out = request.GET.get("format") == "csv"
    ctx = {"view": view, "per_bill": per_bill, "by": by, "by_label": BY[by], "bys": BY.items(), "rby": rby,
           "rby_label": RBY[rby], "rbys": RBY.items(), "start": start, "end": end, "periods": _period_links(today),
           "company": request.company,
           "doc": doc, "doc_label": "Sales returns" if doc == "return" else "Sales",
           "keep": urlencode({"doc": doc, "view": view, "rows": "bill" if per_bill else "line", "by": by, "rby": rby})}
    if view == "detailed":
        rows, tot = detailed(start, end, per_bill, doc)
        if csv_out:
            return _csv(f"{doc}_detailed_{start}_{end}",
                        ["Date", "Bill no.", "Type", "Customer", "Item", "Quantity", "Rate", "Taxable value", "GST", "Invoice value"],
                        [[r["date"].strftime("%d-%m-%Y"), r["number"], r["kind"], r["party"], r["item"], r["qty"], r["rate"],
                          r["taxable"], r["gst"], r["total"]] for r in rows],
                        ["Total", "", "", "", "", tot["qty"], "", tot["taxable"], tot["gst"], tot["total"]])
    elif view == "gst":
        rows, tot = gst_split(start, end, per_bill, doc)
        if csv_out:
            return _csv(f"{doc}_gst_split_{start}_{end}",
                        ["Date", "Bill no.", "Type", "Customer", "GSTIN", "Item", "GST rate", "Quantity", "Taxable value", "CGST", "SGST", "IGST",
                         "Total GST", "Invoice value"],
                        [[r["date"].strftime("%d-%m-%Y"), r["number"], r["kind"], r["party"], r["gstin"], "" if per_bill else r["item"],
                          r["rate_text"], r["qty"], r["taxable"], r["cgst"], r["sgst"], r["igst"], r["gst"], r["total"]] for r in rows],
                        ["Total", "", "", "", "", "", "", tot["qty"], tot["taxable"], tot["cgst"], tot["sgst"], tot["igst"], tot["gst"], tot["total"]])
    elif view == "register":
        rows, tot = register(start, end, request.company, doc)
        if csv_out:
            return _csv(f"{doc}_register_{start}_{end}",
                        ["Invoice type", "Source of supply", "Place of supply", "Date", "Voucher no.", "Voucher type", "Party name", "GSTIN",
                         "Gross amount", "Discount to party", "Taxable amount", "Tax amount", "CGST", "SGST", "IGST", "Adjustment",
                         "Round off", "Invoice total", "Remarks", "Division", "Narration"],
                        [[r["itype"], r["source"], r["place"], r["date"].strftime("%d-%m-%Y"), r["number"], r["kind"], r["party"], r["gstin"],
                          r["gross"], r["discount"], r["taxable"], r["tax"], r["cgst"], r["sgst"], r["igst"], r["adjustment"],
                          r["round_off"], r["total"], r["remarks"], r["division"], r["narration"]] for r in rows],
                        ["Total", "", "", "", "", "", "", "", tot["gross"], tot["discount"], tot["taxable"], tot["tax"], tot["cgst"],
                         tot["sgst"], tot["igst"], tot["adjustment"], tot["round_off"], tot["total"], "", "", ""])
    elif view == "rates":
        rows, tot = rate_wise(start, end, rby, doc)
        if csv_out:
            return _csv(f"{doc}_rate_wise_{start}_{end}",
                        [RBY[rby] if rby != "none" else "", "GST rate", "Taxable value (CGST/SGST sales)", "CGST rate", "CGST amount", "SGST rate",
                         "SGST amount", "Taxable value (IGST sales)", "IGST rate", "IGST amount", "Total GST", "Invoice value"],
                        [[r["group"], r["rate_text"], r["intra"], r["cgst_rate"], r["cgst"], r["sgst_rate"], r["sgst"], r["inter"],
                          r["igst_rate"], r["igst"], r["gst"], r["total"]] for r in rows],
                        ["Total", "", tot["intra"], "", tot["cgst"], "", tot["sgst"], tot["inter"], "", tot["igst"], tot["gst"], tot["total"]])
    else:
        rows, tot = build(start, end, by, doc)
        if csv_out:
            return _csv(f"{doc}_by_{by}_{start}_{end}", [BY[by], "Quantity", "Taxable value", "GST", "Invoice value"],
                        [[r["name"], r["qty"], r["taxable"], r["gst"], r["total"]] for r in rows],
                        ["Total", tot["qty"], tot["taxable"], tot["gst"], tot["total"]])
    ctx.update({"rows": rows, "tot": tot})
    return render(request, "billing/report_sales.html", ctx)
