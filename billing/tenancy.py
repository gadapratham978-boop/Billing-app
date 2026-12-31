"""
Multi-company support.

The company a user is working in is remembered for the duration of each request.
Models that belong to a company (CompanyOwned) are then filtered to it automatically
and stamped with it when saved, so one company can never see or touch another's data.
"""
from contextlib import contextmanager
from contextvars import ContextVar

_current = ContextVar("current_company", default=None)


def current_company():
    return _current.get()


def current_id():
    c = _current.get()
    return c.pk if c is not None else None


def set_current(company):
    return _current.set(company)


def reset_current(token):
    _current.reset(token)


@contextmanager
def use_company(company):
    """For scripts and the Django shell:  with use_company(c): ..."""
    token = _current.set(company)
    try:
        yield company
    finally:
        _current.reset(token)


def companies_for(user):
    """Companies this user may work in. Superusers see all of them."""
    from .models import Company
    if not user.is_authenticated:
        return Company.objects.none()
    if user.is_superuser:
        return Company.objects.order_by("name")
    return user.companies.order_by("name")


def adopt_orphans(company):
    """
    Data created before multi-company support has no owner. When there is exactly one
    company, hand all such rows to it. Runs once per server start (see middleware).
    """
    from . import models as m
    owned = (m.Account, m.Party, m.Item, m.DocumentSeries, m.Voucher, m.Invoice,
             m.Payment, m.Attachment, m.ExpenseHead, m.Expense, m.StockValue, m.StockMovement, m.BankAccount, m.PostDatedCheque, m.Order, m.Gstr2bUpload, m.GstSettlement)
    for model in owned:
        model.all_companies.filter(company__isnull=True).update(company=company)
