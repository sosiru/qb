"""
Load the JSON files in fixtures/ into a freshly migrated database.

Reference tables that migrations already seed (notification templates, expense categories)
are replaced by the exported copies so foreign keys in the fixtures line up. Records are
reconciled with the current models (fields that no longer exist are dropped) and loaded in
one transaction with constraint checks deferred, so file order does not matter.

    python manage.py migrate && python manage.py load_demo_fixtures
"""
import json
from collections import Counter
from pathlib import Path

from django.apps import apps
from django.conf import settings
from django.core import serializers
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from qb.environment import demo_data_command

REPLACED_MODELS = ("notifications.notificationtemplate", "base.expensecategory")


@demo_data_command
class Command(BaseCommand):
    help = "Load demo data from fixtures/ into a fresh database."

    def add_arguments(self, parser):
        parser.add_argument("--dir", default=str(Path(settings.BASE_DIR) / "fixtures"))

    def handle(self, *args, **options):
        from eusers.models import User

        if User.objects.exists():
            raise CommandError("This database already has users. Load demo fixtures into a freshly migrated database only.")
        files = sorted(Path(options["dir"]).glob("*.json"))
        if not files:
            raise CommandError(f"No fixtures found in {options['dir']}")

        records, dropped = [], Counter()
        for path in files:
            records.extend(self.reconcile(json.loads(path.read_text()), dropped))
        present = {r["model"].lower() for r in records}

        with transaction.atomic(), connection.constraint_checks_disabled():
            for label in REPLACED_MODELS:
                if label in present:
                    apps.get_model(label).objects.all().delete()
            loaded = Counter()
            for obj in serializers.deserialize("python", records, ignorenonexistent=True):
                obj.save()
                loaded[obj.object._meta.label] += 1
        connection.check_constraints()

        for label, count in sorted(loaded.items()):
            self.stdout.write(f"  {label}: {count}")
        for (label, field), count in sorted(dropped.items()):
            self.stdout.write(self.style.WARNING(f"  dropped stale field {label}.{field} ({count} records)"))
        self.stdout.write(self.style.SUCCESS(f"Loaded {sum(loaded.values())} records from {len(files)} files."))

    @staticmethod
    def reconcile(records, dropped):
        for record in records:
            try:
                model = apps.get_model(record["model"])
            except LookupError:
                dropped[(record["model"], "<model removed>")] += 1
                continue
            known = {f.name for f in model._meta.get_fields()}
            for field in list(record["fields"]):
                if field not in known:
                    del record["fields"][field]
                    dropped[(model._meta.label, field)] += 1
            yield record
