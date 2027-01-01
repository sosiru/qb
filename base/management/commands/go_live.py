"""
Prepare a QuickBills database for go-live and report the deployment configuration.

Idempotent — safe to run on every deploy, after `migrate`:

    python manage.py go_live              # reference data + optional super admin, then the config report
    python manage.py go_live --check      # config report only, no writes; exits non-zero if something required is missing
    python manage.py go_live --with-demo  # development/stage only: also load the demo fixtures (refused in production)

On a new database load the mandatory fixture first (`loaddata fixtures/basic_data.json`, see base/fixtures.py);
go_live then tops up anything missing. Reference data only — never demo users, payees, batches or transactions:
  * ledger defaults (states, entry/transaction types, payment methods, execution profiles)
  * predefined expense categories and the bill presets
  * notification templates (seeded by migrations; any missing event/channel pair is restored from basic_data.json)
  * the Kenyan bank list (`load_banks`) when its data file is present

Default super admin (254700000000, from basic_data.json): while it still has the password baked into the fixture,
DEFAULT_SUPERUSER_PASSWORD replaces it; without that variable go_live warns, and `--check` fails outside development.

Optional extra super admin from SUPERADMIN_PHONE (or SUPERADMIN_USERNAME), SUPERADMIN_PASSWORD,
SUPERADMIN_EMAIL, SUPERADMIN_NAME. Skipped when unset; an existing user is never modified.
Passwords are never printed.

--with-demo on a database without users loads fixtures/basic_data.json + demo_data.json (`load_demo_fixtures`)
before the reference data; when demo data is already there it is skipped.
"""
import importlib
import json
import os
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from base.fixtures import BASIC_FIXTURE
from base.reference_data import DEFAULT_SUPERUSER_PHONE
from qb import environment as deployment


def fixture_records(model_label):
    return [r for r in _basic_records() if r["model"].lower() == model_label]


@lru_cache(maxsize=1)
def _basic_records():
    return tuple(json.loads(BASIC_FIXTURE.read_text())) if BASIC_FIXTURE.exists() else ()


def has_fixture_password(user):
    """True while the user still has the password hash shipped in basic_data.json."""
    return any(r["fields"].get("phone_number") == user.phone_number and r["fields"].get("password") == user.password
               for r in fixture_records("eusers.user"))


# (variable, resolved value, why) — must be set when ENV is stage or production. Values are read from settings,
# so legacy variable names (PESAWAY_API_KEY, PAYMENT_WEBHOOK_SECRET, DATABASE_* via compose) count too.
def required_outside_development():
    db = settings.DATABASES["default"]
    return [
        ("DJANGO_SECRET_KEY", settings.SECRET_KEY, "signing key"),
        ("DB_ENGINE", "" if "sqlite" in db["ENGINE"] else db["ENGINE"], "use django.db.backends.postgresql"),
        ("DB_NAME", db.get("NAME"), "database name"),
        ("DB_HOST", db.get("HOST"), "database host"),
        ("DB_USER", db.get("USER"), "database user"),
        ("DB_PASSWORD", db.get("PASSWORD"), "database password"),
        ("PAYMENT_MICROSERVICE_URL", settings.PAYMENT_MICROSERVICE_URL, "payment microservice"),
        ("PAYMENT_MICROSERVICE_API_KEY", settings.PAYMENT_MICROSERVICE_API_KEY, "payment microservice key"),
        ("PESAWAY_WEBHOOK_SECRET", settings.PESAWAY_WEBHOOK_SECRET, "verifies payment webhooks"),
        ("NOTIFY_URL", settings.NOTIFY_URL, "notifications service endpoint"),
        ("NOTIFY_API_KEY", settings.NOTIFY_API_KEY, "notifications service key"),
        ("ACTIVITY_LOG_API_TOKEN", settings.ACTIVITY_LOG_API_TOKEN, "lets the Tanzira activity console read /_activity/"),
    ]


SECRET_MARKERS = ("SECRET", "PASSWORD", "KEY", "TOKEN")


def mask(name, value):
    if value in (None, ""):
        return "(not set)"
    if any(marker in name for marker in SECRET_MARKERS):
        return f"set ({len(str(value))} chars, hidden)"
    return str(value)


class Command(BaseCommand):
    help = "Load go-live reference data (idempotent) and report the deployment configuration."

    def add_arguments(self, parser):
        parser.add_argument("--check", action="store_true", help="Only validate and print the configuration; write nothing.")
        parser.add_argument("--with-demo", action="store_true", help="Also seed demo data (development/stage only).")

    def handle(self, *args, **options):
        if options["with_demo"] and settings.ENV == deployment.PRODUCTION:
            raise CommandError("--with-demo is refused in production: demo data can never be loaded there.")
        if options["with_demo"] and not options["check"]:
            deployment.require_demo_data("go_live --with-demo")

        if not options["check"]:
            if options["with_demo"]:
                self.load_demo()
            self.bootstrap()
        missing = self.report()
        if missing and options["check"]:
            raise CommandError(f"Missing required configuration: {', '.join(missing)}")
        self.stdout.write(self.style.SUCCESS("go_live check complete." if options["check"] else "go_live complete."))

    # ------------------------------------------------------------------ writes

    def bootstrap(self):
        from base.reference_data import seed_payee_presets
        from base.services import seed_predefined_expense_categories
        from ledger.services import ensure_ledger_defaults

        self.stdout.write(self.style.MIGRATE_HEADING("Reference data"))
        with transaction.atomic():
            ensure_ledger_defaults()
            self.stdout.write("  ledger defaults: ok")
            categories = seed_predefined_expense_categories()
            self.stdout.write(f"  expense categories: {len(categories)}")
            self.stdout.write(f"  bill presets: {seed_payee_presets()} added")
            self.ensure_notification_templates()
        self.load_banks()
        self.ensure_default_superuser_password()
        self.ensure_superadmin()

    def ensure_notification_templates(self):
        from notifications.models import NotificationTemplate

        created = 0
        if BASIC_FIXTURE.exists():
            known_fields = {f.name for f in NotificationTemplate._meta.get_fields()}
            for record in fixture_records("notifications.notificationtemplate"):
                fields = {k: v for k, v in record["fields"].items() if k in known_fields and k not in ("created_at", "updated_at")}
                exists = NotificationTemplate.objects.filter(event_type=fields.get("event_type"), channel=fields.get("channel")).exists() \
                    or NotificationTemplate.objects.filter(code=fields.get("code")).exists()
                if not exists:
                    NotificationTemplate.objects.create(**fields)
                    created += 1
        total = NotificationTemplate.objects.count()
        self.stdout.write(f"  notification templates: {total} ({created} restored)")
        if not total:
            self.stdout.write(self.style.WARNING("  no notification templates — check that migrations ran"))

    def load_banks(self):
        try:
            module = importlib.import_module("base.management.commands.load_banks")
        except ImportError:
            self.stdout.write(self.style.WARNING("  banks: load_banks command not available, skipped"))
            return
        data = Path(getattr(module, "DATA", ""))
        if not data.is_file():
            self.stdout.write(self.style.WARNING(f"  banks: {data} not found, skipped (run `manage.py load_banks` once it exists)"))
            return
        call_command("load_banks", stdout=self.stdout)

    def ensure_default_superuser_password(self):
        """Replace the default super admin's fixture password from DEFAULT_SUPERUSER_PASSWORD (once)."""
        from eusers.models import User

        user = User.objects.filter(phone_number=DEFAULT_SUPERUSER_PHONE).first()
        if user is None or not has_fixture_password(user):
            return
        password = os.environ.get("DEFAULT_SUPERUSER_PASSWORD", "")
        if password:
            user.set_password(password)
            user.save(update_fields=["password", "updated_at"])
            self.stdout.write(self.style.SUCCESS(f"  default super admin {user.phone_number}: password set from DEFAULT_SUPERUSER_PASSWORD"))
            return
        style = self.style.WARNING if settings.ENV == deployment.DEVELOPMENT else self.style.ERROR
        self.stdout.write(style(f"  default super admin {user.phone_number} still has the fixture password: "
                                "set DEFAULT_SUPERUSER_PASSWORD and re-run go_live (or change it in the app)"))

    def ensure_superadmin(self):
        from eusers.models import User
        from eusers.utils import normalize_phone_number

        raw_phone = deployment.first_env(os.environ, "SUPERADMIN_PHONE", "SUPERADMIN_USERNAME")
        password = os.environ.get("SUPERADMIN_PASSWORD", "")
        if not raw_phone:
            self.stdout.write("  super admin: SUPERADMIN_PHONE not set, skipped")
            return
        phone = normalize_phone_number(raw_phone)
        if not phone:
            raise CommandError("SUPERADMIN_PHONE is not a valid phone number.")
        if User.objects.filter(phone_number=phone).exists():
            self.stdout.write(f"  super admin: {phone} already exists, left unchanged")
            return
        if not password:
            self.stdout.write(self.style.WARNING("  super admin: SUPERADMIN_PASSWORD not set, skipped"))
            return
        User.objects.create_superuser(
            phone,
            password,
            email=os.environ.get("SUPERADMIN_EMAIL", "").strip(),
            full_name=os.environ.get("SUPERADMIN_NAME", "").strip() or "Tanzira Admin",
            account_type=User.AccountType.SUPERADMIN,
            is_phone_verified=True,
        )
        self.stdout.write(self.style.SUCCESS(f"  super admin: created {phone}"))

    def load_demo(self):
        from eusers.models import User

        self.stdout.write(self.style.MIGRATE_HEADING("Demo data"))
        if User.objects.exclude(phone_number=DEFAULT_SUPERUSER_PHONE).exists():
            self.stdout.write("  skipped: this database already has users (demo fixtures load into a new database only)")
            return
        try:
            call_command("load_demo_fixtures", stdout=self.stdout)
        except CommandError as exc:
            self.stdout.write(self.style.WARNING(f"  skipped: {exc}"))

    # ------------------------------------------------------------------ report

    def report(self):
        from eusers.models import User

        env = settings.ENV
        self.stdout.write(self.style.MIGRATE_HEADING(f"Configuration (ENV={env}, DOMAIN={settings.DOMAIN})"))
        rows = [
            ("DEBUG", settings.DEBUG),
            ("DEMO_DATA_ENABLED", settings.DEMO_DATA_ENABLED),
            ("PRIVATE_NETWORK_ONLY", settings.PRIVATE_NETWORK_ONLY),
            ("PRIVATE_NETWORK_CIDRS", ", ".join(settings.PRIVATE_NETWORK_CIDRS)),
            ("TRUST_PROXY_HEADERS", settings.TRUST_PROXY_HEADERS),
            ("TANZIRA_SITE_URL", settings.TANZIRA_SITE_URL),
            ("QUICKBILLS_URL", settings.QUICKBILLS_URL),
            ("QUICKBILLS_API_URL", settings.QUICKBILLS_API_URL),
            ("FRONTEND_BASE_URL", settings.FRONTEND_BASE_URL),
            ("PAYMENT_MICROSERVICE_URL", settings.PAYMENT_MICROSERVICE_URL),
            ("PAYMENT_MICROSERVICE_SANDBOX", settings.PAYMENT_MICROSERVICE_SANDBOX),
            ("PAYMENT_CALLBACK_URL", settings.PAYMENT_CALLBACK_URL),
            ("NOTIFY_URL", settings.NOTIFY_URL),
            ("STORAGE_URL", settings.STORAGE_URL),
            ("ALLOWED_HOSTS", ", ".join(settings.ALLOWED_HOSTS)),
            ("CSRF_TRUSTED_ORIGINS", ", ".join(settings.CSRF_TRUSTED_ORIGINS)),
            ("CORS_ALLOWED_ORIGINS", "*" if settings.CORS_ALLOW_ALL_ORIGINS else ", ".join(settings.CORS_ALLOWED_ORIGINS)),
            ("DATABASE", settings.DATABASES["default"]["ENGINE"].rsplit(".", 1)[-1]),
            ("SESSION/CSRF cookies secure", getattr(settings, "SESSION_COOKIE_SECURE", False) and getattr(settings, "CSRF_COOKIE_SECURE", False)),
        ]
        for name, value in rows:
            self.stdout.write(f"  {name:<30} {value}")

        missing = []
        if env != deployment.DEVELOPMENT:
            self.stdout.write(self.style.MIGRATE_HEADING("Required variables"))
            for name, value, why in required_outside_development():
                ok = bool(str(value or "").strip())
                line = f"  {name:<30} {mask(name, value)}"
                if ok:
                    self.stdout.write(line)
                else:
                    missing.append(name)
                    self.stdout.write(self.style.ERROR(f"{line}  <- required: {why}"))
            default_admin = User.objects.filter(phone_number=DEFAULT_SUPERUSER_PHONE).first()
            if default_admin and has_fixture_password(default_admin):
                missing.append("DEFAULT_SUPERUSER_PASSWORD")
                self.stdout.write(self.style.ERROR(f"  {'DEFAULT_SUPERUSER_PASSWORD':<30} (not applied)  <- required: "
                                                   f"{DEFAULT_SUPERUSER_PHONE} still has the fixture password"))
            for name, value in (("SUPERADMIN_PHONE", os.environ.get("SUPERADMIN_PHONE")), ("SUPERADMIN_PASSWORD", os.environ.get("SUPERADMIN_PASSWORD"))):
                self.stdout.write(f"  {name:<30} {mask(name, value)}  (optional)")
            if settings.DEBUG:
                missing.append("DEBUG must be off")
        overrides = deployment.url_overrides(deployment.resolve())
        if env != deployment.DEVELOPMENT:
            self.stdout.write(self.style.MIGRATE_HEADING("Official host map"))
            if not overrides:
                self.stdout.write(f"  all service URLs match the official {env} map")
            for key, value, canonical in overrides:
                self.stdout.write(self.style.WARNING(f"  {key} is overridden: {value} (official: {canonical})"))
        for note in deployment.resolve().warnings:
            self.stdout.write(self.style.WARNING(f"  warning: {note}"))
        return missing
