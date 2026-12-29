"""
Load / refresh the Kenyan bank list (base/data/kenya_banks.json) into the Bank table.

Each entry: name, short_name, cbk_code, paybill, verified, account_reference_format,
account_length (number or [min, max]), source_urls. Banks are matched on their CBK code;
re-running updates them in place. Only verified paybills are routable for payouts.

    python manage.py load_banks
"""
import json
from pathlib import Path

from django.core.management.base import BaseCommand

from base.models import Bank

DATA = Path(__file__).resolve().parents[2] / "data" / "kenya_banks.json"


def _lengths(value):
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return value[0], value[1]
    if isinstance(value, int):
        return value, value
    return None, None


class Command(BaseCommand):
    help = "Load the Kenyan bank list with M-PESA paybills into the Bank table."

    def add_arguments(self, parser):
        parser.add_argument("--file", default=str(DATA))

    def handle(self, *args, **opts):
        rows = json.loads(Path(opts["file"]).read_text())
        created = updated = 0
        for r in rows:
            code = str(r.get("cbk_code") or "").strip()
            if not code:
                self.stdout.write(self.style.WARNING(f"  skipped {r.get('name')}: no bank code"))
                continue
            lo, hi = _lengths(r.get("account_length"))
            values = {
                "name": r["name"], "short_name": r.get("short_name") or "", "paybill_number": str(r.get("paybill") or "").strip(),
                "paybill_verified": bool(r.get("verified") and r.get("paybill")), "account_format": (r.get("account_reference_format") or "")[:120],
                "account_min_length": lo, "account_max_length": hi, "source_url": (((r.get("source_urls") or [""])[0] or "").split() or [""])[0][:300], "active": True,
            }
            _, was_created = Bank.objects.update_or_create(code=code, defaults=values)
            created, updated = created + was_created, updated + (not was_created)
        routable = Bank.objects.filter(active=True, paybill_verified=True).exclude(paybill_number="").count()
        self.stdout.write(self.style.SUCCESS(f"Banks: {created} added, {updated} updated · {routable} routable for payouts."))
