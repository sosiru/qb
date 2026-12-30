"""
Load fixtures/basic_data.json and then fixtures/demo_data.json into a freshly migrated database.

    python manage.py migrate && python manage.py load_demo_fixtures

Equivalent to `loaddata fixtures/basic_data.json` + `loaddata fixtures/demo_data.json` (basic is skipped when it is
already loaded). Refuses when demo data is already present or the database has users of its own.
Rebuild both files with `manage.py build_fixtures`; rules in base/fixtures.py.
"""
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from base import fixtures
from base.reference_data import DEFAULT_SUPERUSER_PHONE
from qb.environment import demo_data_command

DEMO_MARKER_PHONE = "254710956633"  # the demo super admin; present once demo_data.json is loaded


@demo_data_command
class Command(BaseCommand):
    help = "Load fixtures/basic_data.json (if needed) and fixtures/demo_data.json into a fresh database."

    def add_arguments(self, parser):
        parser.add_argument("--dir", default=str(fixtures.FIXTURE_DIR))

    def handle(self, *args, **options):
        from eusers.models import User

        basic, demo = Path(options["dir"]) / fixtures.BASIC_FIXTURE.name, Path(options["dir"]) / fixtures.DEMO_FIXTURE.name
        for path in (basic, demo):
            if not path.is_file():
                raise CommandError(f"{path} not found. Rebuild it with `manage.py build_fixtures`.")
        if User.objects.filter(phone_number=DEMO_MARKER_PHONE).exists():
            raise CommandError(f"Demo data is already loaded (user {DEMO_MARKER_PHONE} exists).")
        if User.objects.exclude(phone_number=DEFAULT_SUPERUSER_PHONE).exists():
            raise CommandError("This database already has users. Load demo fixtures into a freshly migrated database only.")

        if User.objects.filter(phone_number=DEFAULT_SUPERUSER_PHONE).exists():
            self.stdout.write(f"  {basic.name}: already loaded, skipped")
        else:
            call_command("loaddata", str(basic), stdout=self.stdout)
        call_command("loaddata", str(demo), stdout=self.stdout)
        self.stdout.write(self.style.SUCCESS(
            f"Demo data loaded: {User.objects.count()} users. Demo super admin {DEMO_MARKER_PHONE}; "
            "other demo users sign in with the shared demo password (see seed_demo_data)."
        ))
