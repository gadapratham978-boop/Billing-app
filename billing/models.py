import os
import re
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from . import tenancy

MONEY = {"max_digits": 14, "decimal_places": 2, "default": Decimal("0.00")}
STATE_HELP = "2-digit GST state code, e.g. 27 = Maharashtra, 24 = Gujarat, 07 = Delhi"


# ---------------------------------------------------------------- company
class Company(models.Model):
    """Exactly one row: the company this software is built for."""
    name = models.CharField(max_length=200)
    gstin = models.CharField(max_length=15)
    state_code = models.CharField(max_length=2, help_text=STATE_HELP)
    address_line = models.CharField(max_length=300)
    city = models.CharField(max_length=100)
    pincode = models.CharField(max_length=6)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    einvoice_enabled = models.BooleanField(
        "E-invoicing applies", default=False,
        help_text="Tick if the company's turnover is above the e-invoice limit, or if it wants e-invoices anyway.")
    ewb_threshold = models.DecimalField(
        "E-way bill value limit", max_digits=12, decimal_places=2, default=Decimal("50000.00"),
        help_text="Bills above this value normally need an e-way bill. Some states differ for local movement.")
    books_locked_till = models.DateField(
        "Books locked up to", null=True, blank=True,
        help_text="No bill, payment, expense or voucher dated on or before this day can be added, changed or deleted.")
    credit_limit_block = models.BooleanField(
        "Block bills above a customer's credit limit", default=False,
        help_text="When on, only the Owner role can post a sale bill that takes a customer above their credit limit. Others get an error.")
    track_stock = models.BooleanField(
        "Track stock quantities", default=False,
        help_text="When on, posting bills moves stock automatically and the reports use the computed stock value.")
    slab_enabled = models.BooleanField(
        "Set GST by price per piece", default=True,
        help_text="When on, the GST rate of apparel lines is chosen automatically from the rate entered.")
    slab_limit = models.DecimalField(
        "Price limit per piece", max_digits=10, decimal_places=2, default=Decimal("2499.99"),
        help_text="A rate up to and including this gets the lower GST rate; a higher rate gets the higher one.")
    slab_low_rate = models.DecimalField("GST % up to the limit", max_digits=5, decimal_places=2, default=Decimal("5.00"))
    slab_high_rate = models.DecimalField("GST % above the limit", max_digits=5, decimal_places=2, default=Decimal("12.00"),
                                         help_text="Confirm the correct rate with your CA. Change it here if it changes.")
    slab_hsn_prefixes = models.CharField(
        "Apply to HSN starting with", max_length=60, default="61,62", blank=True,
        help_text="Comma separated, e.g. 61,62 for garments. Leave empty to apply to every item.")
    hsn_min_digits = models.PositiveSmallIntegerField(
        "HSN digits required in GSTR-1", default=4,
        help_text="4 if last year's turnover was up to 5 crore, 6 if above.")

    users = models.ManyToManyField(
        settings.AUTH_USER_MODEL, blank=True, related_name="companies",
        help_text="Users who may work in this company. Superusers can open every company.")

    class Meta:
        verbose_name_plural = "companies"
        ordering = ["name"]

    def clean(self):
        from . import gstin as gstin_check
        self.gstin = (self.gstin or "").strip().upper()
        msg = gstin_check.error_for(self.gstin)
        if msg:
            raise ValidationError({"gstin": msg})
        if self.state_code and self.state_code != gstin_check.state_code(self.gstin):
            raise ValidationError({"state_code": f"The state code must be {gstin_check.state_code(self.gstin)} to match the GSTIN."})

    def __str__(self):
        return self.name


class CompanyRole(models.Model):
    """What a user may do in one company. A user with no row here is treated as Owner (as before roles existed)."""
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="roles")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="company_roles")
    role = models.CharField(max_length=12, default="OWNER")

    class Meta:
        unique_together = [("company", "user")]

    def __str__(self):
        return f"{self.user} - {self.role} - {self.company}"


# ---------------------------------------------------------------- multi-company plumbing
class CompanyManager(models.Manager):
    """Only returns rows of the company the user is currently working in."""

    def get_queryset(self):
        qs = super().get_queryset()
        cid = tenancy.current_id()
        return qs.filter(company_id=cid) if cid else qs


class CompanyOwned(models.Model):
    """Base class for everything that belongs to one company."""
    company = models.ForeignKey(Company, null=True, blank=True, editable=False,
                                on_delete=models.PROTECT, related_name="+")

    objects = CompanyManager()          # scoped to the current company (the default)
    all_companies = models.Manager()    # unscoped, for system tasks only

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.company_id is None:
            self.company_id = tenancy.current_id()
        super().save(*args, **kwargs)


# ---------------------------------------------------------------- ledger accounts
class Account(CompanyOwned):
    """One ledger account. Every party gets one automatically."""

    class Group(models.TextChoices):
        ASSET = "ASSET", "Asset"
        LIABILITY = "LIABILITY", "Liability"
        LOAN = "LOAN", "Loans & Advances (Asset)"
        MISC = "MISC", "Miscellaneous Expenditure (Asset)"
        INCOME = "INCOME", "Income"
        EXPENSE = "EXPENSE", "Expense"
        EQUITY = "EQUITY", "Capital / Equity"

    class Side(models.TextChoices):
        DR = "DR", "Debit"
        CR = "CR", "Credit"

    name = models.CharField(max_length=200)
    code = models.CharField(max_length=30, null=True, blank=True)
    group = models.CharField(max_length=10, choices=Group.choices)
    opening_balance = models.DecimalField(**MONEY)
    opening_side = models.CharField(max_length=2, choices=Side.choices, default=Side.DR)
    is_system = models.BooleanField(default=False)
    tree_group = models.CharField(max_length=60, blank=True, help_text="The group of the accounting tree this ledger sits under (blank = the usual place)")

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["company", "code"], name="uniq_account_code_per_company")]

    def __str__(self):
        return self.name


class Party(CompanyOwned):
    class Kind(models.TextChoices):
        CUSTOMER = "CUSTOMER", "Sundry Debtor (customer)"
        SUPPLIER = "SUPPLIER", "Sundry Creditor (supplier)"

    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.CUSTOMER)
    gstin = models.CharField(max_length=15, blank=True, help_text="Leave blank for unregistered")
    state_code = models.CharField(max_length=2, blank=True, help_text="Filled in from the GSTIN if you leave it empty. " + STATE_HELP)
    address_line = models.CharField(max_length=300, blank=True)
    city = models.CharField(max_length=100, blank=True)
    pincode = models.CharField(max_length=6, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    credit_days = models.PositiveIntegerField(default=0)
    credit_limit = models.DecimalField(**MONEY)
    price_list = models.ForeignKey("PriceList", null=True, blank=True, on_delete=models.SET_NULL, related_name="parties",
                                   help_text="Sale bills to this party pick up the rates of this list")
    opening_balance = models.DecimalField(**MONEY)
    opening_side = models.CharField(
        max_length=2, choices=Account.Side.choices, default=Account.Side.DR,
        help_text="DR = they owe us. CR = we owe them.")
    is_active = models.BooleanField(default=True)
    account = models.OneToOneField(Account, null=True, editable=False,
                                   on_delete=models.PROTECT, related_name="party")

    class Meta:
        verbose_name_plural = "parties"
        ordering = ["name"]

    def clean(self):
        from . import gstin as gstin_check
        self.gstin = (self.gstin or "").strip().upper()
        if self.gstin:
            msg = gstin_check.error_for(self.gstin)
            if msg:
                raise ValidationError({"gstin": msg})
            code = gstin_check.state_code(self.gstin)
            if self.state_code and self.state_code != code:
                raise ValidationError({"state_code": f"The state code must be {code} to match the GSTIN."})
            self.state_code = code
        elif not self.state_code:
            raise ValidationError({"state_code": "Enter the state code, or the GSTIN."})

    @property
    def is_creditor(self):
        return self.kind == self.Kind.SUPPLIER

    def save(self, *args, **kwargs):
        if self.kind not in self.Kind.values:      # old "Both" parties count as debtors now
            self.kind = self.Kind.CUSTOMER
        super().save(*args, **kwargs)
        group = Account.Group.LIABILITY if self.kind == self.Kind.SUPPLIER else Account.Group.ASSET
        if self.account is None:
            self.account = Account.objects.create(
                name=self.name, group=group,
                opening_balance=self.opening_balance, opening_side=self.opening_side)
            super().save(update_fields=["account"])
        else:
            acct = self.account
            acct.group = group
            acct.name = self.name
            acct.opening_balance = self.opening_balance
            acct.opening_side = self.opening_side
            acct.save()

    def __str__(self):
        return f"{self.name} ({self.city})" if self.city else self.name


# ---------------------------------------------------------------- items
class Item(CompanyOwned):
    class Unit(models.TextChoices):
        PCS = "PCS", "Pieces"
        DZN = "DZN", "Dozen"
        SET = "SET", "Set"
        MTR = "MTR", "Meters"
        KGS = "KGS", "Kilograms"

    name = models.CharField(max_length=200)
    design_no = models.CharField(max_length=50, blank=True)
    hsn_code = models.CharField(max_length=8)
    unit = models.CharField(max_length=3, choices=Unit.choices, default=Unit.PCS)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2,
                                   help_text="Total GST %. For garments the rate is set automatically from the price on each bill; this is used when that rule does not apply.")
    sale_price = models.DecimalField(**MONEY)
    purchase_price = models.DecimalField(**MONEY)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def clean(self):
        self.hsn_code = (self.hsn_code or "").strip()
        if not re.fullmatch(r"\d{4,8}", self.hsn_code):
            raise ValidationError({"hsn_code": "HSN code must be 4 to 8 digits."})

    def __str__(self):
        return f"{self.name} {self.design_no}".strip()


class ItemVariant(models.Model):
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name="variants")
    size = models.CharField(max_length=20, blank=True)
    color = models.CharField(max_length=40, blank=True)
    barcode = models.CharField(max_length=50, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["size", "color", "id"]

    @property
    def label(self):
        return " / ".join(x for x in (self.size, self.color) if x) or "Standard"

    def __str__(self):
        return f"{self.item} {self.size} {self.color}".strip()


# ---------------------------------------------------------------- numbering
class DocumentSeries(CompanyOwned):
    """Gapless counters: one row per document type per financial year."""
    doc_type = models.CharField(max_length=20)
    financial_year = models.CharField(max_length=7)  # "2026-27"
    prefix = models.CharField(max_length=5)
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = [("company", "doc_type", "financial_year")]


# ---------------------------------------------------------------- vouchers (the ledger)
class PartyAddress(CompanyOwned):
    """A shipping (consignee) address of a party. The default one is filled in on the party's sale bills."""
    party = models.ForeignKey("Party", on_delete=models.CASCADE, related_name="addresses")
    label = models.CharField(max_length=60, help_text="e.g. Warehouse, Shop 2, Vijayawada branch")
    name = models.CharField("Consignee name", max_length=200, blank=True)
    gstin = models.CharField("GSTIN", max_length=15, blank=True, help_text="Use URP if the consignee is unregistered")
    address_line = models.CharField(max_length=300)
    city = models.CharField(max_length=100, blank=True)
    pincode = models.CharField(max_length=6, blank=True)
    state_code = models.CharField(max_length=2, blank=True)
    phone = models.CharField(max_length=20, blank=True)
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_default", "label"]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.is_default:
            PartyAddress.all_companies.filter(party=self.party, is_default=True).exclude(pk=self.pk).update(is_default=False)

    def __str__(self):
        return f"{self.party} - {self.label}"


class PriceList(CompanyOwned):
    """A named set of selling rates (e.g. Wholesale, Dealer). A party linked to it gets these rates on sale bills."""
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["company", "name"], name="uniq_pricelist_name")]

    def __str__(self):
        return self.name


class PriceListItem(models.Model):
    price_list = models.ForeignKey(PriceList, on_delete=models.CASCADE, related_name="entries")
    item = models.ForeignKey("Item", on_delete=models.CASCADE, related_name="+")
    rate = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["price_list", "item"], name="uniq_pricelist_item")]

    def __str__(self):
        return f"{self.price_list} / {self.item} = {self.rate}"


class Salesman(CompanyOwned):
    """A salesman or agent. Bills can be tagged with one for sales, outstanding and commission reports."""
    name = models.CharField(max_length=100)
    phone = models.CharField(max_length=20, blank=True)
    commission_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"),
                                         help_text="Commission % on sales (without GST), after returns")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["company", "name"], name="uniq_salesman_name")]

    def __str__(self):
        return self.name


class Division(CompanyOwned):
    """A brand or client the business is done for. Bills, payments and expenses can be tagged with one,
    and reports can then be run for each division."""
    name = models.CharField(max_length=100)
    note = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["company", "name"], name="uniq_division_name")]

    def __str__(self):
        return self.name


class Voucher(CompanyOwned):
    class Type(models.TextChoices):
        SALES = "SALES", "Sales"
        PURCHASE = "PURCHASE", "Purchase"
        CREDIT_NOTE = "CREDIT_NOTE", "Credit note (sales return)"
        DEBIT_NOTE = "DEBIT_NOTE", "Debit note (purchase return)"
        RECEIPT = "RECEIPT", "Receipt"
        PAYMENT = "PAYMENT", "Payment"
        EXPENSE = "EXPENSE", "Expense"
        CONTRA = "CONTRA", "Contra (cash/bank transfer)"
        JOURNAL = "JOURNAL", "Journal"

    division = models.ForeignKey("Division", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    remarks = models.CharField(max_length=300, blank=True, default="")
    voucher_type = models.CharField(max_length=12, choices=Type.choices)
    number = models.CharField(max_length=30)
    date = models.DateField()
    narration = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL)

    class Meta:
        unique_together = [("company", "voucher_type", "number")]
        ordering = ["-date", "-id"]

    def __str__(self):
        return f"{self.number} ({self.date})"


class VoucherLine(models.Model):
    """Double entry: every voucher's debits must equal its credits."""
    voucher = models.ForeignKey(Voucher, on_delete=models.CASCADE, related_name="lines")
    account = models.ForeignKey(Account, on_delete=models.PROTECT, related_name="entries")
    debit = models.DecimalField(**MONEY)
    credit = models.DecimalField(**MONEY)
    memo = models.CharField(max_length=200, blank=True, default="",
                            help_text="Optional note for this line, shown in the ledger instead of the voucher narration")
    ref_no = models.CharField("Voucher no.", max_length=100, blank=True, default="",
                              help_text="Bill, voucher or cheque numbers this line refers to (several can be typed, separated by commas)")
    cleared_on = models.DateField(null=True, blank=True,
                                  help_text="Date the bank cleared this entry (bank reconciliation)")

    def __str__(self):
        return f"{self.account.name}  Dr {self.debit}  Cr {self.credit}"

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(Q(debit__gt=0, credit=0) | Q(credit__gt=0, debit=0)),
                name="voucherline_one_side_only"),
        ]


# ---------------------------------------------------------------- invoices
class Invoice(CompanyOwned):
    class Type(models.TextChoices):
        SALE = "SALE", "Sale invoice"
        PURCHASE = "PURCHASE", "Purchase bill"
        SALE_RETURN = "SALE_RETURN", "Credit note (sale return)"
        PURCHASE_RETURN = "PURCHASE_RETURN", "Debit note (purchase return)"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        POSTED = "POSTED", "Posted"
        CANCELLED = "CANCELLED", "Cancelled"

    invoice_type = models.CharField(max_length=15, choices=Type.choices, default=Type.SALE)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    # Sale numbers are auto-assigned when posted (gapless). Purchase = supplier's own number.
    number = models.CharField(max_length=16, null=True, blank=True)
    date = models.DateField()
    financial_year = models.CharField(max_length=7, blank=True, editable=False)

    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="invoices")
    place_of_supply = models.CharField(max_length=2, help_text=STATE_HELP)
    is_igst = models.BooleanField(default=False, editable=False)
    reverse_charge = models.BooleanField(default=False)
    salesman = models.ForeignKey("Salesman", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    division = models.ForeignKey("Division", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    is_proforma = models.BooleanField(
        default=False, help_text="A proforma bill is a quotation-style bill. It never touches the books, stock or GST.")
    ref_number = models.CharField("Original bill no.", max_length=40, blank=True,
                                  help_text="For a sales / purchase return: the bill it is against.")
    ref_date = models.DateField("Original bill date", null=True, blank=True)
    itc_eligible = models.BooleanField("Input credit allowed", default=True,
                                       help_text="Untick for purchases whose GST cannot be claimed (blocked credit). The GST then becomes part of the cost.")

    # GSTN planned to make Ship-to GSTIN mandatory (advisory 17 Jun 2026) but put it on hold in July 2026.
    # Capturing it now is safe and keeps us ready.
    ship_to_name = models.CharField(max_length=200, blank=True)
    ship_to_gstin = models.CharField(max_length=15, blank=True, help_text="Use URP if consignee is unregistered")
    ship_to_address = models.CharField(max_length=300, blank=True)
    ship_to_city = models.CharField(max_length=100, blank=True)
    ship_to_pincode = models.CharField(max_length=6, blank=True)
    ship_to_state_code = models.CharField(max_length=2, blank=True)

    # Transport (needed for e-way bill)
    transporter_name = models.CharField(max_length=200, blank=True)
    transporter_gstin = models.CharField(max_length=15, blank=True)
    vehicle_no = models.CharField(max_length=15, blank=True)
    distance_km = models.PositiveIntegerField(default=0)
    lr_no = models.CharField("LR / GR number", max_length=30, blank=True)
    lr_date = models.DateField(null=True, blank=True)

    # Totals (filled by services.recalculate_invoice)
    taxable_value = models.DecimalField(**MONEY, editable=False)
    cgst = models.DecimalField(**MONEY, editable=False)
    sgst = models.DecimalField(**MONEY, editable=False)
    igst = models.DecimalField(**MONEY, editable=False)
    round_off = models.DecimalField(**MONEY, editable=False)
    total = models.DecimalField(**MONEY, editable=False)
    # Typed in on the bill. The discount lowers the taxable value (shared over the lines, GST is charged on what is left);
    # the adjustment is added to (or, if negative, taken off) the bill total and goes to its own ledger.
    discount = models.DecimalField("Discount to party", **MONEY, help_text="Whole-bill discount in rupees")
    adjustment = models.DecimalField(**MONEY, help_text="Extra amount added (+) or taken off (-) the bill total")

    # Filled by the GSP integration later
    irn = models.CharField(max_length=64, blank=True)
    ack_no = models.CharField(max_length=30, blank=True)
    ack_date = models.DateTimeField(null=True, blank=True)
    signed_qr = models.TextField(blank=True)
    irn_cancelled_at = models.DateTimeField(null=True, blank=True)
    ewb_no = models.CharField(max_length=20, blank=True)
    ewb_date = models.DateTimeField(null=True, blank=True)
    ewb_valid_till = models.DateTimeField(null=True, blank=True)
    ewb_cancelled_at = models.DateTimeField(null=True, blank=True)

    voucher = models.OneToOneField(Voucher, null=True, blank=True, editable=False,
                                   on_delete=models.PROTECT, related_name="invoice")
    source_order = models.ForeignKey("Order", null=True, blank=True, editable=False,
                                     on_delete=models.SET_NULL, related_name="invoices")
    notes = models.CharField("Remarks", max_length=300, blank=True, default="",
                             help_text="Printed on the bill, e.g. payment terms")
    narration = models.CharField(max_length=300, blank=True, default="",
                                 help_text="Internal. Shown in the ledger, not printed on the bill")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["-date", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "invoice_type", "financial_year", "number"],
                condition=Q(invoice_type__in=["SALE", "SALE_RETURN"], is_proforma=False),
                name="uniq_sales_doc_number"),
            models.UniqueConstraint(
                fields=["company", "financial_year", "number"],
                condition=Q(is_proforma=True),
                name="uniq_proforma_number"),
            models.UniqueConstraint(
                fields=["company", "invoice_type", "financial_year", "party", "number"],
                condition=Q(invoice_type__in=["PURCHASE", "PURCHASE_RETURN"], is_proforma=False),
                name="uniq_purchase_doc_number"),
        ]

    def save(self, *args, **kwargs):
        from .services import financial_year
        self.financial_year = financial_year(self.date)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.number or 'DRAFT'} - {self.party.name}"


class InvoiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    variant = models.ForeignKey(ItemVariant, null=True, blank=True, on_delete=models.PROTECT)
    description = models.CharField(max_length=200, blank=True)
    hsn_code = models.CharField(max_length=8)
    qty = models.DecimalField(max_digits=12, decimal_places=3)
    unit = models.CharField(max_length=3, choices=Item.Unit.choices, default=Item.Unit.PCS)
    rate = models.DecimalField(max_digits=12, decimal_places=2)
    discount_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2)
    order_line = models.ForeignKey("OrderLine", null=True, blank=True, editable=False,
                                   on_delete=models.SET_NULL, related_name="invoice_lines")

    taxable_value = models.DecimalField(**MONEY, editable=False)
    cgst_amount = models.DecimalField(**MONEY, editable=False)
    sgst_amount = models.DecimalField(**MONEY, editable=False)
    igst_amount = models.DecimalField(**MONEY, editable=False)
    line_total = models.DecimalField(**MONEY, editable=False)


# ---------------------------------------------------------------- payments
class Payment(CompanyOwned):
    class Direction(models.TextChoices):
        RECEIPT = "RECEIPT", "Received from party"
        PAYMENT = "PAYMENT", "Paid to party"

    class Mode(models.TextChoices):
        CASH = "CASH", "Cash"
        BANK = "BANK", "Bank transfer / NEFT / RTGS"
        UPI = "UPI", "UPI"
        CHEQUE = "CHEQUE", "Cheque"

    direction = models.CharField(max_length=7, choices=Direction.choices)
    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="payments")
    date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    mode = models.CharField(max_length=6, choices=Mode.choices, default=Mode.CASH)
    reference = models.CharField(max_length=100, blank=True, help_text="UTR / cheque no.")
    bank = models.ForeignKey("BankAccount", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    narration = models.CharField(max_length=300, blank=True)
    voucher = models.OneToOneField(Voucher, null=True, blank=True, editable=False,
                                   on_delete=models.PROTECT, related_name="payment")
    division = models.ForeignKey("Division", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    opening_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"),
                                         help_text="Part of this payment set against the party's opening balance")
    cancelled_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)


class PaymentAllocation(models.Model):
    """Which invoice(s) a payment settles. Needed for bill-wise outstanding."""
    payment = models.ForeignKey(Payment, on_delete=models.CASCADE, related_name="allocations")
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="allocations")
    amount = models.DecimalField(max_digits=14, decimal_places=2)


# ---------------------------------------------------------------- stored bill files
def attachment_path(instance, filename):
    """Stored under media/bills/YYYY/MM/<random>.<ext>. The original name is kept in the database."""
    ext = os.path.splitext(filename)[1].lower()
    today = timezone.localdate()
    return f"bills/c{instance.company_id or tenancy.current_id() or 0}/{today.year}/{today.month:02d}/{uuid.uuid4().hex}{ext}"


class Attachment(CompanyOwned):
    """A scanned / photographed bill or document, optionally linked to a party, invoice or payment."""

    class Kind(models.TextChoices):
        PURCHASE_BILL = "PURCHASE_BILL", "Supplier bill"
        SALE_COPY = "SALE_COPY", "Sale bill copy"
        RECEIPT = "RECEIPT", "Payment receipt / bank slip"
        TRANSPORT = "TRANSPORT", "LR / transport receipt"
        EWAY = "EWAY", "E-way bill copy"
        EXPENSE = "EXPENSE", "Expense receipt"
        OTHER = "OTHER", "Other"

    file = models.FileField(upload_to=attachment_path)
    original_name = models.CharField(max_length=255)
    size_bytes = models.PositiveIntegerField(default=0)
    kind = models.CharField(max_length=15, choices=Kind.choices, default=Kind.PURCHASE_BILL)
    title = models.CharField(max_length=200, blank=True)
    doc_date = models.DateField(default=timezone.localdate)
    party = models.ForeignKey(Party, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="attachments")
    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="attachments")
    payment = models.ForeignKey(Payment, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="attachments")
    expense = models.ForeignKey("Expense", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="attachments")
    notes = models.CharField(max_length=300, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, editable=False)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-doc_date", "-id"]

    @property
    def is_image(self):
        return self.original_name.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))

    def __str__(self):
        return self.title or self.original_name


# ---------------------------------------------------------------- GST portal call history
class ComplianceLog(models.Model):
    """Audit trail of every e-invoice / e-way bill request, successful or not."""

    class Action(models.TextChoices):
        IRN_GENERATE = "IRN_GENERATE", "Generate e-invoice"
        IRN_CANCEL = "IRN_CANCEL", "Cancel e-invoice"
        EWB_GENERATE = "EWB_GENERATE", "Generate e-way bill"
        EWB_CANCEL = "EWB_CANCEL", "Cancel e-way bill"

    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="compliance_logs")
    action = models.CharField(max_length=15, choices=Action.choices)
    success = models.BooleanField(default=False)
    provider = models.CharField(max_length=10)
    request_json = models.JSONField(null=True, blank=True)
    response_json = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-id"]


# ---------------------------------------------------------------- expenses
class ExpenseHead(CompanyOwned):
    """A category of spending: Transportation, Rent, Salaries... Each has its own ledger account."""
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    account = models.OneToOneField(Account, null=True, editable=False, on_delete=models.PROTECT,
                                   related_name="expense_head")

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["company", "name"], name="uniq_head_per_company")]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.account is None:
            self.account = Account.objects.create(name=self.name, group=Account.Group.EXPENSE)
            super().save(update_fields=["account"])
        elif self.account.name != self.name:
            self.account.name = self.name
            self.account.save(update_fields=["name"])

    def __str__(self):
        return self.name


class Expense(CompanyOwned):
    class Mode(models.TextChoices):
        CASH = "CASH", "Cash"
        BANK = "BANK", "Bank transfer / NEFT / RTGS"
        UPI = "UPI", "UPI"
        CHEQUE = "CHEQUE", "Cheque"
        CREDIT = "CREDIT", "On credit (pay later)"

    date = models.DateField()
    head = models.ForeignKey(ExpenseHead, on_delete=models.PROTECT, related_name="expenses")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    mode = models.CharField(max_length=6, choices=Mode.choices, default=Mode.CASH)
    party = models.ForeignKey(Party, null=True, blank=True, on_delete=models.PROTECT,
                              related_name="expenses",
                              help_text="Needed if on credit, e.g. the transporter you will pay later")
    payee = models.CharField("Paid to", max_length=200, blank=True)
    reference = models.CharField(max_length=100, blank=True, help_text="UTR / cheque no. / receipt no.")
    bank = models.ForeignKey("BankAccount", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    narration = models.CharField(max_length=300, blank=True)
    supplier_gstin = models.CharField(max_length=15, blank=True, help_text="Needed to claim the GST as input credit")
    bill_no = models.CharField("Supplier's bill number", max_length=30, blank=True)
    cgst = models.DecimalField(**MONEY, editable=False)
    sgst = models.DecimalField(**MONEY, editable=False)
    igst = models.DecimalField(**MONEY, editable=False)
    itc_eligible = models.BooleanField("Input credit allowed", default=True)
    gst_rate = models.DecimalField("GST rate in the amount (%)", max_digits=5, decimal_places=2,
                                   default=Decimal("0.00"), help_text="0 if the bill has no GST")
    voucher = models.OneToOneField(Voucher, null=True, blank=True, editable=False,
                                   on_delete=models.PROTECT, related_name="expense")
    division = models.ForeignKey("Division", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["-date", "-id"]

    @property
    def gst_total(self):
        return self.cgst + self.sgst + self.igst

    @property
    def base_amount(self):
        """The part of the amount that is not GST."""
        return self.amount - self.gst_total

    def __str__(self):
        return f"{self.head} {self.amount} ({self.date})"


# ---------------------------------------------------------------- stock value (for profit & loss)
class StockValue(CompanyOwned):
    """
    Value of unsold goods on a date, entered by hand (e.g. after a stock-take on 31 March).
    The profit & loss and balance sheet use the latest value on or before the report date.
    """
    date = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["-date", "-id"]

    def __str__(self):
        return f"Stock {self.amount} on {self.date}"


# ---------------------------------------------------------------- stock tracking
class StockMovement(CompanyOwned):
    """
    One line of the stock book. qty is signed: + adds stock, - removes it.
    Rows with an invoice are created automatically when a bill is posted (and removed if it is
    cancelled). Opening stock and adjustments are entered by hand.
    """

    class Kind(models.TextChoices):
        OPENING = "OPENING", "Opening stock"
        PURCHASE = "PURCHASE", "Purchase"
        SALE = "SALE", "Sale"
        SALE_RETURN = "SALE_RETURN", "Sale return"
        PURCHASE_RETURN = "PURCHASE_RETURN", "Purchase return"
        ADJUSTMENT = "ADJUSTMENT", "Adjustment"

    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="movements")
    variant = models.ForeignKey("ItemVariant", null=True, blank=True, on_delete=models.SET_NULL, related_name="movements")
    date = models.DateField()
    qty = models.DecimalField(max_digits=12, decimal_places=3)
    kind = models.CharField(max_length=15, choices=Kind.choices)
    unit_cost = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal("0"))
    invoice = models.ForeignKey(Invoice, null=True, blank=True, on_delete=models.CASCADE,
                                related_name="stock_movements")
    note = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["date", "id"]
        indexes = [models.Index(fields=["company", "item", "date"])]

    def __str__(self):
        return f"{self.item} {self.qty} on {self.date}"


# ---------------------------------------------------------------- banking
class BankAccount(CompanyOwned):
    """A bank account of the company. Each has its own ledger account, so every bank has its own book."""
    name = models.CharField(max_length=100, help_text="e.g. HDFC Current A/c")
    bank_name = models.CharField(max_length=100, blank=True)
    account_no = models.CharField(max_length=30, blank=True)
    ifsc = models.CharField("IFSC", max_length=11, blank=True)
    branch = models.CharField(max_length=100, blank=True)
    opening_balance = models.DecimalField(**MONEY)
    opening_side = models.CharField(max_length=2, choices=Account.Side.choices, default=Account.Side.DR,
                                    help_text="DR = money in the bank. CR = overdraft.")
    is_default = models.BooleanField(default=False, help_text="Used when a payment does not say which bank")
    is_active = models.BooleanField(default=True)
    account = models.OneToOneField(Account, null=True, editable=False, on_delete=models.PROTECT,
                                   related_name="bank")

    class Meta:
        ordering = ["-is_default", "name"]

    def save(self, *args, **kwargs):
        if self.is_default:
            cid = self.company_id or tenancy.current_id()
            BankAccount.all_companies.filter(company_id=cid, is_default=True).exclude(pk=self.pk).update(is_default=False)
        super().save(*args, **kwargs)
        if self.account is None:
            self.account = Account.objects.create(name=self.name, group=Account.Group.ASSET,
                                                  opening_balance=self.opening_balance, opening_side=self.opening_side)
            super().save(update_fields=["account"])
        else:
            acct = self.account
            acct.name, acct.opening_balance, acct.opening_side = self.name, self.opening_balance, self.opening_side
            acct.save()

    def __str__(self):
        return self.name


class PostDatedCheque(CompanyOwned):
    """
    A cheque received from a customer or given to a supplier that cannot be cashed yet.
    It is only a reminder until it clears: the ledger entry is made when you mark it as cleared.
    """

    class Direction(models.TextChoices):
        RECEIVED = "RECEIVED", "Received from customer"
        ISSUED = "ISSUED", "Issued to supplier"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        CLEARED = "CLEARED", "Cleared"
        BOUNCED = "BOUNCED", "Bounced"
        CANCELLED = "CANCELLED", "Cancelled / returned"

    direction = models.CharField(max_length=8, choices=Direction.choices)
    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="cheques")
    cheque_no = models.CharField(max_length=20)
    cheque_date = models.DateField(help_text="The date written on the cheque")
    drawee_bank = models.CharField("Cheque drawn on (bank)", max_length=100, blank=True)
    bank = models.ForeignKey(BankAccount, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                             help_text="Our bank where it will be deposited / paid from")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    entry_date = models.DateField(default=timezone.localdate)
    narration = models.CharField(max_length=300, blank=True)
    payment = models.OneToOneField(Payment, null=True, blank=True, editable=False, on_delete=models.PROTECT,
                                   related_name="cheque")
    cleared_on = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["cheque_date", "id"]
        indexes = [models.Index(fields=["company", "status", "cheque_date"])]

    def __str__(self):
        return f"Cheque {self.cheque_no} {self.amount}"


# ---------------------------------------------------------------- quotations, orders, delivery notes
class Order(CompanyOwned):
    """Quotation, sales order, delivery note (challan) or purchase order. Bills are made from these."""

    class Type(models.TextChoices):
        QUOTATION = "QUOTATION", "Quotation"
        SALES_ORDER = "SALES_ORDER", "Sales order"
        DELIVERY_NOTE = "DELIVERY_NOTE", "Delivery note"
        PURCHASE_ORDER = "PURCHASE_ORDER", "Purchase order"

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        CLOSED = "CLOSED", "Closed"
        CANCELLED = "CANCELLED", "Cancelled"

    doc_type = models.CharField(max_length=14, choices=Type.choices)
    number = models.CharField(max_length=16)
    date = models.DateField()
    financial_year = models.CharField(max_length=7, blank=True, editable=False)
    party = models.ForeignKey(Party, on_delete=models.PROTECT, related_name="orders")
    place_of_supply = models.CharField(max_length=2, help_text=STATE_HELP)
    due_date = models.DateField(null=True, blank=True, help_text="Valid until (quotation) or deliver by")
    reference = models.CharField(max_length=100, blank=True, help_text="The other party's order / reference number")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    parent = models.ForeignKey("self", null=True, blank=True, editable=False, on_delete=models.SET_NULL,
                               related_name="children")
    remarks = models.CharField(max_length=300, blank=True)
    vehicle_no = models.CharField("Vehicle no.", max_length=20, blank=True)
    transport = models.CharField("Transport / LR no.", max_length=100, blank=True)
    taxable_value = models.DecimalField(**MONEY, editable=False)
    tax_total = models.DecimalField(**MONEY, editable=False)
    total = models.DecimalField(**MONEY, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["-date", "-id"]
        constraints = [models.UniqueConstraint(fields=["company", "doc_type", "financial_year", "number"],
                                               name="uniq_order_number")]

    def save(self, *args, **kwargs):
        from .services import financial_year
        self.financial_year = financial_year(self.date)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.number} - {self.party.name}"


class OrderLine(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="lines")
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    description = models.CharField(max_length=200, blank=True)
    hsn_code = models.CharField(max_length=8)
    unit = models.CharField(max_length=3, choices=Item.Unit.choices, default=Item.Unit.PCS)
    qty = models.DecimalField(max_digits=12, decimal_places=3)
    rate = models.DecimalField(max_digits=12, decimal_places=2)
    discount_pct = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2)
    taxable_value = models.DecimalField(**MONEY, editable=False)
    tax_amount = models.DecimalField(**MONEY, editable=False)
    line_total = models.DecimalField(**MONEY, editable=False)


# ---------------------------------------------------------------- GSTR-2B and GST payment
class Gstr2bUpload(CompanyOwned):
    """A GSTR-2B file downloaded from the GST portal, kept so it can be compared with the books at any time."""
    return_period = models.CharField(max_length=6, help_text="MMYYYY")
    file_name = models.CharField(max_length=255)
    source = models.CharField(max_length=5)
    docs = models.JSONField(default=list)
    uploaded_at = models.DateTimeField(auto_now_add=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["-return_period", "-id"]

    def __str__(self):
        return f"GSTR-2B {self.return_period[:2]}-{self.return_period[2:]}"


class GstSettlement(CompanyOwned):
    """A recorded GST payment: input credit set against tax payable, and any cash paid."""
    date = models.DateField()
    as_on = models.DateField()
    voucher = models.OneToOneField(Voucher, on_delete=models.PROTECT, related_name="gst_settlement")
    itc_used = models.DecimalField(**MONEY)
    cash_paid = models.DecimalField(**MONEY)
    summary = models.JSONField(default=dict)
    reference = models.CharField(max_length=60, blank=True, help_text="Challan / CPIN number")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, editable=False)

    class Meta:
        ordering = ["-date", "-id"]


# ---------------------------------------------------------------- audit log
class AuditLog(CompanyOwned):
    """Who changed, cancelled or deleted what, and when. Written automatically (see audit.py); never edited."""
    when = models.DateTimeField(default=timezone.now, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    username = models.CharField(max_length=150, blank=True)
    action = models.CharField(max_length=10, db_index=True)      # CREATE / UPDATE / CANCEL / DELETE
    model_name = models.CharField(max_length=40, db_index=True)
    object_id = models.CharField(max_length=20, blank=True)
    object_repr = models.CharField(max_length=200, blank=True)
    detail = models.TextField(blank=True)
    reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-when", "-id"]

    def __str__(self):
        return f"{self.when:%d-%m-%Y %H:%M} {self.username} {self.action} {self.model_name} {self.object_repr}"


from . import audit  # noqa: E402

audit.connect()
