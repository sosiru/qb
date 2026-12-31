"""
Load the JSON files in fixtures/ into a freshly migrated database.

Reuse seeded reference rows and translate fixture foreign keys before inserting
anything. The import and constraint checks run in one transaction.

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

# Parents precede children so composite keys use the database's UUIDs.
REFERENCE_KEYS = {
    "base.bank": ("code",),
    "base.expensecategory": ("name",),
    "notifications.notificationtemplate": ("event_type", "channel"),
    "ledger.state": ("name",),
    "ledger.accountfieldtype": ("name",),
    "ledger.entrytype": ("name",),
    "ledger.paymentmethod": ("name",),
    "ledger.transactiontype": ("name",),
    "ledger.balanceentrytype": ("name",),
    "ledger.executionprofile": ("name",),
    "ledger.ruleprofile": ("execution_profile", "order"),
    "ledger.ruleprofilecommand": ("rule_profile", "order"),
}


def reuse_references(records):
    remap = {}
    for label, keys in REFERENCE_KEYS.items():
        model = apps.get_model(label)
        fields = [model._meta.get_field(key) for key in keys]
        for record in records:
            if record["model"].lower() != label:
                continue
            lookup = {}
            for field in fields:
                value = record["fields"][field.name]
                if field.is_relation:
                    value = remap.get((field.related_model._meta.label_lower, str(value)), value)
                lookup[field.attname] = value
            pk = model.objects.filter(**lookup).values_list("pk", flat=True).first()
            if pk is not None:
                remap[label, str(record["pk"])] = str(pk)
            elif model.objects.filter(pk=record["pk"]).exists():
                raise CommandError(f"Conflicting reference ID for {label}: {record['pk']}")

    for record in records:
        if (record["model"].lower(), str(record["pk"])) in remap:
            continue
        model = apps.get_model(record["model"])
        for field in model._meta.fields:
            if not field.is_relation or field.name not in record["fields"]:
                continue
            value = record["fields"][field.name]
            record["fields"][field.name] = remap.get((field.related_model._meta.label_lower, str(value)), value)
        yield record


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

        with transaction.atomic():
            records = list(reuse_references(records))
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
