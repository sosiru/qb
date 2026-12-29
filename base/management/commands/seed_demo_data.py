"""
Fill an empty database with a realistic QuickBills demo: users of every account type,
two organizations with makers/checkers, banks and bill presets, payees and schedules,
funded wallets with real ledger postings, payment batches in every final state,
in-app notifications, report exports and integration keys.

Everything goes through the same services the API uses, so wallets, balance logs and
audit entries are consistent. Nothing is left PENDING/PROCESSING for the background
loop to dispatch, and schedules fall due in the future, so no money or SMS ever moves.

    python manage.py seed_demo_data            # refuses to run twice
    python manage.py seed_demo_data --password 'Demo@2026'

Every demo user signs in with the same password (default Demo@2026); in DEBUG the
login response includes `dev_otp`, so no SMS is needed.
"""
import random
from io import StringIO
from datetime import date, timedelta
from decimal import Decimal

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from api.models import IntegrationApiKey
from audit.models import AuditLog
from base.models import (
    Bank, Organization, OrganizationInvite, OrganizationMembership, Payee, PayeePreset,
    PaymentBatch, PaymentInstruction, PaymentSchedule,
)
from base.services import (
    SERVICE_FEE_BPS, create_organization, create_payee, create_schedule, ensure_user_wallets,
    record_transaction_event, seed_predefined_expense_categories,
)
from eusers.models import User
from ledger.models import Account
from ledger.services import (
    complete_pay_in, complete_payout, ensure_ledger_defaults, fail_transaction,
    get_or_create_organization_account, get_or_create_user_account, initiate_pay_in, initiate_payout,
)
from notifications.models import NotificationEvent, NotificationTemplate
from reports.models import ReportExport

from qb.environment import demo_data_command

A = User.AccountType
ROLE = OrganizationMembership.Role
KES = lambda amount: Decimal(str(amount)).quantize(Decimal("0.01"))  # noqa: E731

# Demo login handed to reviewers: phone + its own password (not the shared demo password).
DEMO_LOGIN = ("254710956633", "2755", "Stephen Osiru")

USERS = [
    # phone, name, email, account type
    ("254700000001", "Tanzira Admin", "admin@tanzira.demo", A.SUPERADMIN),
    ("254711000001", "Wanjiru Kamau", "wanjiru@kilimaniheights.demo", A.CORPORATE),
    ("254711000002", "Brian Otieno", "brian@kilimaniheights.demo", A.CORPORATE),
    ("254711000003", "Faith Mwangi", "faith@kilimaniheights.demo", A.CORPORATE),
    ("254711000004", "Samuel Kiprop", "samuel@kilimaniheights.demo", A.CORPORATE),
    ("254722000001", "Peter Njoroge", "peter@savannahlogistics.demo", A.CORPORATE),
    ("254722000002", "Mercy Wambui", "mercy@savannahlogistics.demo", A.CORPORATE),
    ("254733000001", "Amina Hassan", "amina.hassan@mail.demo", A.INDIVIDUAL),
    ("254733000002", "Kevin Ouma", "kevin.ouma@mail.demo", A.INDIVIDUAL),
    ("254733000003", "Grace Achieng", "grace.achieng@mail.demo", A.INDIVIDUAL),
    ("254744000001", "Lipa Partners Support", "support@lipapartners.demo", A.SERVICE_PROVIDER),
]

BANKS = [
    ("KCB Bank Kenya", "01"), ("Standard Chartered Kenya", "02"), ("Absa Bank Kenya", "03"), ("NCBA Bank", "07"),
    ("Co-operative Bank of Kenya", "11"), ("Stanbic Bank Kenya", "31"), ("I&M Bank", "57"), ("Diamond Trust Bank", "63"),
    ("Equity Bank Kenya", "68"), ("Family Bank", "70"),
]

PRESETS = [
    # label, type, paybill, till, category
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

STAFF = [
    ("Joseph Mutua", "254712345601"), ("Lucy Wairimu", "254712345602"), ("Daniel Kiplagat", "254712345603"),
    ("Esther Nyambura", "254712345604"), ("Collins Omondi", "254712345605"), ("Ann Chebet", "254712345606"),
]


def days_ago(n, hour=10):
    return (timezone.now() - timedelta(days=n)).replace(hour=hour, minute=random.randint(0, 59), second=0, microsecond=0)


def receipt():
    return "S" + "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ0123456789") for _ in range(9))


def fee(amount):
    return KES(Decimal(amount) * SERVICE_FEE_BPS / 10000)


@demo_data_command
class Command(BaseCommand):
    help = "Seed a complete QuickBills demo dataset (users, organizations, wallets, payees, batches, notifications)."

    def add_arguments(self, parser):
        parser.add_argument("--password", default="Demo@2026", help="Password for every demo user.")
        parser.add_argument("--seed", type=int, default=2026, help="Random seed, for repeatable references.")

    def handle(self, *args, **options):
        if User.objects.filter(phone_number=USERS[0][0]).exists():
            raise CommandError("Demo data is already present (user 254700000001 exists). Use a fresh database to reseed.")
        random.seed(options["seed"])
        with transaction.atomic():
            self.seed(options["password"])
        self.report(options["password"])

    # ------------------------------------------------------------------ seed

    def seed(self, password):
        ensure_ledger_defaults()
        seed_predefined_expense_categories()
        # The verified bank directory (codes, paybills, routing) — same data go-live loads.
        call_command("load_banks", stdout=StringIO())
        for name, code in BANKS:  # fallback if the directory file is missing a bank used below
            Bank.objects.get_or_create(code=code, defaults={"name": name})
        for label, kind, paybill, till, category in PRESETS:
            PayeePreset.objects.get_or_create(label=label, defaults={
                "payee_type": kind, "paybill_number": paybill, "till_number": till, "expense_category": category,
            })

        users = {}
        for i, (phone, name, email, kind) in enumerate(USERS):
            extra = {"is_staff": True, "is_superuser": True} if kind == A.SUPERADMIN else {}
            user = User.objects.create_user(
                phone, password, full_name=name, email=email, account_type=kind, is_phone_verified=True,
                mpesa_withdrawal_phone=phone if kind == A.INDIVIDUAL else "", **extra,
            )
            ensure_user_wallets(user)
            User.objects.filter(pk=user.pk).update(date_joined=days_ago(90 - i * 3), created_at=days_ago(90 - i * 3))
            users[phone] = user

        # The shared demo login (own password): platform super admin who is also admin of Kilimani Heights,
        # so it can switch across every organisation and individual account.
        demo = User.objects.create_user(DEMO_LOGIN[0], DEMO_LOGIN[1], full_name=DEMO_LOGIN[2], email="stephen@quickbills.demo",
                                        account_type=A.SUPERADMIN, is_phone_verified=True, is_staff=True, is_superuser=True)
        ensure_user_wallets(demo)

        kilimani = self.organization(users["254711000001"], "Kilimani Heights Management", "PVT-2019-KH8812", "VERIFIED", [
            (users["254711000002"], ROLE.MAKER), (users["254711000003"], ROLE.CHECKER), (users["254711000004"], ROLE.VIEWER),
            (demo, ROLE.ADMIN),
        ])
        savannah = self.organization(users["254722000001"], "Savannah Logistics Ltd", "PVT-2021-SL4410", "PENDING", [
            (users["254722000002"], ROLE.MAKER),
        ])
        OrganizationInvite.objects.create(
            organization=savannah, invited_by=users["254722000001"], email="finance@savannahlogistics.demo",
            role=ROLE.CHECKER, token="demo-invite-" + "".join(random.choice("abcdef0123456789") for _ in range(32)),
            expires_at=timezone.now() + timedelta(days=7),
        )

        # Funded wallets: M-Pesa top-ups posted through the ledger.
        self.top_up(get_or_create_organization_account(kilimani), [850_000, 420_000, 610_000], "Paybill top-up")
        self.top_up(get_or_create_organization_account(savannah), [300_000, 150_000], "Bank transfer top-up")
        for phone, amounts in (("254733000001", [25_000, 18_000]), ("254733000002", [12_000]), ("254733000003", [40_000, 9_500])):
            self.top_up(get_or_create_user_account(users[phone]), amounts, "M-Pesa top-up")

        # Organization payees: staff on M-Pesa, suppliers on bank and till, utilities on paybill.
        maker = users["254711000002"]
        k_staff = [self.payee(maker, kilimani, "MOBILE", name, phone_number=phone, expense_category="professional_business_services")
                   for name, phone in STAFF[:5]]
        k_suppliers = [
            self.payee(maker, kilimani, "BANK", "Mjengo Hardware Supplies", bank_name="Equity Bank Kenya", bank_code="68",
                       account_number="0180291934455", account_reference="INV-2291", expense_category="rent_property"),
            self.payee(maker, kilimani, "TILL", "Usafi Cleaning Services", till_number="5539127", expense_category="waste_management"),
            self.payee(maker, kilimani, "BANK", "Ulinzi Security Group", bank_name="KCB Bank Kenya", bank_code="01",
                       account_number="1102938475", account_reference="SEC-DEC", expense_category="security_services"),
        ]
        k_bills = [
            self.payee(maker, kilimani, "PAYBILL", "Block A common-area power", paybill_number="888888", account_reference="37192845001", expense_category="electricity"),
            self.payee(maker, kilimani, "PAYBILL", "Block A water", paybill_number="444400", account_reference="NCW-0045512", expense_category="water"),
        ]
        s_staff = [self.payee(users["254722000002"], savannah, "MOBILE", name, phone_number=phone, expense_category="transport_parking")
                   for name, phone in STAFF[3:]]

        for p, amount, day in ((k_bills[0], 18_500, 5), (k_bills[1], 9_200, 8), (k_suppliers[2], 145_000, 28)):
            self.schedule(maker, p, amount, day, requires_approval=True)

        checker = users["254711000003"]
        self.batch(kilimani, maker, checker, "CORPORATE_UPLOAD", "SUCCEEDED", "October staff wages", 52,
                   [(p, a) for p, a in zip(k_staff, [32_000, 28_500, 41_000, 26_000, 30_500])], file_name="october-wages.csv")
        self.batch(kilimani, maker, checker, "CORPORATE_UPLOAD", "SUCCEEDED", "November staff wages", 22,
                   [(p, a) for p, a in zip(k_staff, [32_000, 28_500, 41_000, 26_000, 31_200])], file_name="november-wages.csv")
        self.batch(kilimani, maker, checker, "CORPORATE_UPLOAD", "PARTIAL", "Supplier payments — November", 15,
                   [(k_suppliers[0], 86_400), (k_suppliers[1], 24_000), (k_suppliers[2], 145_000)], failed={1: "Till number is not registered for this merchant."})
        self.batch(kilimani, maker, checker, "CORPORATE_UPLOAD", "REJECTED", "Duplicate wages upload", 20,
                   [(p, 30_000) for p in k_staff[:3]], reason="Duplicate of the November wages batch.")
        self.batch(kilimani, maker, None, "CORPORATE_UPLOAD", "PENDING_APPROVAL", "December staff wages", 1,
                   [(p, a) for p, a in zip(k_staff, [32_000, 28_500, 41_000, 26_000, 31_200])], file_name="december-wages.csv")
        self.batch(kilimani, maker, None, "CORPORATE_UPLOAD", "DRAFT", "Utilities — December", 0,
                   [(k_bills[0], 18_500), (k_bills[1], 9_200)])
        self.batch(savannah, users["254722000002"], users["254722000001"], "CORPORATE_UPLOAD", "SUCCEEDED", "Driver allowances — week 47", 26,
                   [(p, a) for p, a in zip(s_staff, [6_500, 7_200, 5_800])])
        self.batch(savannah, users["254722000002"], users["254722000001"], "CORPORATE_UPLOAD", "FAILED", "Driver allowances — week 48", 19,
                   [(p, a) for p, a in zip(s_staff, [6_500, 7_200, 5_800])], failed={0: "Insufficient wallet balance.", 1: "Insufficient wallet balance.", 2: "Insufficient wallet balance."})

        # Individuals: household bills, a monthly batch, and a failed ad-hoc payment.
        amina, kevin, grace = users["254733000001"], users["254733000002"], users["254733000003"]
        a_power = self.payee(amina, None, "PAYBILL", "Home electricity", paybill_number="888880", account_reference="54301928374")
        a_net = self.payee(amina, None, "PAYBILL", "Home internet", paybill_number="320320", account_reference="ZK-771203")
        a_rent = self.payee(amina, None, "BANK", "Landlord — Mrs. Nduta", bank_name="Co-operative Bank of Kenya", bank_code="11",
                            account_number="01129384756600", account_reference="HSE-B4", expense_category="rent_property")
        k_tv = self.payee(kevin, None, "PAYBILL", "DStv Compact", paybill_number="444900", account_reference="7023341129")
        k_shop = self.payee(kevin, None, "TILL", "Mama Mboga Kiosk", till_number="8812345")
        g_school = self.payee(grace, None, "PAYBILL", "Brookside Academy fees", paybill_number="522522", account_reference="ADM-4471", expense_category="education")
        g_sha = self.payee(grace, None, "PAYBILL", "SHA contribution", paybill_number="200222", account_reference="ID-29384756", expense_category="healthcare")

        for owner, p, amount, day in ((amina, a_power, 2_500, 3), (amina, a_net, 2_999, 10), (amina, a_rent, 18_000, 1),
                                      (kevin, k_tv, 2_700, 15), (grace, g_school, 35_000, 5), (grace, g_sha, 1_500, 9)):
            self.schedule(owner, p, amount, day)

        self.batch(None, amina, amina, "INDIVIDUAL_MONTHLY", "SUCCEEDED", "November bills", 18, [(a_power, 2_500), (a_net, 2_999), (a_rent, 18_000)], owner=amina)
        self.batch(None, grace, grace, "INDIVIDUAL_MONTHLY", "SUCCEEDED", "November school fees", 14, [(g_school, 35_000), (g_sha, 1_500)], owner=grace)
        self.batch(None, kevin, kevin, "INDIVIDUAL_ADHOC", "SUCCEEDED", "Groceries", 6, [(k_shop, 1_850)], owner=kevin, payment_mode="STK")
        self.batch(None, kevin, kevin, "INDIVIDUAL_ADHOC", "FAILED", "DStv renewal", 3, [(k_tv, 2_700)], owner=kevin,
                   failed={0: "Customer cancelled the M-Pesa prompt."}, payment_mode="STK")

        self.notifications(users)
        self.reports(users, kilimani)
        for org, owner in ((kilimani, users["254711000001"]), (savannah, users["254722000001"])):
            IntegrationApiKey.issue(owner, f"{org.name} ERP sync", organization=org, created_by=owner, scopes=["payees:read", "batches:write"])
        for phone in ("254711000001", "254711000002", "254733000001", "254733000002"):
            AuditLog.objects.create(actor=users[phone], action="auth.login.succeeded", target_type="user", target_id=users[phone].id,
                                    metadata={"phone_number": phone, "ip_address": random.choice(["41.90.64.12", "105.163.2.77", "197.248.15.3"])})

    # --------------------------------------------------------------- helpers

    def organization(self, owner, name, registration, kyc, members):
        org = create_organization(owner, {"name": name, "registration_number": registration, "kyc_status": kyc})
        for user, role in members:
            OrganizationMembership.objects.create(user=user, organization=org, role=role)
        return org

    def payee(self, user, org, kind, label, **fields):
        payload = {"payee_type": kind, "label": label, **fields}
        if org:
            payload["organization_id"] = str(org.id)
        return create_payee(user, payload)

    def schedule(self, user, payee, amount, day, requires_approval=False):
        today = date.today()
        month = today.replace(day=1) + timedelta(days=32)  # always next month: nothing falls due during the demo
        create_schedule(user, {
            "payee_id": str(payee.id), "amount_minor": KES(amount), "day_of_month": day,
            "next_due_date": month.replace(day=min(day, 28)).isoformat(), "requires_approval": requires_approval,
        })

    def top_up(self, account, amounts, description):
        for amount in amounts:
            tx = initiate_pay_in(account, amount_minor=KES(amount), description=description)
            complete_pay_in(tx, receipt=receipt(), response_payload={"ResultCode": 0, "ResultDesc": "Success (demo)"})

    def batch(self, org, maker, approver, kind, status, description, age_days, lines, *, failed=None, reason="",
              file_name="", owner=None, payment_mode="WALLET"):
        failed = failed or {}
        created = days_ago(age_days, hour=9)
        batch = PaymentBatch.objects.create(
            batch_kind=kind, status=status, payment_mode=payment_mode, organization=org, user=owner,
            scheduled_for=created.date(), description=description, source_file_name=file_name, submitted_by=maker,
            submitted_at=created if status != "DRAFT" else None,
            approved_by=approver if status in {"SUCCEEDED", "PARTIAL", "FAILED"} else None,
            approved_at=created + timedelta(hours=2) if status in {"SUCCEEDED", "PARTIAL", "FAILED"} else None,
            processed_at=created + timedelta(hours=2, minutes=3) if status in {"SUCCEEDED", "PARTIAL", "FAILED"} else None,
            metadata={"rejection_reason": reason} if reason else {},
        )
        settled = status in {"SUCCEEDED", "PARTIAL", "FAILED"}
        wallet = None
        if settled and payment_mode == "WALLET":
            wallet = get_or_create_organization_account(org) if org else get_or_create_user_account(owner)
        for i, (payee, amount) in enumerate(lines):
            line_status = ("FAILED" if i in failed else "SUCCEEDED") if settled else "PENDING"
            instruction = PaymentInstruction.objects.create(
                batch=batch, payee=payee, recipient_name=payee.label, recipient_type=payee.payee_type,
                destination={k: v for k, v in {
                    "phone_number": payee.phone_number, "paybill_number": payee.paybill_number, "till_number": payee.till_number,
                    "bank_code": payee.bank_code, "account_number": payee.account_number, "account_reference": payee.account_reference,
                }.items() if v},
                amount_minor=KES(amount), fee_amount_minor=fee(amount), category=payee.expense_category, status=line_status,
                failure_reason=failed.get(i, ""), external_reference=receipt() if line_status == "SUCCEEDED" else "",
                microservice_response={"status": line_status} if settled else {},
            )
            if wallet:
                tx = initiate_payout(wallet, amount_minor=KES(amount) + fee(amount), description=f"{description} — {payee.label}",
                                     metadata={"instruction_id": str(instruction.id)})
                if line_status == "SUCCEEDED":
                    complete_payout(tx, receipt=instruction.external_reference)
                else:
                    fail_transaction(tx, reason=failed[i])
        batch.recalculate_totals()
        PaymentBatch.objects.filter(pk=batch.pk).update(created_at=created)
        PaymentInstruction.objects.filter(batch=batch).update(created_at=created)
        events = [] if status == "DRAFT" else [("batch.submitted", maker, "PENDING_APPROVAL")]
        if status == "REJECTED":
            events.append(("batch.rejected", approver, "REJECTED"))
        if settled:
            events += [("batch.approved", approver, "APPROVED"), ("batch.settled", approver, status)]
        for event, actor, to_status in events:
            record_transaction_event("payment_batch", batch.id, event, actor=actor, to_status=to_status,
                                     payload={"description": description, "reason": reason} if reason else {"description": description})
        return batch

    def notifications(self, users):
        templates = {(t.event_type, t.channel): t for t in NotificationTemplate.objects.all()}
        entries = [
            ("254711000003", "APPROVAL_REQUEST", "Brian Otieno submitted “December staff wages” (KES 158,700) for your approval.", 1, False),
            ("254711000001", "BATCH_APPROVED", "“November staff wages” was approved and paid to 5 recipients.", 22, True),
            ("254711000001", "PAYMENT_FAILURE", "1 of 3 supplier payments failed: Usafi Cleaning Services.", 15, False),
            ("254711000002", "BATCH_REJECTED", "Faith Mwangi rejected “Duplicate wages upload”.", 20, True),
            ("254722000001", "PAYMENT_FAILURE", "“Driver allowances — week 48” failed: insufficient wallet balance.", 19, False),
            ("254722000001", "WALLET_LOW", "Savannah Logistics wallet is below KES 50,000.", 18, True),
            ("254733000001", "PAYMENT_SUCCESS", "Home electricity — KES 2,500 paid. Token sent by SMS.", 18, True),
            ("254733000001", "T_MINUS_3", "Landlord — Mrs. Nduta (KES 18,000) is due in 3 days.", 2, False),
            ("254733000002", "PAYMENT_FAILURE", "DStv renewal failed: the M-Pesa prompt was cancelled.", 3, False),
            ("254733000003", "WALLET_TOPUP_COMPLETED", "KES 9,500 added to your wallet.", 12, True),
            ("254733000003", "PRODUCT_UPDATE", "You can now pay school fees on a schedule.", 30, True),
        ]
        for phone, event, message, age, read in entries:
            sent = days_ago(age, hour=8)
            n = NotificationEvent.objects.create(
                user=users[phone], template=templates.get((event, "IN_APP")), channel="IN_APP", event_type=event,
                status="SENT", scheduled_for=sent, sent_at=sent, read_at=sent + timedelta(hours=3) if read else None,
                recipients=[phone], context={"message": message},
            )
            NotificationEvent.objects.filter(pk=n.pk).update(created_at=sent)

    def reports(self, users, org):
        for user, organization, kind, fmt, age in ((users["254711000001"], org, "TRANSACTION_HISTORY", "XLSX", 10),
                                                   (users["254711000003"], org, "WALLET_STATEMENT", "PDF", 4),
                                                   (users["254733000001"], None, "WALLET_STATEMENT", "CSV", 7)):
            export = ReportExport.objects.create(requested_by=user, organization=organization, export_type=kind, file_format=fmt,
                                                 filters={"from": (date.today() - timedelta(days=30)).isoformat(), "to": date.today().isoformat()})
            export.mark_generated(f"{kind.lower()}-{date.today():%Y%m%d}.{fmt.lower()}")
            ReportExport.objects.filter(pk=export.pk).update(created_at=days_ago(age))

    def report(self, password):
        counts = {
            "users": User.objects.count(), "organizations": Organization.objects.count(), "payees": Payee.objects.count(),
            "schedules": PaymentSchedule.objects.count(), "batches": PaymentBatch.objects.count(),
            "instructions": PaymentInstruction.objects.count(), "wallets": Account.objects.count(),
            "notifications": NotificationEvent.objects.count(),
        }
        self.stdout.write(self.style.SUCCESS("QuickBills demo data created: " + ", ".join(f"{v} {k}" for k, v in counts.items())))
        self.stdout.write(f"Demo login: {DEMO_LOGIN[0]} / {DEMO_LOGIN[1]} ({DEMO_LOGIN[2]}, admin of Kilimani Heights).")
        self.stdout.write(f"Or sign in with any of these phone numbers and the password {password!r} (OTP is returned as dev_otp in DEBUG):")
        for phone, name, _, kind in USERS:
            self.stdout.write(f"  {phone}  {name:<24} {kind}")
