from django.contrib import admin, messages
from django.core.exceptions import ValidationError

from . import gstin as gstin_check
from . import services
from .models import (Account, Attachment, AuditLog, PartyAddress, PriceList, Salesman, BankAccount, Company, ComplianceLog, Division, Expense, ExpenseHead, Order, PostDatedCheque, StockMovement, StockValue, Invoice, InvoiceLine, Item, ItemVariant,
                     Party, Payment, PaymentAllocation, Voucher, VoucherLine)

admin.site.site_header = "Billing & Ledger"


class GstinCheckMixin:
    """Admin forms refuse a wrong GSTIN (format, state and check character) and show a live message while typing."""
    change_form_template = "billing/admin_gstin_form.html"
    gstin_fields = ("gstin",)

    def get_form(self, request, obj=None, **kwargs):
        Form = super().get_form(request, obj, **kwargs)

        def make(name):
            def clean(form):
                v = (form.cleaned_data.get(name) or "").strip().upper()
                if v and not (name == "ship_to_gstin" and v == "URP"):
                    msg = gstin_check.error_for(v)
                    if msg:
                        raise ValidationError(msg)
                return v
            return clean

        for name in self.gstin_fields:
            if name in Form.base_fields:
                setattr(Form, f"clean_{name}", make(name))
        return Form


@admin.register(Company)
class CompanyAdmin(GstinCheckMixin, admin.ModelAdmin):
    list_display = ("name", "gstin", "state_code", "einvoice_enabled")
    filter_horizontal = ("users",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(users=request.user)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if not change and not request.user.is_superuser:
            form.instance.users.add(request.user)


@admin.register(Party)
class PartyAdmin(GstinCheckMixin, admin.ModelAdmin):
    list_display = ("name", "city", "kind", "gstin", "phone")
    list_filter = ("kind", "is_active")
    search_fields = ("name", "gstin", "phone", "city")


class VariantInline(admin.TabularInline):
    model = ItemVariant
    extra = 1


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    list_display = ("name", "design_no", "hsn_code", "gst_rate", "sale_price")
    search_fields = ("name", "design_no", "hsn_code")
    inlines = [VariantInline]


class InvoiceLineInline(admin.TabularInline):
    model = InvoiceLine
    extra = 1
    autocomplete_fields = ("item",)


@admin.register(Invoice)
class InvoiceAdmin(GstinCheckMixin, admin.ModelAdmin):
    gstin_fields = ("ship_to_gstin", "transporter_gstin")
    list_display = ("number", "invoice_type", "date", "party", "total", "status")
    list_filter = ("invoice_type", "status", "financial_year")
    search_fields = ("number", "party__name")
    autocomplete_fields = ("party",)
    inlines = [InvoiceLineInline]
    actions = ["post_selected", "cancel_selected"]

    def get_readonly_fields(self, request, obj=None):
        ro = ["taxable_value", "cgst", "sgst", "igst", "round_off", "total", "status"]
        # Sale/credit/debit numbers are auto-generated on posting; only purchase bills are typed in.
        if obj is None or obj.invoice_type != "PURCHASE":
            ro.append("number")
        return ro

    @admin.action(description="Post selected drafts (create ledger entries)")
    def post_selected(self, request, queryset):
        for inv in queryset:
            try:
                services.post_invoice(inv, request.user)
                self.message_user(request, f"Posted {inv.number}")
            except ValidationError as e:
                self.message_user(request, f"{inv}: {'; '.join(e.messages)}", messages.ERROR)

    @admin.action(description="Cancel selected posted invoices")
    def cancel_selected(self, request, queryset):
        for inv in queryset:
            try:
                services.cancel_invoice(inv, request.user)
                self.message_user(request, f"Cancelled {inv.number}")
            except ValidationError as e:
                self.message_user(request, f"{inv}: {'; '.join(e.messages)}", messages.ERROR)


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("name", "group", "is_system")
    list_filter = ("group",)
    search_fields = ("name",)


def bills_of_voucher(voucher):
    """Text: the bill(s) a voucher belongs to, or the bills a payment was set against."""
    parts = []
    try:
        inv = voucher.invoice
        parts.append(f"{inv.number or 'DRAFT'} ({inv.get_invoice_type_display()})")
    except Exception:
        pass
    try:
        pay = voucher.payment
        for a in pay.allocations.select_related("invoice"):
            parts.append(f"{a.invoice.number}: Rs {a.amount}")
        if not parts:
            parts.append("No bill chosen (advance / on account)")
    except Exception:
        pass
    return "; ".join(parts) or "-"


class VoucherLineInline(admin.TabularInline):
    """Accounting lines are shown for checking only. Editing them by hand breaks the books."""
    model = VoucherLine
    extra = 0
    can_delete = False
    readonly_fields = ("account", "debit", "credit", "memo", "cleared_on", "against_bills")

    @admin.display(description="Against bill(s)")
    def against_bills(self, obj):
        try:
            is_party = obj.account.party is not None
        except Exception:
            is_party = False
        return bills_of_voucher(obj.voucher) if is_party else ""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Voucher)
class VoucherAdmin(admin.ModelAdmin):
    list_display = ("number", "voucher_type", "date", "narration", "bills")
    list_filter = ("voucher_type",)
    inlines = [VoucherLineInline]
    readonly_fields = ("bills",)

    @admin.display(description="Bill(s)")
    def bills(self, obj):
        return bills_of_voucher(obj)


class PaymentAllocationInline(admin.TabularInline):
    """The bills this payment was set against (read only)."""
    model = PaymentAllocation
    extra = 0
    can_delete = False
    readonly_fields = ("invoice", "amount")

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    inlines = [PaymentAllocationInline]
    list_display = ("date", "direction", "party", "amount", "mode")
    list_filter = ("direction", "mode")
    autocomplete_fields = ("party",)

    def has_change_permission(self, request, obj=None):
        return obj is None  # payments are immutable once saved; reverse with a new entry

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # Go through the service so the double-entry voucher is created too.
        try:
            services.record_payment(
                party=obj.party, direction=obj.direction, amount=obj.amount,
                on_date=obj.date, mode=obj.mode, reference=obj.reference,
                narration=obj.narration, user=request.user)
        except ValidationError as e:
            self.message_user(request, "; ".join(e.messages), messages.ERROR)


@admin.register(Attachment)
class AttachmentAdmin(admin.ModelAdmin):
    list_display = ("original_name", "kind", "doc_date", "party", "invoice", "uploaded_at")
    list_filter = ("kind",)
    search_fields = ("original_name", "title", "party__name")
    autocomplete_fields = ("party",)
    readonly_fields = ("original_name", "size_bytes")


@admin.register(ExpenseHead)
class ExpenseHeadAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active")
    search_fields = ("name",)


@admin.register(Expense)
class ExpenseAdmin(admin.ModelAdmin):
    """View only. Add expenses from the main app so the ledger entry is created."""
    list_display = ("date", "head", "amount", "mode", "payee", "cancelled_at")
    list_filter = ("head", "mode")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ComplianceLog)
class ComplianceLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "invoice", "action", "success", "provider")
    list_filter = ("action", "success", "provider")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StockValue)
class StockValueAdmin(admin.ModelAdmin):
    list_display = ("date", "amount", "note")


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    """View only: stock moves when bills are posted, or through the Stock screens."""
    list_display = ("date", "item", "kind", "qty", "unit_cost", "invoice")
    list_filter = ("kind",)
    search_fields = ("item__name",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    list_display = ("name", "bank_name", "account_no", "is_default", "is_active")


@admin.register(PostDatedCheque)
class PostDatedChequeAdmin(admin.ModelAdmin):
    """View only: use the Banking > Cheques screens so the ledger entry is made correctly."""
    list_display = ("cheque_no", "direction", "party", "cheque_date", "amount", "status")
    list_filter = ("direction", "status")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    """View only: create orders from the Orders screens so numbering and tax are correct."""
    list_display = ("number", "doc_type", "date", "party", "total", "status")
    list_filter = ("doc_type", "status")
    search_fields = ("number", "party__name")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("when", "username", "action", "model_name", "object_repr", "reason")
    list_filter = ("action", "model_name")
    search_fields = ("object_repr", "detail", "reason", "username")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PartyAddress)
class PartyAddressAdmin(admin.ModelAdmin):
    list_display = ("party", "label", "city", "is_default")


@admin.register(PriceList)
class PriceListAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active")


@admin.register(Salesman)
class SalesmanAdmin(admin.ModelAdmin):
    list_display = ("name", "phone", "commission_pct", "is_active")


@admin.register(Division)
class DivisionAdmin(admin.ModelAdmin):
    list_display = ("name", "note", "is_active")
