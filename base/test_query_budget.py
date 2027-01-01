"""Query budgets for the hot signed-in screens (dashboard, wallets, transactions, reports).

Before the fix every wallet lookup re-ran the ledger reference-data bootstrap (~120 get_or_create queries), so the
dashboard cost 561 queries for a corporate user and 282 for an individual on the demo data set.
"""
import io

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from base.services import issue_token
from eusers.models import User

BUDGETS = {
    "dashboard/": 30,
    "dashboard/insights/": 30,
    "wallets/": 8,
    "wallets/ledger/": 15,
    "wallets/insights/": 15,
    "batches/": 15,
    "reports/transactions/summary/": 12,
    "reports/summary/": 12,
}


@override_settings(DEMO_DATA_ENABLED=True, ENV="development")
class HotEndpointQueryBudgetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo_data", stdout=io.StringIO())

    def queries(self, phone, path):
        token = issue_token(User.objects.get(phone_number=phone))
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(f"/api/v1/{path}", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(response.status_code, 200, path)
        return len(ctx.captured_queries), response.json()

    def test_budgets_for_individual_and_corporate_users(self):
        for phone in ("254733000001", "254711000001"):  # individual, corporate
            for path, budget in BUDGETS.items():
                count, _ = self.queries(phone, path)
                self.assertLessEqual(count, budget, f"{phone} {path}: {count} queries")

    def test_dashboard_values_match_the_per_row_queries_they_replaced(self):
        from django.utils import timezone

        from base.models import OrganizationMembership, PaymentInstruction
        from base.services import _add_months, _start_of_month
        from ledger.models import Transaction

        user = User.objects.get(phone_number="254711000001")
        _, body = self.queries(user.phone_number, "dashboard/")
        dashboard = body["dashboard"]
        trend = dashboard["individual"]["monthly_trend"]
        self.assertEqual(len(trend), 6)
        for offset, month in zip(range(5, -1, -1), trend):
            anchor = _start_of_month(_add_months(timezone.localdate(), -offset, 1))
            when = {"created_at__year": anchor.year, "created_at__month": anchor.month}
            income = sum(t.amount_minor for t in Transaction.objects.filter(account__user=user, transaction_type__name="WalletTopup", **when))
            spend = sum(i.amount_minor + i.fee_amount_minor for i in PaymentInstruction.objects.filter(batch__user=user, **when))
            self.assertEqual((month["income_minor"], month["spend_minor"]), (income, spend), anchor)

        selected = dashboard["selected_organization"]
        members = OrganizationMembership.objects.filter(organization_id=selected["organization_id"], is_active=True)
        self.assertEqual(selected["member_counts"], {
            "total": members.count(),
            "admins": members.filter(role="ADMIN").count(),
            "makers": members.filter(role="MAKER").count(),
            "checkers": members.filter(role="CHECKER").count(),
            "viewers": members.filter(role="VIEWER").count(),
        })
        from base.models import PaymentBatch
        for batch in selected["recent_batches"]:
            self.assertEqual(batch["instruction_count"], PaymentBatch.objects.get(id=batch["batch_id"]).instructions.count())
        for org in dashboard["organizations"]:
            self.assertEqual(org["pending_approvals"], PaymentBatch.objects.filter(
                organization_id=org["organization_id"], status=PaymentBatch.Status.PENDING_APPROVAL).count())
