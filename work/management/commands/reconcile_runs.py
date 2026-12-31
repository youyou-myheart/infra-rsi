from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from work.models import Attempt, Task


class Command(BaseCommand):
    help = "Park expired attempts for human reconciliation without re-running external actions"

    @transaction.atomic
    def handle(self, **options):
        expired = Attempt.objects.select_for_update().filter(status="running", deadline__lte=timezone.now())
        for job in expired:
            job.status = "review"
            job.save(update_fields=["status"])
            Task.objects.filter(pk=job.task_id).update(status="review")
            self.stdout.write(f"#{job.pk} → review")
