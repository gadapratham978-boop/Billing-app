from django.core.management.base import BaseCommand

from billing import autobackup


class Command(BaseCommand):
    help = "Make a backup copy of the SQLite database now (keeps the newest 30)."

    def handle(self, *args, **opts):
        path = autobackup.run()
        self.stdout.write(self.style.SUCCESS(f"Backup saved: {path}") if path else "Nothing to back up (not SQLite?).")
