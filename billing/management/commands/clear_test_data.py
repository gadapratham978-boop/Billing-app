"""
Delete the test transactions of ONE company so you can start with clean books.

    python manage.py clear_test_data "MY COMPANY" --dry-run     (only shows what would go)
    python manage.py clear_test_data "MY COMPANY"               (asks you to type the name, then deletes)

Deleted:  bills (with their lines and stock movements), payments and allocations, cheques, expenses,
          GST payments, every voucher, the number counters (numbering restarts at 1).
Kept:     company, parties (with opening balances), items, variants, banks, expense heads, users, orders,
          scanned documents, GSTR-2B uploads, hand-entered opening stock and stock adjustments.

A copy of the SQLite database file is saved next to it before anything is deleted.
Bills that carry a live IRN or e-way bill are refused unless you add --include-gst-documents.
"""
import shutil
from datetime import datetime

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from billing.models import (Company, ComplianceLog, DocumentSeries, Expense, GstSettlement, Invoice, Payment,
                            PaymentAllocation, PostDatedCheque, StockMovement, Voucher)


class Command(BaseCommand):
    help = "Delete all test bills, payments, expenses and vouchers of one company."

    def add_arguments(self, parser):
        parser.add_argument("company", help="Company name, exactly as shown in the app")
        parser.add_argument("--dry-run", action="store_true", help="Only show the counts")
        parser.add_argument("--include-gst-documents", action="store_true",
                            help="Also delete bills that have an IRN or an e-way bill number")

    def handle(self, *args, **opts):
        matches = Company.objects.filter(name__iexact=opts["company"].strip())
        if matches.count() != 1:
            names = ", ".join(Company.objects.values_list("name", flat=True))
            raise CommandError(f"No single company named '{opts['company']}'. Companies here: {names}")
        company = matches.get()
        cid = company.pk

        invoices = Invoice.all_companies.filter(company_id=cid)
        payments = Payment.all_companies.filter(company_id=cid)
        counts = [
            ("Bills", invoices.count()), ("Payments", payments.count()),
            ("Cheques", PostDatedCheque.all_companies.filter(company_id=cid).count()),
            ("Expenses", Expense.all_companies.filter(company_id=cid).count()),
            ("GST payments", GstSettlement.all_companies.filter(company_id=cid).count()),
            ("Vouchers", Voucher.all_companies.filter(company_id=cid).count()),
        ]
        self.stdout.write(f"\nCompany: {company.name}")
        for label, n in counts:
            self.stdout.write(f"  {label:14} {n}")

        live = invoices.filter(irn__gt="", irn_cancelled_at__isnull=True) | \
            invoices.filter(ewb_no__gt="", ewb_cancelled_at__isnull=True)
        if live.exists() and not opts["include_gst_documents"]:
            nums = ", ".join(str(n) for n in live.values_list("number", flat=True)[:10])
            raise CommandError(
                f"These bills have a live IRN or e-way bill: {nums}. Cancel them on the GST portal first, "
                "or run again with --include-gst-documents if they were only tests.")

        if opts["dry_run"]:
            self.stdout.write(self.style.WARNING("\nDry run: nothing was deleted."))
            return

        typed = input(f"\nThis permanently deletes the above. Type the company name ({company.name}) to confirm: ")
        if typed.strip().lower() != company.name.strip().lower():
            raise CommandError("Name did not match. Nothing was deleted.")

        db = settings.DATABASES["default"]
        if "sqlite" in db["ENGINE"]:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = f"{db['NAME']}.before-clear-{stamp}"
            shutil.copy2(db["NAME"], backup)
            self.stdout.write(f"Database copy saved: {backup}")

        with transaction.atomic():
            PostDatedCheque.all_companies.filter(company_id=cid).delete()
            PaymentAllocation.objects.filter(payment__company_id=cid).delete()
            payments.delete()
            ComplianceLog.objects.filter(invoice__company_id=cid).delete()
            invoices.delete()                                  # lines and invoice stock movements go with them
            Expense.all_companies.filter(company_id=cid).delete()
            GstSettlement.all_companies.filter(company_id=cid).delete()
            Voucher.all_companies.filter(company_id=cid).delete()   # voucher lines go with them
            DocumentSeries.all_companies.filter(company_id=cid).delete()
        self.stdout.write(self.style.SUCCESS("\nDone. The books of this company are now empty of transactions."))
