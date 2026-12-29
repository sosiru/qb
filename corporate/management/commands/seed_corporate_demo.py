"""Corporate demo data for "Kilimani Heights Management" (runs after seed_demo_data / load_demo_fixtures).

    python manage.py seed_corporate_demo

Adds departments with budgets (one over, some near), assigns the org payees to departments, two
approval policies, two scheduled reports, reconciliation exceptions, a pending batch that needs a
second approver, and six months of pay-ins/payouts (org + Stephen's personal workspace) posted through
the ledger so dashboards and reports have real history. Amounts are true minor units (KES x 100).

Idempotent: every section checks for its own rows, so running it twice changes nothing.
"""
import random
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from base.models import Organization, OrganizationMembership, Payee, PaymentBatch, PaymentInstruction, PaymentSchedule, ReconciliationException
from base.services import SERVICE_FEE_BPS, create_payee, create_schedule, ensure_user_wallets, record_transaction_event
from corporate.models import ApprovalPolicy, BatchApproval, Department, PayeeDepartment, ScheduledReport
from corporate.services import compute_next_run
from eusers.models import User
from ledger.models import Transaction as LedgerTransaction
from ledger.services import (
    complete_pay_in, complete_payout, ensure_ledger_defaults, fail_transaction,
    get_or_create_organization_account, get_or_create_user_account, initiate_pay_in, initiate_payout,
)
from qb.environment import demo_data_command

SEED_TAG = "corporate_demo"
ORG_NAME = "Kilimani Heights Management"
DEMO_PHONE = "254710956633"


def kes(amount):
    """KES -> minor units."""
    return (Decimal(str(amount)) * 100).quantize(Decimal("0.01"))


def fee_for(amount_minor):
    return (Decimal(amount_minor) * SERVICE_FEE_BPS / 10000).quantize(Decimal("0.01"))


def receipt():
    return "S" + "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ0123456789") for _ in range(9))


def at(day, hour=10):
    now = timezone.localtime()
    return now.replace(year=day.year, month=day.month, day=day.day, hour=hour, minute=random.randint(0, 59), second=0, microsecond=0)


def months_back(n):
    today = timezone.localdate().replace(day=1)
    index = today.month - 1 - n
    return today.replace(year=today.year + index // 12, month=index % 12 + 1)


# name, code, budget KES, alert %, payee labels
DEPARTMENTS = [
    ("Staff & Payroll", "PAY", 210_000, 80, ["Joseph Mutua", "Lucy Wairimu", "Daniel Kiplagat", "Esther Nyambura", "Collins Omondi"]),
    ("Security", "SEC", 150_000, 85, ["Ulinzi Security Group"]),
    ("Maintenance & Supplies", "MNT", 60_000, 80, ["Mjengo Hardware Supplies"]),
    ("Utilities", "UTL", 40_000, 80, ["Block A common-area power", "Block A water"]),
    ("Cleaning & Waste", "CLN", 30_000, 75, ["Usafi Cleaning Services"]),
]

WAGES = {"Joseph Mutua": 32_000, "Lucy Wairimu": 28_500, "Daniel Kiplagat": 41_000, "Esther Nyambura": 26_000, "Collins Omondi": 30_500}


@demo_data_command
class Command(BaseCommand):
    help = "Seed departments, budgets, approval policies, scheduled reports, reconciliation exceptions and 6 months of history."

    def add_arguments(self, parser):
        parser.add_argument("--seed", type=int, default=2027)

    def handle(self, *args, **options):
        random.seed(options["seed"])
        org = Organization.objects.filter(name=ORG_NAME).first()
        if not org:
            raise CommandError(f'Organisation "{ORG_NAME}" not found. Run seed_demo_data (or load_demo_fixtures) first.')
        demo = User.objects.filter(phone_number=DEMO_PHONE).first()
        if not demo:
            raise CommandError(f"Demo user {DEMO_PHONE} not found. Run seed_demo_data first.")
        members = {m.role: m.user for m in OrganizationMembership.objects.select_related("user").filter(organization=org, is_active=True).order_by("created_at")}
        self.maker = members.get("MAKER") or demo
        self.checker = members.get("CHECKER") or demo
        self.org, self.demo = org, demo
        ensure_ledger_defaults()
        with transaction.atomic():
            departments = self.departments()
            self.policies()
            self.scheduled_reports()
            self.reconciliation()
        with transaction.atomic():
            history = self.history(departments)
            personal = self.personal()
            pending = self.pending_two_step()
            self.org_schedules()
            self.personal_current_month()
        self.stdout.write(self.style.SUCCESS(
            f"Corporate demo ready for {org.name}: {Department.objects.filter(organization=org).count()} departments, "
            f"{ApprovalPolicy.objects.filter(organization=org).count()} approval policies, "
            f"{ScheduledReport.objects.filter(organization=org).count()} scheduled reports, "
            f"{ReconciliationException.objects.filter(details__organization_id=str(org.id)).count()} reconciliation exceptions; "
            f"history {'added' if history else 'already present'}, personal workspace {'added' if personal else 'already present'}, "
            f"two-step approval batch {'added' if pending else 'already present'}."
        ))

    # ------------------------------------------------------------------ setup

    def departments(self):
        result = {}
        for name, code, budget, alert, labels in DEPARTMENTS:
            dept, _ = Department.objects.get_or_create(
                organization=self.org, name=name,
                defaults={"code": code, "monthly_budget_minor": kes(budget), "alert_threshold_pct": alert},
            )
            result[name] = dept
            for payee in Payee.objects.filter(organization=self.org, label__in=labels):
                PayeeDepartment.objects.get_or_create(payee=payee, defaults={"department": dept})
        return result

    def policies(self):
        for name, low, high, required in (("Large payouts", 100_000, 499_999.99, 2), ("Very large payouts", 500_000, None, 3)):
            ApprovalPolicy.objects.get_or_create(
                organization=self.org, name=name,
                defaults={"min_amount_minor": kes(low), "max_amount_minor": kes(high) if high else None, "required_approvals": required},
            )

    def scheduled_reports(self):
        for name, rtype, fmt, freq, recipients in (
            ("Monthly statement", "statement", "PDF", "MONTHLY", ["stephen@quickbills.demo", "finance@kilimaniheights.demo"]),
            ("Weekly spend by department", "by_department", "CSV", "WEEKLY", ["stephen@quickbills.demo"]),
        ):
            ScheduledReport.objects.get_or_create(
                organization=self.org, name=name,
                defaults={"owner": self.demo, "report_type": rtype, "file_format": fmt, "frequency": freq,
                          "recipients": recipients, "next_run_at": compute_next_run(freq)},
            )

    def reconciliation(self):
        org_id = str(self.org.id)
        rows = [
            ("MPESA_C2B", "SKL4D8Q2TZ", "TRX-KH-TOPUP-0912", 250_000, 245_000, "OPEN",
             {"organization_id": org_id, "reason": "Paybill top-up settled KES 5,000 short of the amount on the bank slip."}, 6),
            ("PAYOUT_CALLBACK", "SKM2P0X7RA", "TRX-KH-PAY-1187", 26_000, None, "INVESTIGATING",
             {"organization_id": org_id, "reason": "Payout to Esther Nyambura has no provider callback after 48 hours."}, 4),
            ("BANK_STATEMENT", "EQ-STMT-20261130-44", "", None, 86_400, "OPEN",
             {"organization_id": org_id, "reason": "Bank credit of KES 86,400 has no matching QuickBills payout."}, 9),
            ("MPESA_C2B", "SKJ9H1W3LC", "TRX-KH-TOPUP-0841", 120_000, 120_000, "RESOLVED",
             {"organization_id": org_id, "reason": "Duplicate callback received for one top-up.",
              "resolution": {"note": "Duplicate callback ignored; wallet credited once.", "resolved_by_name": self.demo.full_name,
                             "resolved_at": (timezone.now() - timedelta(days=20)).isoformat()}}, 21),
            ("MPESA_C2B", "SKP3T6V8NE", "TRX-SO-TOPUP-0233", 5_000, 4_500, "OPEN",
             {"user_id": str(self.demo.id), "reason": "Personal top-up credited KES 500 less than requested."}, 2),
        ]
        for source, ref, internal, expected, actual, status, details, age in rows:
            item, created = ReconciliationException.objects.get_or_create(
                source=source, reference=ref,
                defaults={"internal_reference": internal, "expected_amount_minor": kes(expected) if expected is not None else None,
                          "actual_amount_minor": kes(actual) if actual is not None else None, "status": status, "details": details},
            )
            if created:
                ReconciliationException.objects.filter(pk=item.pk).update(created_at=timezone.now() - timedelta(days=age))

    # ------------------------------------------------------------------ money movement

    def top_up(self, account, amount_minor, when, description):
        tx = initiate_pay_in(account, amount_minor=amount_minor, description=description, metadata={"seed": SEED_TAG})
        complete_pay_in(tx, receipt=receipt(), response_payload={"ResultCode": 0, "ResultDesc": "Success (demo)"})
        LedgerTransaction.objects.filter(pk=tx.pk).update(created_at=when, processed_at=when)

    def payout_batch(self, *, org=None, owner=None, maker, approver, kind, description, when, lines, failed=None, status=None):
        """A settled batch: SUCCEEDED/PARTIAL/FAILED from its lines, posted through the wallet ledger."""
        failed = failed or {}
        if status is None:
            status = "SUCCEEDED" if not failed else ("FAILED" if len(failed) == len(lines) else "PARTIAL")
        batch = PaymentBatch.objects.create(
            batch_kind=kind, status=status, payment_mode="WALLET", organization=org, user=owner, scheduled_for=when.date(),
            description=description, source_file_name=f"{description.lower().replace(' ', '-').replace('—', '')}.csv" if org else "",
            submitted_by=maker, submitted_at=when, approved_by=approver, approved_at=when + timedelta(hours=2),
            processed_at=when + timedelta(hours=2, minutes=random.randint(1, 9)), metadata={"seed": SEED_TAG},
        )
        wallet = get_or_create_organization_account(org) if org else get_or_create_user_account(owner)
        tx_ids = []
        for i, (payee, amount_minor) in enumerate(lines):
            line_failed = i in failed
            instruction = PaymentInstruction.objects.create(
                batch=batch, payee=payee, recipient_name=payee.label, recipient_type=payee.payee_type,
                destination={k: v for k, v in {
                    "phone_number": payee.phone_number, "paybill_number": payee.paybill_number, "till_number": payee.till_number,
                    "bank_code": payee.bank_code, "account_number": payee.account_number, "account_reference": payee.account_reference,
                }.items() if v},
                amount_minor=amount_minor, fee_amount_minor=fee_for(amount_minor), category=payee.expense_category,
                status="FAILED" if line_failed else "SUCCEEDED", failure_reason=failed.get(i, ""),
                external_reference="" if line_failed else receipt(), microservice_response={"status": "demo"},
            )
            tx = initiate_payout(wallet, amount_minor=amount_minor + fee_for(amount_minor), description=f"{description} — {payee.label}",
                                 metadata={"instruction_id": str(instruction.id), "seed": SEED_TAG})
            if line_failed:
                fail_transaction(tx, reason=failed[i])
            else:
                complete_payout(tx, receipt=instruction.external_reference)
            tx_ids.append(tx.pk)
        batch.recalculate_totals()
        PaymentBatch.objects.filter(pk=batch.pk).update(
            created_at=when, fee_amount_minor=sum((fee_for(a) for _, a in lines), Decimal("0"))
        )
        PaymentInstruction.objects.filter(batch=batch).update(created_at=when)
        LedgerTransaction.objects.filter(pk__in=tx_ids).update(created_at=when + timedelta(hours=2), processed_at=when + timedelta(hours=2))
        for event, actor, to_status in (("batch.submitted", maker, "PENDING_APPROVAL"), ("batch.approved", approver, "APPROVED"), ("batch.settled", approver, status)):
            record_transaction_event("payment_batch", batch.id, event, actor=actor, to_status=to_status, payload={"description": description})
        return batch

    def history(self, departments):
        if PaymentBatch.objects.filter(organization=self.org, metadata__seed=SEED_TAG).exists():
            return False
        payees = {p.label: p for p in Payee.objects.filter(organization=self.org)}
        account = get_or_create_organization_account(self.org)
        admin = User.objects.filter(organization_memberships__organization=self.org, organization_memberships__role="ADMIN").exclude(pk=self.demo.pk).first() or self.demo
        today = timezone.localdate()
        for n in range(5, -1, -1):
            first = months_back(n)
            # Funding first: two or three top-ups a month, a little above that month's spend.
            for day, amount in ((1, 260_000), (10, 120_000), (18, 95_000 + 10_000 * (5 - n))):
                when = at(first.replace(day=day), hour=8)
                if when.date() <= today:
                    self.top_up(account, kes(amount), when, "Paybill top-up")
        for n in range(5, -1, -1):
            first = months_back(n)
            month_label = first.strftime("%B")
            current = n == 0

            def when(day, hour=9):
                return at(first.replace(day=min(day, today.day if current else 28)), hour)

            staff = [(payees[name], kes(amount + random.choice([0, 0, 500, 1_200]))) for name, amount in WAGES.items() if name in payees]
            wage_failed = {3: "Recipient M-Pesa account is not registered."} if n == 3 else None
            self.payout_batch(org=self.org, maker=self.maker, approver=self.checker if n % 2 else admin, kind="CORPORATE_UPLOAD",
                              description=f"{month_label} staff wages", when=when(25 if not current else 3), lines=staff, failed=wage_failed)
            if "Ulinzi Security Group" in payees:
                self.payout_batch(org=self.org, maker=self.maker, approver=self.checker, kind="CORPORATE_UPLOAD",
                                  description=f"{month_label} security retainer", when=when(5), lines=[(payees["Ulinzi Security Group"], kes(138_000 if not current else 136_500))])
            supplies = 86_400 if current else random.choice([24_000, 31_500, 42_800, 18_900, 55_200])
            bills = [(payees[label], kes(amount)) for label, amount in (
                ("Block A common-area power", 18_500 + random.randint(-1_500, 2_500)), ("Block A water", 9_200 + random.randint(-800, 1_200)),
            ) if label in payees]
            if bills:
                self.payout_batch(org=self.org, maker=self.maker, approver=self.checker, kind="CORPORATE_UPLOAD",
                                  description=f"{month_label} utilities", when=when(8), lines=bills)
            suppliers = [(payees[label], kes(amount)) for label, amount in (
                ("Mjengo Hardware Supplies", supplies), ("Usafi Cleaning Services", 23_000 if not current else 24_000),
            ) if label in payees]
            if suppliers:
                failed = {1: "Till number is not registered for this merchant."} if n == 2 else None
                self.payout_batch(org=self.org, maker=self.maker, approver=admin, kind="CORPORATE_UPLOAD",
                                  description=f"{month_label} suppliers", when=when(14 if not current else 2, 11), lines=suppliers, failed=failed)
        return True

    def personal(self):
        demo = self.demo
        if PaymentBatch.objects.filter(user=demo, metadata__seed=SEED_TAG).exists():
            return False
        ensure_user_wallets(demo)
        payees = {}
        for label, kind, fields in (
            ("Home electricity", "PAYBILL", {"paybill_number": "888880", "account_reference": "54309912761", "expense_category": "electricity"}),
            ("Home fibre", "PAYBILL", {"paybill_number": "150501", "account_reference": "SHF-220931", "expense_category": "internet"}),
            ("DStv Compact Plus", "PAYBILL", {"paybill_number": "444900", "account_reference": "7023998812", "expense_category": "tv_entertainment"}),
            ("Brookside Academy fees", "PAYBILL", {"paybill_number": "522522", "account_reference": "ADM-5520", "expense_category": "education"}),
        ):
            payee = Payee.objects.filter(user=demo, label=label).first() or create_payee(demo, {"payee_type": kind, "label": label, **fields})
            payees[label] = payee
        next_month = (timezone.localdate().replace(day=1) + timedelta(days=32)).replace(day=1)
        today = timezone.localdate()
        for label, amount, day in (("Home electricity", 3_500, 4), ("Home fibre", 4_100, 10), ("DStv Compact Plus", 3_200, 15), ("Brookside Academy fees", 42_000, 5)):
            if not PaymentSchedule.objects.filter(payee=payees[label]).exists():
                due = today + timedelta(days=day) if label in {"Home fibre", "DStv Compact Plus"} else next_month.replace(day=day)
                create_schedule(demo, {"payee_id": str(payees[label].id), "amount_minor": kes(amount), "day_of_month": due.day,
                                       "next_due_date": due.isoformat()})
        account = get_or_create_user_account(demo)
        for n in range(5, -1, -1):
            first = months_back(n)
            for day, amount in ((2, 30_000), (16, 12_000 + 1_000 * n)):
                when = at(first.replace(day=day), hour=7)
                if when.date() <= today:
                    self.top_up(account, kes(amount), when, "M-Pesa top-up")
        for n in range(5, 0, -1):
            first = months_back(n)
            lines = [(payees["Home electricity"], kes(3_500 + random.randint(-600, 900))), (payees["Home fibre"], kes(4_100)),
                     (payees["DStv Compact Plus"], kes(3_200))]
            if first.month in {1, 5, 9}:
                lines.append((payees["Brookside Academy fees"], kes(42_000)))
            self.payout_batch(owner=demo, maker=demo, approver=demo, kind="INDIVIDUAL_MONTHLY", description=f"{first:%B} bills",
                              when=at(first.replace(day=6), 18), lines=lines, failed={2: "Customer cancelled the M-Pesa prompt."} if n == 2 else None)
        return True

    def pending_two_step(self):
        """A batch above KES 100,000 waiting for its second approval (the checker already approved)."""
        if PaymentBatch.objects.filter(organization=self.org, metadata__seed=f"{SEED_TAG}_pending").exists():
            return False
        payees = list(Payee.objects.filter(organization=self.org, label__in=list(WAGES)).order_by("label"))
        if not payees:
            return False
        nxt = (timezone.localdate().replace(day=1) + timedelta(days=32)).replace(day=1)
        batch = PaymentBatch.objects.create(
            batch_kind="CORPORATE_UPLOAD", status="PENDING_APPROVAL", payment_mode="WALLET", organization=self.org,
            scheduled_for=nxt, description=f"{nxt:%B} staff wages", source_file_name=f"{nxt:%B}-wages.csv".lower(),
            submitted_by=self.maker, submitted_at=timezone.now() - timedelta(hours=20), metadata={"seed": f"{SEED_TAG}_pending"},
        )
        for payee in payees:
            amount = kes(WAGES[payee.label] + 1_000)
            PaymentInstruction.objects.create(
                batch=batch, payee=payee, recipient_name=payee.label, recipient_type=payee.payee_type,
                destination={"phone_number": payee.phone_number}, amount_minor=amount, fee_amount_minor=fee_for(amount),
                category=payee.expense_category,
            )
        batch.recalculate_totals()
        PaymentBatch.objects.filter(pk=batch.pk).update(fee_amount_minor=sum((i.fee_amount_minor for i in batch.instructions.all()), Decimal("0")))
        policy = ApprovalPolicy.objects.filter(organization=self.org, name="Large payouts").first()
        if self.checker != self.maker:
            BatchApproval.objects.get_or_create(batch=batch, approver=self.checker, defaults={
                "policy": policy, "policy_name": policy.name if policy else "", "required_approvals": policy.required_approvals if policy else 1,
            })
        return True

    def org_schedules(self):
        """Recurring payroll and supplier schedules in real amounts, so the cash-flow forecast has substance."""
        payees = {p.label: p for p in Payee.objects.filter(organization=self.org)}
        today = timezone.localdate()
        plan = [(name, amount, 25) for name, amount in WAGES.items()] + [("Usafi Cleaning Services", 24_000, 14), ("Mjengo Hardware Supplies", 35_000, 20)]
        for label, amount, day in plan:
            payee = payees.get(label)
            if not payee or PaymentSchedule.objects.filter(payee=payee).exists():
                continue
            due = today.replace(day=day) if today.day < day else (today.replace(day=1) + timedelta(days=32)).replace(day=day)
            create_schedule(self.maker, {"payee_id": str(payee.id), "amount_minor": kes(amount), "day_of_month": day,
                                         "next_due_date": due.isoformat(), "requires_approval": True})

    def personal_current_month(self):
        if PaymentBatch.objects.filter(user=self.demo, metadata__seed=f"{SEED_TAG}_current").exists():
            return
        payees = {p.label: p for p in Payee.objects.filter(user=self.demo)}
        lines = [(payees[label], kes(amount)) for label, amount in (("Home electricity", 3_800), ("Home fibre", 4_100)) if label in payees]
        if not lines:
            return
        first = timezone.localdate().replace(day=1)
        batch = self.payout_batch(owner=self.demo, maker=self.demo, approver=self.demo, kind="INDIVIDUAL_MONTHLY",
                                  description=f"{first:%B} bills", when=at(first.replace(day=6), 18), lines=lines)
        PaymentBatch.objects.filter(pk=batch.pk).update(metadata={"seed": f"{SEED_TAG}_current"})
