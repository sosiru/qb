"""
Mandatory data every QuickBills database needs, shared by go_live, build_fixtures and the demo seed.

  * bill presets the "add payee" screen offers (KPLC, Nairobi Water, KRA ...)
  * the default super admin (DEFAULT_SUPERUSER_PHONE) and the default organisation it administers

Ledger reference data, expense categories and banks live with their own services (ensure_ledger_defaults,
seed_predefined_expense_categories, load_banks); go_live.bootstrap() runs all of them.
"""
from django.db import transaction

DEFAULT_SUPERUSER_PHONE = "254700000000"
DEFAULT_SUPERUSER_NAME = "QuickBills Admin"
DEFAULT_SUPERUSER_EMAIL = "admin@tanzira.co.ke"

DEFAULT_ORGANIZATION_NAME = "Tanzira"
DEFAULT_ORGANIZATION_SLUG = "tanzira"

PAYEE_PRESETS = [
    # label, type, paybill, till, expense category slug
    ("KPLC Prepaid Tokens", "PAYBILL", "888880", "", "electricity"),
    ("KPLC Postpaid", "PAYBILL", "888888", "", "electricity"),
    ("Nairobi City Water", "PAYBILL", "444400", "", "water"),
    ("Zuku Fibre", "PAYBILL", "320320", "", "internet"),
    ("Safaricom Home Fibre", "PAYBILL", "150501", "", "internet"),
    ("DStv Kenya", "PAYBILL", "444900", "", "tv_entertainment"),
    ("GOtv Kenya", "PAYBILL", "423655", "", "tv_entertainment"),
    ("Social Health Authority", "PAYBILL", "200222", "", "healthcare"),
    ("KRA iTax", "PAYBILL", "572572", "", "government_taxes"),
    ("Nairobi County Parking", "PAYBILL", "647647", "", "transport_parking"),
]


def seed_payee_presets():
    """Create any missing bill preset. Existing presets (possibly edited by an admin) are left alone."""
    from base.models import PayeePreset

    created = 0
    for label, kind, paybill, till, category in PAYEE_PRESETS:
        _, was_created = PayeePreset.objects.get_or_create(label=label, defaults={
            "payee_type": kind, "paybill_number": paybill, "till_number": till, "expense_category": category,
        })
        created += was_created
    return created


@transaction.atomic
def ensure_default_superuser(password):
    """Create the default super admin once (with wallets). An existing account is returned unchanged."""
    from base.services import ensure_user_wallets
    from eusers.models import User

    user = User.objects.filter(phone_number=DEFAULT_SUPERUSER_PHONE).first()
    if user is not None:
        return user, False
    if not password:
        raise ValueError("A password is required to create the default super admin.")
    user = User.objects.create_superuser(
        DEFAULT_SUPERUSER_PHONE, password, full_name=DEFAULT_SUPERUSER_NAME, email=DEFAULT_SUPERUSER_EMAIL,
        account_type=User.AccountType.SUPERADMIN, is_phone_verified=True,
    )
    ensure_user_wallets(user)
    return user, True


@transaction.atomic
def ensure_default_organization(owner):
    """The default organisation, administered by `owner`, with its (empty) wallet."""
    from base.models import Organization, OrganizationMembership
    from base.services import create_organization, ensure_organization_wallet

    org = Organization.objects.filter(slug=DEFAULT_ORGANIZATION_SLUG).first()
    if org is None:
        org = create_organization(owner, {"name": DEFAULT_ORGANIZATION_NAME, "kyc_status": Organization.KycStatus.VERIFIED})
        return org, True
    OrganizationMembership.objects.get_or_create(user=owner, organization=org, defaults={"role": OrganizationMembership.Role.ADMIN})
    ensure_organization_wallet(org)
    return org, False
