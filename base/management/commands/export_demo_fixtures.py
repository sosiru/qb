"""
Export the current database into fixtures/ — one JSON file per model ({app}_{Model}.json) —
so a fresh deployment can be filled with:

    python manage.py migrate && python manage.py load_demo_fixtures

Tables that migrate creates itself (content types, permissions), throwaway or secret
data (sessions, access tokens, OTPs, idempotency records) and the activity log are skipped.

    python manage.py seed_demo_data && python manage.py export_demo_fixtures
"""
import json
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core import serializers
from django.core.management.base import BaseCommand

from qb.environment import demo_data_command

SKIPPED_MODELS = {
    "contenttypes.contenttype", "auth.permission", "sessions.session", "admin.logentry",
    "eusers.accesstoken", "eusers.loginotp", "base.idempotencyrecord", "base.circuitbreakerstate",
    "activity.activitylog",
}


@demo_data_command
class Command(BaseCommand):
    help = "Export the current data to fixtures/ (one file per model) for load_demo_fixtures."

    def add_arguments(self, parser):
        parser.add_argument("--dir", default=str(Path(settings.BASE_DIR) / "fixtures"))

    def handle(self, *args, **options):
        out = Path(options["dir"])
        out.mkdir(parents=True, exist_ok=True)
        for stale in out.glob("*.json"):
            stale.unlink()
        total = files = 0
        for model in apps.get_models():
            label = model._meta.label_lower
            if label in SKIPPED_MODELS or model._meta.proxy or not model._meta.managed:
                continue
            qs = model._default_manager.order_by("pk")
            if not qs.exists():
                continue
            records = json.loads(serializers.serialize("json", qs))
            path = out / f"{model._meta.app_label}_{model.__name__}.json"
            path.write_text(json.dumps(records, indent=2, ensure_ascii=False))
            total, files = total + len(records), files + 1
            self.stdout.write(f"  {model._meta.label}: {len(records)}")
        self.stdout.write(self.style.SUCCESS(f"Exported {total} records to {files} files in {out}"))
