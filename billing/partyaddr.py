"""Shipping addresses of a party (several per party; one default)."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import gstin as gstin_lib
from .models import Party, PartyAddress
from .views import STATES, _clean_gstin, _errs

FIELDS = ("label", "name", "gstin", "address_line", "city", "pincode", "state_code", "phone")


def _clean(post):
    f = {k: (post.get(k) or "").strip() for k in FIELDS}
    if not f["label"]:
        raise ValidationError("Give the address a short label, for example Warehouse.")
    if not f["address_line"]:
        raise ValidationError("Enter the address.")
    f["gstin"] = _clean_gstin(f["gstin"], "GSTIN", allow_urp=True)
    if f["pincode"] and not (f["pincode"].isdigit() and len(f["pincode"]) == 6):
        raise ValidationError("Pincode must be 6 digits.")
    if not f["state_code"] and f["gstin"] and f["gstin"] != "URP":
        f["state_code"] = gstin_lib.state_code(f["gstin"])
    return f


@login_required
def party_addresses(request, pk):
    party = get_object_or_404(Party, pk=pk)
    edit = None
    if request.GET.get("edit", "").isdigit():
        edit = PartyAddress.objects.filter(party=party, pk=request.GET["edit"]).first()
    if request.method == "POST":
        try:
            f = _clean(request.POST)
            row = PartyAddress.objects.filter(party=party, pk=request.POST.get("id") or 0).first() or PartyAddress(party=party)
            for k, v in f.items():
                setattr(row, k, v)
            row.is_default = bool(request.POST.get("is_default")) or not party.addresses.exclude(pk=row.pk).exists()
            row.save()
            messages.success(request, f"Saved address {row.label}.")
            return redirect("party_addresses", pk=party.pk)
        except ValidationError as e:
            messages.error(request, _errs(e))
            edit = None
    rows = party.addresses.all()
    return render(request, "billing/party_addresses.html", {
        "party": party, "rows": rows, "edit": edit, "states": STATES, "form": request.POST if request.method == "POST" else None})


@login_required
@require_POST
def party_address_action(request, pk, addr):
    row = get_object_or_404(PartyAddress, pk=addr, party_id=pk)
    if request.POST.get("action") == "default":
        row.is_default = True
        row.save()
        messages.success(request, f"{row.label} is now the default shipping address.")
    else:
        was_default = row.is_default
        row.delete()
        if was_default:
            nxt = PartyAddress.objects.filter(party_id=pk).first()
            if nxt:
                nxt.is_default = True
                nxt.save()
        messages.success(request, "Address deleted.")
    return redirect("party_addresses", pk=pk)


def ship_map(parties):
    """{party id: [address dicts]} for the bill form."""
    out = {}
    for a in PartyAddress.objects.filter(party__in=parties):
        out.setdefault(a.party_id, []).append({
            "id": a.id, "label": a.label, "name": a.name or a.party.name, "gstin": a.gstin, "address": a.address_line,
            "city": a.city, "pincode": a.pincode, "state": a.state_code, "default": a.is_default})
    return out
