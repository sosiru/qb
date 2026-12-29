"""Email every scheduled report that is due, logging a ReportExport per send.

    python manage.py send_scheduled_reports            # send due reports (run from cron, e.g. hourly)
    python manage.py send_scheduled_reports --dry-run  # list what is due
    python manage.py send_scheduled_reports --report <uuid> --force   # send one now
"""
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from corporate.models import ScheduledReport
from corporate.services import send_due_scheduled_reports


class Command(BaseCommand):
    help = "Generate and email due scheduled reports."

    def add_arguments(self, parser):
        parser.add_argument("--report", action="append", dest="report_ids", help="Only this scheduled report id (repeatable).")
        parser.add_argument("--force", action="store_true", help="Send even if not yet due.")
        parser.add_argument("--dry-run", action="store_true", help="List due reports without sending.")

    def handle(self, *args, **options):
        now = timezone.now()
        if options["dry_run"]:
            queryset = ScheduledReport.objects.filter(active=True)
            if options["report_ids"]:
                queryset = queryset.filter(id__in=options["report_ids"])
            if not options["force"]:
                queryset = queryset.filter(Q(next_run_at__lte=now) | Q(next_run_at__isnull=True))
            for report in queryset:
                self.stdout.write(f"due: {report.id} {report.name} -> {', '.join(report.recipients)}")
            self.stdout.write(f"{queryset.count()} scheduled report(s) due.")
            return
        sent, failed = send_due_scheduled_reports(now=now, report_ids=options["report_ids"], force=options["force"])
        for report, export in sent:
            self.stdout.write(f"sent: {report.name} -> {', '.join(report.recipients)} ({export.file_name})")
        for report, exc in failed:
            self.stderr.write(f"failed: {report.name}: {exc}")
        self.stdout.write(self.style.SUCCESS(f"Sent {len(sent)} scheduled report(s); {len(failed)} failed."))
