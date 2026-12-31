from django import template

from ..helpers import drcr as _drcr
from ..helpers import inr as _inr

register = template.Library()


# which admin models belong to which site page (url name -> model names)
ADMIN_PAGES = {
    "ledger_list": ["account"], "ledger_statement": ["account"],
    "party_list": ["party"], "party_ledger": ["party"],
    "invoice_list": ["invoice"], "invoice_detail": ["invoice"], "payment_list": ["payment"],
    "voucher_list": ["voucher"], "expense_list": ["expense", "expensehead"], "item_list": ["item"],
    "item_variants": ["item"], "stock_list": ["item", "stockmovement"], "stock_item": ["item"],
    "stock_value": ["stockvalue"], "order_list": ["order"], "order_detail": ["order"],
    "banking_home": ["bankaccount"], "pdc_list": ["postdatedcheque"], "pdc_detail": ["postdatedcheque"],
    "cash_book": ["account"], "bank_book": ["bankaccount"], "daybook": ["voucher"],
    "document_list": ["attachment"], "division_list": ["division"], "report_division": ["division"],
    "audit_log": ["auditlog"], "pricelist_list": ["pricelist"], "pricelist_edit": ["pricelist"], "reminder_list": ["party"], "salesman_list": ["salesman"], "report_salesman": ["salesman"], "report_tb": ["account"], "report_bs": ["account"], "report_pl": ["account"], "reports_home": ["account"],
}


def _can(user, action, model):
    return bool(user and user.is_authenticated and user.is_staff and user.has_perm(f"billing.{action}_{model}"))


@register.simple_tag(takes_context=True)
def admin_links(context):
    """Add / manage buttons that open the matching admin-panel screens, for staff users."""
    from django.urls import NoReverseMatch, reverse
    from django.utils.html import format_html, format_html_join
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    models = ADMIN_PAGES.get(match.url_name if match else "", [])
    parts = []
    for m in models:
        try:
            label = m.replace("_", " ")
            if _can(request.user, "add", m):
                parts.append((reverse(f"admin:billing_{m}_add"), f"+ Add {label} in admin"))
            if _can(request.user, "view", m) or _can(request.user, "change", m):
                parts.append((reverse(f"admin:billing_{m}_changelist"), f"Edit {label}s in admin"))
        except NoReverseMatch:
            continue
    if not parts:
        return ""
    return format_html('<div class="actions no-print" data-grp="admin">{}</div>',
                       format_html_join("", '<a class="btn secondary" href="{}">{}</a>', parts))


@register.simple_tag(takes_context=True)
def admin_edit_url(context, obj):
    """URL of the admin edit page of this record (empty when the user may not use the admin)."""
    from django.urls import NoReverseMatch, reverse
    request = context.get("request")
    if obj is None or not getattr(obj, "pk", None) or not _can(request.user, "change", obj._meta.model_name):
        return ""
    try:
        return reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change", args=[obj.pk])
    except NoReverseMatch:
        return ""


@register.simple_tag
def party_kinds():
    """{party id: "C" (sundry creditor) or "D" (sundry debtor)} for the party-type picker, as a JSON script tag."""
    from django.utils.html import json_script
    from ..models import Party
    try:
        data = {str(pk): ("C" if kind == "SUPPLIER" else "D") for pk, kind in Party.objects.values_list("id", "kind")}
    except Exception:
        data = {}
    return json_script(data, "party-kinds")


@register.filter
def mul(value, arg):
    try:
        return int(value) * int(arg)
    except (TypeError, ValueError):
        return 0


@register.filter
def inr(value):
    return _inr(value)


@register.filter
def drcr(value):
    return _drcr(value)


@register.filter
def dictget(mapping, key):
    """{{ states|dictget:code }}"""
    try:
        return mapping.get(key, "")
    except AttributeError:
        return ""


@register.filter
def sub(value, arg):
    """value - arg (money columns)."""
    try:
        return value - arg
    except Exception:
        return value
