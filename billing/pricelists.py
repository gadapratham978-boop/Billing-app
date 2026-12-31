"""Customer price lists: named sets of selling rates that fill in automatically on sale bills."""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .gst_calc import ZERO
from .models import Item, Party, PriceList, PriceListItem


@login_required
def pricelist_list(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()[:100]
        if not name:
            messages.error(request, "Type a name for the price list, for example Wholesale.")
        elif PriceList.objects.filter(name__iexact=name).exists():
            messages.error(request, f"'{name}' already exists.")
        else:
            pl = PriceList.objects.create(name=name)
            messages.success(request, f"Added {name}. Now fill in its rates.")
            return redirect("pricelist_edit", pk=pl.pk)
        return redirect("pricelist_list")
    rows = PriceList.objects.annotate(n_items=Count("entries", distinct=True), n_parties=Count("parties", distinct=True))
    return render(request, "billing/pricelist_list.html", {
        "rows": rows, "total_items": sum(r.n_items for r in rows), "total_parties": sum(r.n_parties for r in rows)})


@login_required
@require_POST
def pricelist_toggle(request, pk):
    pl = get_object_or_404(PriceList, pk=pk)
    pl.is_active = not pl.is_active
    pl.save(update_fields=["is_active"])
    return redirect("pricelist_list")


@login_required
def pricelist_edit(request, pk):
    pl = get_object_or_404(PriceList, pk=pk)
    items = list(Item.objects.filter(is_active=True).order_by("name"))
    if request.method == "POST":
        try:
            with transaction.atomic():
                if request.POST.get("apply_pct", "").strip():
                    pct = Decimal(request.POST["apply_pct"])
                    for it in items:
                        rate = (it.sale_price * (100 + pct) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
                        _set(pl, it, rate)
                    messages.success(request, f"Every rate set to the normal sale price {'+' if pct >= 0 else '-'} {abs(pct)}%.")
                else:
                    for it in items:
                        raw = request.POST.get(f"rate_{it.pk}", "").strip()
                        _set(pl, it, Decimal(raw) if raw else None)
                    pl.name = request.POST.get("name", pl.name).strip()[:100] or pl.name
                    pl.save(update_fields=["name"])
                    messages.success(request, f"Saved {pl.name}.")
            return redirect("pricelist_edit", pk=pl.pk)
        except (InvalidOperation, ValueError):
            messages.error(request, "Enter rates as plain numbers. Nothing was saved.")
    rates = {e.item_id: e.rate for e in pl.entries.all()}
    rows = [{"item": it, "rate": rates.get(it.pk), "pct": _pct(it.sale_price, rates.get(it.pk))} for it in items]
    return render(request, "billing/pricelist_edit.html", {
        "pl": pl, "rows": rows, "n_rates": len(rates), "parties": Party.objects.filter(price_list=pl)})


def _set(pl, item, rate):
    if rate is None:
        PriceListItem.objects.filter(price_list=pl, item=item).delete()
    elif rate < 0:
        raise ValueError("negative")
    else:
        PriceListItem.objects.update_or_create(price_list=pl, item=item, defaults={"rate": rate})


def _pct(normal, rate):
    if rate is None or not normal:
        return None
    return ((rate - normal) * 100 / normal).quantize(Decimal("0.1"))


def party_prices(parties):
    """{party_id: {item_id: rate}} for parties that have a price list, for the bill form."""
    ids = {p.price_list_id for p in parties if p.price_list_id}
    by_list = {}
    for e in PriceListItem.objects.filter(price_list_id__in=ids):
        by_list.setdefault(e.price_list_id, {})[e.item_id] = str(e.rate)
    return {p.id: by_list.get(p.price_list_id, {}) for p in parties if p.price_list_id and by_list.get(p.price_list_id)}
