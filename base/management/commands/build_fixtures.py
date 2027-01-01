"""
Rebuild fixtures/basic_data.json and fixtures/demo_data.json from scratch (rules in base/fixtures.py).

    python manage.py build_fixtures                 # both files
    python manage.py build_fixtures --basic-only    # only basic_data.json (demo_data.json is left as is)

Every step runs as a child `manage.py` process against throwaway SQLite databases (DB_NAME override) in a temp
directory, so the database this process is configured with is never read or written:

  basic  migrate -> go_live (reference data) + default super admin + default organisation
         -> dumpdata --exclude=admin --exclude=contenttypes --exclude=auth.permission --exclude=sessions
            [runtime/secret excludes] --natural-foreign --indent=2
  demo   migrate -> loaddata basic_data.json -> seed_demo_data -> seed_corporate_demo -> dumpdata (same shape)
         -> keep only records that are new or changed relative to basic_data
  check  migrate -> loaddata basic_data.json demo_data.json -> dumpdata must equal the demo database

The default super admin's password comes from DEFAULT_SUPERUSER_PASSWORD; when unset it is read from (or, the
first time, generated into) .dev/quickbills-superuser-password next to this repo. It is never printed. Only its
hash lands in basic_data.json: production must change it (go_live does, from DEFAULT_SUPERUSER_PASSWORD).
"""
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from base import fixtures
from qb.environment import demo_data_command

PASSWORD_FILE = Path(settings.BASE_DIR).parent / ".dev" / "quickbills-superuser-password"
# Never inherited by the child processes: they must use their own scratch SQLite file and talk to nothing.
SCRUBBED_ENV = (
    "DB_ENGINE", "DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD", "DATABASE_URL", "SUPERADMIN_PHONE", "SUPERADMIN_USERNAME",
    "SUPERADMIN_PASSWORD", "SUPERADMIN_EMAIL", "SUPERADMIN_NAME", "PAYMENT_MICROSERVICE_URL", "NOTIFY_URL", "REDIS_URL",
)


def superuser_password():
    password = os.environ.get("DEFAULT_SUPERUSER_PASSWORD", "").strip()
    if password:
        return password, "DEFAULT_SUPERUSER_PASSWORD"
    if PASSWORD_FILE.is_file() and PASSWORD_FILE.read_text().strip():
        return PASSWORD_FILE.read_text().strip(), str(PASSWORD_FILE)
    PASSWORD_FILE.parent.mkdir(parents=True, exist_ok=True)
    password = secrets.token_urlsafe(18)
    PASSWORD_FILE.write_text(password + "\n")
    PASSWORD_FILE.chmod(0o600)
    return password, f"{PASSWORD_FILE} (generated)"


@demo_data_command
class Command(BaseCommand):
    help = "Rebuild fixtures/basic_data.json and fixtures/demo_data.json from scratch databases."

    def add_arguments(self, parser):
        parser.add_argument("--dir", default=str(fixtures.FIXTURE_DIR), help="Where to write the two files.")
        parser.add_argument("--basic-only", action="store_true", help="Only rebuild basic_data.json.")
        parser.add_argument("--workdir", default="", help="Keep the scratch databases here instead of a temp directory.")
        parser.add_argument("--step", choices=["seed-basic"], help="Internal: run one step against the current database.")

    def handle(self, *args, **options):
        if options["step"] == "seed-basic":
            return self.seed_basic()
        out = Path(options["dir"])
        password, source = superuser_password()
        self.stdout.write(f"Default super admin password: from {source} (not printed).")
        if options["workdir"]:
            work = Path(options["workdir"])
            work.mkdir(parents=True, exist_ok=True)
            self.build(work, out, password, options["basic_only"])
        else:
            with tempfile.TemporaryDirectory(prefix="qb-fixtures-") as tmp:
                self.build(Path(tmp), out, password, options["basic_only"])

    # ------------------------------------------------------------------ orchestration

    def build(self, work, out, password, basic_only):
        basic_path, demo_path = out / fixtures.BASIC_FIXTURE.name, out / fixtures.DEMO_FIXTURE.name

        self.stdout.write(self.style.MIGRATE_HEADING("basic_data.json"))
        db = self.fresh_db(work / "basic.sqlite3")
        self.manage(db, "migrate", "-v0")
        self.manage(db, "build_fixtures", "--step=seed-basic", password=password)
        self.manage(db, *fixtures.dumpdata_args(fixtures.BASIC_EXCLUDES, work / "basic.raw.json"))
        basic = fixtures.normalize(fixtures.read(work / "basic.raw.json"))
        unexpected = sorted({r["model"] for r in basic} - fixtures.BASIC_MODELS)
        if unexpected:
            raise CommandError(f"The mandatory seed wrote non-mandatory models: {', '.join(unexpected)}")
        fixtures.write(basic_path, basic)
        self.summary(basic_path, basic)
        if basic_only:
            return

        self.stdout.write(self.style.MIGRATE_HEADING("demo_data.json"))
        db = self.fresh_db(work / "demo.sqlite3")
        self.manage(db, "migrate", "-v0")
        self.manage(db, "loaddata", str(basic_path), "-v0")
        self.manage(db, "seed_demo_data")
        self.manage(db, "seed_corporate_demo")
        self.manage(db, *fixtures.dumpdata_args(fixtures.DEMO_EXCLUDES, work / "demo.raw.json"))
        full = fixtures.normalize(fixtures.read(work / "demo.raw.json"))
        demo = fixtures.diff(full, basic)
        fixtures.write(demo_path, demo)
        self.summary(demo_path, demo)

        self.stdout.write(self.style.MIGRATE_HEADING("check: fresh database + basic + demo"))
        db = self.fresh_db(work / "check.sqlite3")
        self.manage(db, "migrate", "-v0")
        self.manage(db, "loaddata", str(basic_path), str(demo_path), "-v0")
        self.manage(db, *fixtures.dumpdata_args(fixtures.DEMO_EXCLUDES, work / "check.raw.json"))
        loaded = fixtures.normalize(fixtures.read(work / "check.raw.json"))
        expected, actual = sorted(map(fixtures.fingerprint, full)), sorted(map(fixtures.fingerprint, loaded))
        if expected != actual:
            missing, extra = len(set(expected) - set(actual)), len(set(actual) - set(expected))
            raise CommandError(f"basic + demo does not reproduce the demo database ({missing} records missing, {extra} extra).")
        self.stdout.write(self.style.SUCCESS(f"  basic + demo reproduce the demo database exactly ({len(full)} records)."))

    def fresh_db(self, path):
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        return path

    def manage(self, db, *args, password=None):
        env = {k: v for k, v in os.environ.items() if k not in SCRUBBED_ENV}
        env.update(DB_ENGINE="django.db.backends.sqlite3", DB_NAME=str(db), ENV="development", DEMO_DATA_ENABLED="true")
        env.pop("DEFAULT_SUPERUSER_PASSWORD", None)
        if password:
            env["DEFAULT_SUPERUSER_PASSWORD"] = password
        result = subprocess.run([sys.executable, str(Path(settings.BASE_DIR) / "manage.py"), *map(str, args)],
                                env=env, cwd=settings.BASE_DIR, capture_output=True, text=True)
        if result.returncode:
            raise CommandError(f"`manage.py {args[0]}` failed:\n{result.stderr[-3000:] or result.stdout[-3000:]}")
        label = " ".join(str(a) for a in args if not str(a).startswith("--output"))
        self.stdout.write(f"  ok  manage.py {label[:110]}")

    def summary(self, path, records):
        for model, count in fixtures.model_counts(records).items():
            self.stdout.write(f"    {model:<40} {count}")
        self.stdout.write(self.style.SUCCESS(f"  wrote {path} ({len(records)} records)"))

    # ------------------------------------------------------------------ child step

    def seed_basic(self):
        from django.core.management import call_command
        from io import StringIO

        from base.reference_data import ensure_default_organization, ensure_default_superuser
        from eusers.models import User

        if User.objects.exists():
            raise CommandError("seed-basic runs on an empty, freshly migrated database only.")
        call_command("go_live", stdout=StringIO())  # ledger defaults, categories, templates, banks, bill presets
        user, _ = ensure_default_superuser(os.environ.get("DEFAULT_SUPERUSER_PASSWORD", ""))
        org, _ = ensure_default_organization(user)
        self.stdout.write(f"Seeded mandatory data: super admin {user.phone_number}, organisation {org.name}.")
