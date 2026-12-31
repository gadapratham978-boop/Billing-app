from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import Resolver404, resolve

from . import audit, autobackup, excel_export, permissions, tenancy

_adopted = False
_OPEN_PREFIXES = ("/admin/", "/login/", "/logout/", "/company/")


def _adopt_once():
    """Give pre-multi-company data to the one existing company (see tenancy.adopt_orphans)."""
    global _adopted
    if _adopted:
        return
    _adopted = True
    try:
        from .models import Company
        companies = list(Company.objects.all()[:2])
        if len(companies) == 1:
            tenancy.adopt_orphans(companies[0])
    except Exception:  # database not ready yet; try again next start
        _adopted = False


class CompanyMiddleware:
    """Works out which company this request is for, and scopes all data to it."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        _adopt_once()
        request.company = None
        request.companies = []
        if request.user.is_authenticated:
            companies = list(tenancy.companies_for(request.user))
            chosen = request.session.get("company_id")
            company = next((c for c in companies if c.pk == chosen), None) or (companies[0] if companies else None)
            if company and chosen != company.pk:
                request.session["company_id"] = company.pk
            request.company, request.companies = company, companies

            if company is None and not request.path.startswith(_OPEN_PREFIXES):
                if request.user.is_superuser:
                    return redirect("company_new")
                return HttpResponse(
                    "<h3>No company assigned</h3><p>Ask an administrator to give your user access to a company, "
                    "then reload this page.</p>", status=403)

        request.role = permissions.OWNER
        request.perms = permissions.sections_for(permissions.OWNER)
        if request.company is not None and request.user.is_authenticated and not request.user.is_superuser:
            from .models import CompanyRole
            row = CompanyRole.objects.filter(company=request.company, user=request.user).first()
            request.role = row.role if row else permissions.OWNER
            request.perms = permissions.sections_for(request.role)
        audit.CURRENT_ROLE.set(request.role)
        if request.company is not None and request.user.is_authenticated and not request.path.startswith(_OPEN_PREFIXES[:3]):
            try:
                name = resolve(request.path_info).url_name
            except Resolver404:
                name = None
            if name and not permissions.allowed(request.role, name, request.method):
                messages.error(request, "Your role does not allow that.", fail_silently=True)
                return redirect("dashboard")

        url_name = None
        try:
            url_name = resolve(request.path_info).url_name
        except Resolver404:
            pass
        request.excel_ok = bool(request.method == "GET" and url_name in excel_export.EXPORTABLE)
        wants_excel = request.excel_ok and request.GET.get("format") == "xlsx"
        if request.excel_ok:
            q = request.GET.copy()
            q["format"] = "xlsx"
            request.excel_query = q.urlencode()

        if request.user.is_authenticated:
            autobackup.maybe_run()
        token = tenancy.set_current(request.company)
        flag = excel_export.EXPORTING.set(wants_excel)
        utok = audit.CURRENT_USER.set(request.user if request.user.is_authenticated else None)
        rtok = audit.CURRENT_REASON.set((request.POST.get("reason", "") if request.method == "POST" else "").strip()[:300])
        try:
            response = self.get_response(request)
            if (wants_excel and response.status_code == 200
                    and "text/html" in response.get("Content-Type", "")):
                return excel_export.to_response(request, response, url_name)
            return response
        finally:
            audit.CURRENT_USER.reset(utok)
            audit.CURRENT_REASON.reset(rtok)
            excel_export.EXPORTING.reset(flag)
            tenancy.reset_current(token)
