from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from activity.models import ActivityLog


class Command(BaseCommand):
    help = "Delete activity log records older than --days (default ACTIVITY_LOG_RETENTION_DAYS, 90)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=getattr(settings, "ACTIVITY_LOG_RETENTION_DAYS", 90))

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(days=options["days"])
        deleted, _ = ActivityLog.objects.filter(created_at__lt=cutoff).delete()
        self.stdout.write(self.style.SUCCESS(f"Deleted {deleted} activity records older than {options['days']} days."))
