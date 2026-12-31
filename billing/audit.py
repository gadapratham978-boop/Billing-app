"""Audit trail: every create / change / cancel / delete of the main records is written to AuditLog."""
import contextvars
from decimal import Decimal

from django.db.models.signals import post_save, pre_delete, pre_save

from . import tenancy

CURRENT_USER = contextvars.ContextVar("audit_user", default=None)
CURRENT_ROLE = contextvars.ContextVar("audit_role", default=None)
CURRENT_REASON = contextvars.ContextVar("audit_reason", default="")

TRACKED = ["Invoice", "Payment", "Expense", "Voucher", "Party", "Item", "Account", "BankAccount",
           "Division", "PartyAddress", "Salesman", "PriceList", "Order", "Company", "PostDatedCheque"]
SKIP_FIELDS = {"created_at", "updated_at", "company", "id"}
_old = {}


def _val(v):
    if isinstance(v, Decimal):
        return format(v.quantize(Decimal("0.01")), "f")
    return "" if v is None else str(v)


def _fields(obj):
    return {f.attname: _val(f.value_from_object(obj)) for f in obj._meta.concrete_fields
            if f.name not in SKIP_FIELDS}


def _user():
    u = CURRENT_USER.get()
    return u if (u is not None and getattr(u, "is_authenticated", False)) else None


def log(action, model_name, object_id="", object_repr="", detail="", reason=None, company_id=None):
    """Write one entry. Never lets a logging problem break the real work."""
    try:
        from .models import AuditLog
        u = _user()
        AuditLog.all_companies.create(
            company_id=company_id or tenancy.current_id(), user=u, username=(u.get_username() if u else "system"),
            action=action, model_name=model_name, object_id=str(object_id or ""),
            object_repr=str(object_repr)[:200], detail=detail[:4000],
            reason=(reason if reason is not None else CURRENT_REASON.get() or "")[:300])
    except Exception:
        pass


def event(model_name, obj, detail, action="UPDATE"):
    log(action, model_name, getattr(obj, "pk", ""), obj, detail, company_id=getattr(obj, "company_id", None))


def _tracked(sender):
    return sender.__name__ in TRACKED


def _before_save(sender, instance, **kw):
    if not _tracked(sender) or instance.pk is None:
        return
    try:
        row = sender._base_manager.filter(pk=instance.pk).first()
        _old[(sender, instance.pk)] = _fields(row) if row else None
    except Exception:
        _old[(sender, instance.pk)] = None


def _after_save(sender, instance, created, **kw):
    if not _tracked(sender):
        return
    name = sender.__name__
    cid = getattr(instance, "company_id", None)
    if created:
        if name == "Voucher":
            return                      # made automatically with every bill / payment
        log("CREATE", name, instance.pk, instance, "", company_id=cid)
        return
    old = _old.pop((sender, instance.pk), None)
    if old is None:
        return
    new = _fields(instance)
    changes = [f"{k}: {old[k] or '-'} -> {new[k] or '-'}" for k in new if k in old and old[k] != new[k]]
    if not changes:
        return
    cancelled = new.get("cancelled_at") and not old.get("cancelled_at") or \
        (new.get("status") == "CANCELLED" and old.get("status") != "CANCELLED")
    log("CANCEL" if cancelled else "UPDATE", name, instance.pk, instance, "\n".join(changes), company_id=cid)


def _before_delete(sender, instance, **kw):
    if not _tracked(sender):
        return
    detail = "; ".join(f"{k}={v}" for k, v in _fields(instance).items() if v)
    if sender.__name__ == "Voucher":
        try:
            lines = [f"{l.account.name} Dr {l.debit} Cr {l.credit}" for l in instance.lines.select_related("account")]
            detail += "\nLines: " + " | ".join(lines)
        except Exception:
            pass
    log("DELETE", sender.__name__, instance.pk, instance, detail, company_id=getattr(instance, "company_id", None))


def connect():
    from . import models
    for name in TRACKED:
        m = getattr(models, name, None)
        if m is None:
            continue
        pre_save.connect(_before_save, sender=m, dispatch_uid=f"audit_pre_{name}")
        post_save.connect(_after_save, sender=m, dispatch_uid=f"audit_post_{name}")
        pre_delete.connect(_before_delete, sender=m, dispatch_uid=f"audit_del_{name}")
