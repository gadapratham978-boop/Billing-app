from django.core.management.base import BaseCommand

from billing import tenancy
from billing.models import Company, ExpenseHead


class Command(BaseCommand):
    help = 'Add an expense head (and its ledger) to every company, e.g.  add_expense_head "Ironed Vacuum Table"'

    def add_arguments(self, parser):
        parser.add_argument("name")

    def handle(self, *args, **opts):
        name = opts["name"].strip()
        for company in Company.objects.all():
            token = tenancy.set_current(company)
            try:
                head, created = ExpenseHead.objects.get_or_create(name=name)
                self.stdout.write(f"{company.name}: {'added' if created else 'already there'} - {head.name}")
            finally:
                tenancy.reset_current(token)
