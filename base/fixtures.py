"""
The two canonical QuickBills fixture files and the rules they are built with (see `manage.py build_fixtures`).

  fixtures/basic_data.json  mandatory data only: ledger reference data, expense categories, notification
                            templates, the bank directory, bill presets, the default super admin and the default
                            organisation (with their empty wallets)
  fixtures/demo_data.json   the demo dataset: only the records that are new or changed relative to basic_data

Load into a freshly migrated database, basic first:

    python manage.py migrate
    python manage.py loaddata fixtures/basic_data.json
    python manage.py loaddata fixtures/demo_data.json      # development/stage only (or: load_demo_fixtures)

Both files come from `dumpdata --natural-foreign` with the excludes below. Expense categories and notification
templates are created by migrations with random ids, so their records carry no pk and are matched by natural key
(slug / code) on load; foreign keys to them, and to users, are written as natural keys too.
"""
import json
from pathlib import Path

from django.conf import settings

FIXTURE_DIR = Path(settings.BASE_DIR) / "fixtures"
BASIC_FIXTURE = FIXTURE_DIR / "basic_data.json"
DEMO_FIXTURE = FIXTURE_DIR / "demo_data.json"

# The dumpdata command shape the fixtures are built with.
DUMP_EXCLUDES = ["admin", "contenttypes", "auth.permission", "sessions"]
# Throwaway, per-request or secret tables: never in any fixture.
RUNTIME_EXCLUDES = [
    "eusers.accesstoken", "eusers.loginotp", "base.idempotencyrecord", "base.circuitbreakerstate", "base.outboxevent",
    "activity.activitylog", "ledger.paymentrequest",
]
# Activity that belongs to demo data, never to the mandatory set.
BASIC_EXCLUDES = RUNTIME_EXCLUDES + [
    "audit.auditlog", "api.integrationapikey", "notifications.notificationevent", "reports.reportexport",
    "base.organizationinvite", "base.transactionevent",
]
DEMO_EXCLUDES = RUNTIME_EXCLUDES

# Everything basic_data may contain. build_fixtures fails if the mandatory seed writes anything else.
BASIC_MODELS = {
    "eusers.user", "base.organization", "base.organizationmembership", "base.bank", "base.expensecategory",
    "base.payeepreset", "notifications.notificationtemplate", "ledger.state", "ledger.accountfieldtype",
    "ledger.paymentmethod", "ledger.transactiontype", "ledger.balanceentrytype", "ledger.executionprofile",
    "ledger.ruleprofile", "ledger.ruleprofilecommand", "ledger.entrytype", "ledger.account",
}
# Rows migrations create with random ids: written without pk, matched on load by natural key.
NATURAL_KEY_MODELS = {"base.expensecategory", "notifications.notificationtemplate"}
# Values that are runtime noise rather than data.
SCRUBBED_FIELDS = {
    "eusers.user": {"last_login": None},
    "api.integrationapikey": {"last_used_at": None},  # keys are stored as sha256 hashes only; the raw keys are gone
}
TIMESTAMP_FIELDS = ("created_at", "updated_at")


def dumpdata_args(excludes, output):
    """`manage.py dumpdata ...` arguments: the user-facing command shape plus the extra excludes."""
    args = ["dumpdata"] + [f"--exclude={label}" for label in DUMP_EXCLUDES + list(excludes)]
    return args + ["--natural-foreign", "--indent=2", f"--output={output}"]


def read(path):
    return json.loads(Path(path).read_text())


def write(path, records):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n")


def normalize(records):
    """Drop pks of natural-key rows and scrub runtime values, in place-safe copies."""
    out = []
    for record in records:
        label = record["model"].lower()
        record = {**record, "fields": dict(record["fields"])}
        if label in NATURAL_KEY_MODELS:
            record.pop("pk", None)
        for field, value in SCRUBBED_FIELDS.get(label, {}).items():
            if field in record["fields"]:
                record["fields"][field] = value
        out.append(record)
    return out


def fingerprint(record):
    """Identity + content of a record, ignoring created/updated timestamps."""
    fields = {k: v for k, v in record["fields"].items() if k not in TIMESTAMP_FIELDS}
    return json.dumps({"model": record["model"].lower(), "pk": record.get("pk"), "fields": fields}, sort_keys=True)


def diff(records, basic):
    """Records that are new or changed relative to `basic` (a timestamp-only change is not a change)."""
    known = {fingerprint(r) for r in basic}
    return [r for r in records if fingerprint(r) not in known]


def model_counts(records):
    counts = {}
    for record in records:
        counts[record["model"]] = counts.get(record["model"], 0) + 1
    return dict(sorted(counts.items()))
