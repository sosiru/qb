"""Make sure the local demo platform super admin exists (demo environments only).

    python manage.py ensure_demo_superadmin

Creates 254700000001 "Tanzira Admin" / Demo@2026 if missing. If the account already exists its
password is left untouched; only its super admin flags are (re)asserted. Idempotent.
"""
from django.core.management.base import BaseCommand

from base.services import ensure_user_wallets
from eusers.models import User
from qb.environment import demo_data_command

PHONE = "254700000001"
PASSWORD = "Demo@2026"
NAME = "Tanzira Admin"
EMAIL = "admin@tanzira.demo"


@demo_data_command
class Command(BaseCommand):
    help = "Create (or repair) the demo platform super admin 254700000001. Demo environments only."

    def handle(self, *args, **options):
        user = User.objects.filter(phone_number=PHONE).first()
        if user is None:
            user = User.objects.create_user(
                PHONE, PASSWORD, full_name=NAME, email=EMAIL, account_type=User.AccountType.SUPERADMIN,
                is_phone_verified=True, is_staff=True, is_superuser=True,
            )
            ensure_user_wallets(user)
            self.stdout.write(self.style.SUCCESS(f"Created demo super admin {PHONE} / {PASSWORD}."))
            return
        changed = []
        for field, value in (("account_type", User.AccountType.SUPERADMIN), ("is_superuser", True), ("is_staff", True), ("is_active", True)):
            if getattr(user, field) != value:
                setattr(user, field, value)
                changed.append(field)
        if changed:
            user.save(update_fields=changed + ["updated_at"])
        self.stdout.write(self.style.SUCCESS(
            f"Demo super admin {PHONE} ({user.full_name}) present" + (f"; fixed {', '.join(changed)}." if changed else "; nothing to change.")
            + " Password left unchanged."
        ))
