import time

from django.core.management.base import BaseCommand

from work.automations import tick


class Command(BaseCommand):
    help = "Trigger due automations; optionally stay running"

    def add_arguments(self, parser):
        parser.add_argument("--loop", action="store_true")

    def handle(self, *args, **options):
        while True:
            self.stdout.write(f"created={tick()}")
            if not options["loop"]:
                return
            time.sleep(15)
