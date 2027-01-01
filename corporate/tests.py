import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core import mail
from django.core.management import call_command
from django.test import Client, TestCase
from django.test.utils import override_settings
from django.utils import timezone

from audit.models import AuditLog
from base.models import Organization, OrganizationMembership, Payee, PaymentBatch, PaymentInstruction, ReconciliationException
from eusers.models import AccessToken, User
from ledger.services import complete_pay_in, get_or_create_organization_account, initiate_pay_in
from notifications.models import NotificationEvent
from reports.models import ReportExport

from .models import ApprovalPolicy, BatchApproval, Department, DepartmentBudgetAlert, PayeeDepartment, ScheduledReport
from .services import check_department_budget_alerts, compute_next_run

ROLE = OrganizationMembership.Role


class ApiTestCase(TestCase):
    fixtures = ["notification_templates.json"]

    def setUp(self):
        self.client = Client()
        self._key = 0
        self.org = Organization.objects.create(name="Acme Estates", slug="acme-estates", registration_number="PVT-1", kyc_status="VERIFIED")
        self.admin = self.make_user("254700100001", "Alice Admin", "CORPORATE")
        self.maker = self.make_user("254700100002", "Mark Maker", "CORPORATE")
        self.checker = self.make_user("254700100003", "Cara Checker", "CORPORATE")
        self.viewer = self.make_user("254700100004", "Vic Viewer", "CORPORATE")
        self.checker2 = self.make_user("254700100005", "Cliff Checker", "CORPORATE")
        for user, role in ((self.admin, ROLE.ADMIN), (self.maker, ROLE.MAKER), (self.checker, ROLE.CHECKER),
                           (self.viewer, ROLE.VIEWER), (self.checker2, ROLE.CHECKER)):
            OrganizationMembership.objects.create(user=user, organization=self.org, role=role)
        self.superadmin = self.make_user("254700100009", "Sam Super", "SUPERADMIN")
        self.individual = self.make_user("254700100010", "Ivy Individual", "INDIVIDUAL")

    def make_user(self, phone, name, account_type, **extra):
        user = User.objects.create_user(phone, "Pass@1234", full_name=name, account_type=account_type, email=f"{phone}@example.com", **extra)
        return user

    def token(self, user):
        return AccessToken.issue(user)[1]

    def req(self, method, path, user=None, payload=None, headers=None):
        extra = dict(headers or {})
        if user:
            extra["HTTP_AUTHORIZATION"] = f"Bearer {self.token(user)}"
        if method != "get":
            self._key += 1
            extra.setdefault("HTTP_IDEMPOTENCY_KEY", f"corp-test-{self._key}")
            return getattr(self.client, method)(path, data=json.dumps(payload or {}), content_type="application/json", **extra)
        return self.client.get(path, payload or {}, **extra)

    def fund_org(self, amount_minor):
        tx = initiate_pay_in(get_or_create_organization_account(self.org), amount_minor=Decimal(amount_minor))
        complete_pay_in(tx, receipt="TEST")

    def org_payee(self, label="Staff One", phone="254711222333"):
        return Payee.objects.create(organization=self.org, payee_type="MOBILE", label=label, phone_number=phone, expense_category="payroll")

    def pending_batch(self, amount_minor, submitted_by=None):
        batch = PaymentBatch.objects.create(
            batch_kind="CORPORATE_UPLOAD", status="PENDING_APPROVAL", payment_mode="WALLET", organization=self.org,
            scheduled_for=timezone.localdate(), description="Wages", submitted_by=submitted_by or self.maker, submitted_at=timezone.now(),
        )
        payee = self.org_payee(label=f"Payee {amount_minor}", phone="254711000999")
        PaymentInstruction.objects.create(batch=batch, payee=payee, recipient_name=payee.label, recipient_type="MOBILE",
                                          destination={"phone_number": payee.phone_number}, amount_minor=Decimal(amount_minor))
        batch.recalculate_totals()
        return batch


class AccountContextTests(ApiTestCase):
    def test_corporate_user_gets_personal_and_corporate_contexts(self):
        body = self.req("get", "/api/v1/account-contexts/", self.admin).json()
        kinds = [c["kind"] for c in body["contexts"]]
        self.assertIn("INDIVIDUAL", kinds)
        self.assertIn("CORPORATE", kinds)
        self.assertTrue(body["can_switch"])

    def test_me_reports_platform_admin_flag(self):
        self.assertTrue(self.req("get", "/api/v1/auth/me/", self.superadmin).json()["user"]["is_platform_admin"])
        self.assertFalse(self.req("get", "/api/v1/auth/me/", self.admin).json()["user"]["is_platform_admin"])
        superuser = self.make_user("254700100020", "Root", "CORPORATE", is_superuser=True)
        self.assertTrue(self.req("get", "/api/v1/auth/me/", superuser).json()["user"]["is_platform_admin"])

    def test_dashboard_without_org_serves_personal_data_for_corporate_user(self):
        Payee.objects.create(user=self.admin, payee_type="PAYBILL", label="My power", paybill_number="888880", account_reference="1")
        payees = self.req("get", "/api/v1/payees/", self.admin).json()["payees"]
        self.assertEqual([p["label"] for p in payees], ["My power"])
        insights = self.req("get", "/api/v1/dashboard/insights/", self.admin).json()
        self.assertEqual(insights["kind"], "INDIVIDUAL")
        dashboard = self.req("get", "/api/v1/dashboard/", self.admin).json()["dashboard"]
        self.assertIn("individual", dashboard)


@override_settings(DEMO_DATA_ENABLED=False, ENV="development")
class DemoAccountsTests(ApiTestCase):
    def test_404_when_demo_data_not_allowed(self):
        self.assertEqual(self.client.get("/api/v1/auth/demo-accounts/").status_code, 404)

    @override_settings(DEMO_DATA_ENABLED=True, ENV="production")
    def test_404_in_production_even_if_enabled(self):
        self.assertEqual(self.client.get("/api/v1/auth/demo-accounts/").status_code, 404)

    @override_settings(DEMO_DATA_ENABLED=True, ENV="development")
    def test_lists_seeded_accounts_when_allowed(self):
        self.make_user("254700000001", "Tanzira Admin", "SUPERADMIN")
        body = self.client.get("/api/v1/auth/demo-accounts/").json()
        self.assertEqual(body["accounts"][0]["group"], "Platform")
        self.assertEqual(body["accounts"][0]["password"], "Demo@2026")


class AdminConsoleTests(ApiTestCase):
    def test_non_admin_gets_403_everywhere(self):
        for path in ("/api/v1/admin/organizations/", "/api/v1/admin/users/", "/api/v1/admin/audit-logs/"):
            self.assertEqual(self.req("get", path, self.admin).status_code, 403, path)
        self.assertEqual(self.req("post", "/api/v1/admin/view-as/", self.admin, {"kind": "USER", "id": str(self.individual.id)}).status_code, 403)
        self.assertEqual(self.req("post", "/api/v1/admin/view-as/exit/", self.admin, {"kind": "USER", "id": str(self.individual.id)}).status_code, 403)

    def test_org_search_pagination_and_active_only(self):
        for i in range(3):
            org = Organization.objects.create(name=f"Beta {i}", slug=f"beta-{i}", registration_number=f"REG-B{i}")
            OrganizationMembership.objects.create(user=self.admin, organization=org, role=ROLE.ADMIN)
        Organization.objects.create(name="Beta Empty", slug="beta-empty")  # no active members -> inactive
        rejected = Organization.objects.create(name="Beta Rejected", slug="beta-rejected", kyc_status="REJECTED")
        OrganizationMembership.objects.create(user=self.admin, organization=rejected, role=ROLE.ADMIN)
        body = self.req("get", "/api/v1/admin/organizations/?q=beta&page_size=2", self.superadmin).json()
        self.assertEqual(body["count"], 3)
        self.assertEqual(len(body["results"]), 2)
        self.assertEqual(body["page_size"], 2)
        page2 = self.req("get", "/api/v1/admin/organizations/?q=beta&page_size=2&page=2", self.superadmin).json()
        self.assertEqual(len(page2["results"]), 1)
        self.assertEqual(self.req("get", "/api/v1/admin/organizations/?q=REG-B1", self.superadmin).json()["count"], 1)
        row = self.req("get", "/api/v1/admin/organizations/?q=Acme", self.superadmin).json()["results"][0]
        self.assertEqual(row["member_count"], 5)
        self.assertEqual(set(row), {"id", "name", "registration_number", "kyc_status", "member_count", "wallet_balance_minor", "created_at"})

    def test_user_search(self):
        body = self.req("get", "/api/v1/admin/users/?q=checker", self.superadmin).json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(self.req("get", "/api/v1/admin/users/?q=254700100010", self.superadmin).json()["results"][0]["full_name"], "Ivy Individual")

    def test_view_as_user_reads_target_data_and_blocks_writes(self):
        Payee.objects.create(user=self.individual, payee_type="PAYBILL", label="Ivy power", paybill_number="888880", account_reference="9")
        start = self.req("post", "/api/v1/admin/view-as/", self.superadmin, {"kind": "USER", "id": str(self.individual.id)})
        self.assertEqual(start.status_code, 200)
        self.assertTrue(start.json()["view_as"]["read_only"])
        header = {"HTTP_X_VIEW_AS": f"user:{self.individual.id}"}
        payees = self.req("get", "/api/v1/payees/", self.superadmin, headers=header).json()["payees"]
        self.assertEqual([p["label"] for p in payees], ["Ivy power"])
        me = self.req("get", "/api/v1/auth/me/", self.superadmin, headers=header).json()
        self.assertEqual(me["user"]["id"], str(self.individual.id))
        self.assertEqual(me["view_as"]["kind"], "USER")
        for method in ("post", "patch", "delete"):
            response = self.req(method, "/api/v1/payees/", self.superadmin, {"label": "x"}, headers=header)
            self.assertEqual(response.status_code, 403, method)
            self.assertEqual(response.json()["code"], "VIEW_AS_READ_ONLY")
        self.assertEqual(self.req("post", "/api/v1/wallets/topups/", self.superadmin, {"amount_minor": 100}, headers=header).status_code, 403)
        # Header refused on admin endpoints, allowed on exit.
        self.assertEqual(self.req("get", "/api/v1/admin/users/", self.superadmin, headers=header).status_code, 403)
        exit_response = self.req("post", "/api/v1/admin/view-as/exit/", self.superadmin, {"kind": "USER", "id": str(self.individual.id)}, headers=header)
        self.assertEqual(exit_response.json(), {"ok": True})
        actions = list(AuditLog.objects.filter(actor=self.superadmin, target_id=self.individual.id).values_list("action", flat=True))
        self.assertIn("VIEW_AS_START", actions)
        self.assertIn("VIEW_AS_EXIT", actions)

    def test_view_as_org_reads_org_data(self):
        self.org_payee()
        superuser = self.make_user("254700100021", "Root", "CORPORATE", is_superuser=True)
        header = {"HTTP_X_VIEW_AS": f"org:{self.org.id}"}
        url = f"/api/v1/payees/?organization_id={self.org.id}"
        self.assertEqual(self.req("get", url, superuser).status_code, 403)  # not a member without view-as
        self.assertEqual(len(self.req("get", url, superuser, headers=header).json()["payees"]), 1)
        insights = self.req("get", f"/api/v1/dashboard/insights/?organization_id={self.org.id}", self.superadmin, headers=header)
        self.assertEqual(insights.json()["kind"], "CORPORATE")
        other = Organization.objects.create(name="Other", slug="other")
        mismatch = self.req("get", f"/api/v1/payees/?organization_id={other.id}", self.superadmin, headers=header)
        self.assertEqual(mismatch.json()["code"], "VIEW_AS_SCOPE")
        self.assertEqual(self.req("post", "/api/v1/payees/", self.superadmin, {"organization_id": str(self.org.id)}, headers=header).status_code, 403)

    def test_non_admin_sending_header_is_rejected(self):
        response = self.req("get", "/api/v1/payees/", self.admin, headers={"HTTP_X_VIEW_AS": f"user:{self.individual.id}"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "VIEW_AS_FORBIDDEN")

    def test_admin_audit_logs(self):
        AuditLog.objects.create(actor=self.admin, action="payee.created", target_type="payee", target_id=self.admin.id, metadata={"payee_label": "X"})
        body = self.req("get", "/api/v1/admin/audit-logs/?action=payee.created", self.superadmin).json()
        self.assertEqual(body["count"], 1)
        self.assertIn("payee.created", body["actions"])


class DepartmentTests(ApiTestCase):
    def url(self, suffix=""):
        return f"/api/v1/organizations/{self.org.id}/departments/{suffix}"

    def test_crud_and_roles(self):
        self.assertEqual(self.req("post", self.url(), self.viewer, {"name": "Ops"}).status_code, 403)
        self.assertEqual(self.req("post", self.url(), self.maker, {"name": "Ops"}).status_code, 403)
        created = self.req("post", self.url(), self.admin, {"name": "Ops", "code": "ops", "monthly_budget_minor": 1000000})
        self.assertEqual(created.status_code, 201)
        dept = created.json()["department"]
        self.assertEqual((dept["code"], dept["alert_threshold_pct"], dept["budget_status"]), ("OPS", 80, "OK"))
        self.assertEqual(self.req("get", self.url(), self.viewer).json()["departments"][0]["name"], "Ops")
        patched = self.req("patch", self.url(f"{dept['id']}/"), self.admin, {"alert_threshold_pct": 90})
        self.assertEqual(patched.json()["department"]["alert_threshold_pct"], 90)
        self.assertEqual(self.req("patch", self.url(f"{dept['id']}/"), self.checker, {"name": "Nope"}).status_code, 403)
        self.assertEqual(self.req("post", self.url(), self.admin, {"name": "ops"}).status_code, 400)
        self.assertEqual(self.req("delete", self.url(f"{dept['id']}/"), self.admin).status_code, 200)
        self.assertFalse(Department.objects.exists())

    def test_payee_department_and_spend_with_alerts(self):
        dept = Department.objects.create(organization=self.org, name="Payroll", monthly_budget_minor=Decimal("100000"), alert_threshold_pct=80)
        response = self.req("post", "/api/v1/payees/", self.maker, {
            "organization_id": str(self.org.id), "payee_type": "MOBILE", "label": "Jane", "phone_number": "254711000111",
            "department_id": str(dept.id),
        })
        self.assertEqual(response.status_code, 201, response.content)
        payee_data = response.json()["payee"]
        self.assertEqual((payee_data["department_id"], payee_data["department_name"]), (str(dept.id), "Payroll"))
        payee = Payee.objects.get(id=payee_data["id"])
        batch = PaymentBatch.objects.create(batch_kind="CORPORATE_UPLOAD", status="SUCCEEDED", payment_mode="WALLET",
                                            organization=self.org, scheduled_for=timezone.localdate())
        PaymentInstruction.objects.create(batch=batch, payee=payee, recipient_name="Jane", recipient_type="MOBILE",
                                          amount_minor=Decimal("85000"), status="SUCCEEDED")
        dept_payload = self.req("get", self.url(), self.admin).json()["departments"][0]
        self.assertEqual((dept_payload["spent_this_month_minor"], dept_payload["budget_status"], dept_payload["payee_count"]), (85000, "WARNING", 1))
        check_department_budget_alerts(dept)
        check_department_budget_alerts(dept)  # once per threshold per month
        self.assertEqual(DepartmentBudgetAlert.objects.count(), 1)
        self.assertEqual(NotificationEvent.objects.filter(event_type="BUDGET_ALERT", user=self.admin).count(), 1)
        PaymentInstruction.objects.create(batch=batch, payee=payee, recipient_name="Jane", recipient_type="MOBILE",
                                          amount_minor=Decimal("20000"), status="SUCCEEDED")
        check_department_budget_alerts(dept)
        self.assertEqual(NotificationEvent.objects.filter(event_type="BUDGET_ALERT", user=self.admin).count(), 2)
        self.assertEqual(self.req("get", self.url(), self.admin).json()["departments"][0]["budget_status"], "OVER")
        # Clear the department; personal payees cannot get one.
        cleared = self.req("patch", f"/api/v1/payees/{payee.id}/", self.maker, {"department_id": None}).json()["payee"]
        self.assertIsNone(cleared["department_id"])
        bad = self.req("post", "/api/v1/payees/", self.individual, {"payee_type": "MOBILE", "label": "Me", "phone_number": "254711000112",
                                                                  "department_id": str(dept.id)})
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(Payee.objects.filter(label="Me").exists())


@override_settings(PAYMENT_MICROSERVICE_URL="", PAYMENT_MICROSERVICE_SANDBOX=True)
class ApprovalPolicyTests(ApiTestCase):
    def url(self, suffix=""):
        return f"/api/v1/organizations/{self.org.id}/approval-policies/{suffix}"

    def test_policy_crud_and_validation(self):
        self.assertEqual(self.req("post", self.url(), self.checker, {"name": "Big"}).status_code, 403)
        self.assertEqual(self.req("post", self.url(), self.admin, {"name": "Big", "required_approvals": 6}).status_code, 400)
        self.assertEqual(self.req("post", self.url(), self.admin, {"name": "Big", "min_amount_minor": 500, "max_amount_minor": 100}).status_code, 400)
        policy = self.req("post", self.url(), self.admin, {"name": "Big", "min_amount_minor": 10000000, "required_approvals": 2}).json()["policy"]
        self.assertIsNone(policy["max_amount_minor"])
        self.assertEqual(self.req("patch", self.url(f"{policy['id']}/"), self.admin, {"active": False}).json()["policy"]["active"], False)
        self.assertEqual(len(self.req("get", self.url(), self.viewer).json()["policies"]), 1)
        self.assertEqual(self.req("delete", self.url(f"{policy['id']}/"), self.admin).status_code, 200)

    def test_two_approvals_required_and_maker_excluded(self):
        self.fund_org(50_000_000)
        ApprovalPolicy.objects.create(organization=self.org, name="Large payouts", min_amount_minor=Decimal("10000000"), required_approvals=2)
        batch = self.pending_batch(12_000_000)
        approve = f"/api/v1/corporate/batches/{batch.id}/approve/"
        self.assertEqual(self.req("post", approve, self.viewer).status_code, 403)
        self.assertEqual(self.req("post", approve, self.maker).status_code, 403)  # maker role cannot approve
        first = self.req("post", approve, self.checker).json()
        self.assertEqual((first["approvals_required"], first["approvals_received"], first["policy_name"]), (2, 1, "Large payouts"))
        self.assertEqual(first["batch"]["status"], "PENDING_APPROVAL")
        self.assertEqual(self.req("post", approve, self.checker).status_code, 400)  # same approver twice
        queue = self.req("get", f"/api/v1/approvals/?organization_id={self.org.id}", self.admin).json()["approvals"]
        self.assertEqual((queue[0]["approvals_received"], queue[0]["approvers"]), (1, ["Cara Checker"]))
        second = self.req("post", approve, self.checker2).json()
        self.assertEqual(second["approvals_received"], 2)
        self.assertNotEqual(second["batch"]["status"], "PENDING_APPROVAL")
        self.assertEqual(BatchApproval.objects.filter(batch=batch).count(), 2)

    def test_submitter_cannot_approve_own_batch_under_policy(self):
        ApprovalPolicy.objects.create(organization=self.org, name="Large payouts", min_amount_minor=Decimal("100"), required_approvals=2)
        batch = self.pending_batch(5_000, submitted_by=self.admin)
        self.assertEqual(self.req("post", f"/api/v1/corporate/batches/{batch.id}/approve/", self.admin).status_code, 403)

    def test_no_matching_policy_keeps_single_approval(self):
        self.fund_org(1_000_000)
        ApprovalPolicy.objects.create(organization=self.org, name="Large payouts", min_amount_minor=Decimal("10000000"), required_approvals=2)
        batch = self.pending_batch(5_000)
        body = self.req("post", f"/api/v1/corporate/batches/{batch.id}/approve/", self.checker).json()
        self.assertEqual((body["approvals_required"], body["approvals_received"], body["policy_name"]), (1, 1, None))
        self.assertNotEqual(body["batch"]["status"], "PENDING_APPROVAL")

    def test_reject_still_works(self):
        batch = self.pending_batch(5_000)
        response = self.req("post", f"/api/v1/corporate/batches/{batch.id}/reject/", self.checker, {"reason": "Wrong amounts"})
        self.assertEqual(response.json()["batch"]["status"], "REJECTED")


class AuditAndReconciliationTests(ApiTestCase):
    def test_org_audit_log_access_and_filters(self):
        Department.objects.create(organization=self.org, name="Ops")
        AuditLog.objects.create(actor=self.admin, action="department.created", target_type="department", target_id=self.org.id,
                                metadata={"organization_id": str(self.org.id), "name": "Ops"})
        AuditLog.objects.create(actor=self.individual, action="auth.login.succeeded", target_type="user", target_id=self.individual.id)
        url = f"/api/v1/organizations/{self.org.id}/audit-logs/"
        self.assertEqual(self.req("get", url, self.viewer).status_code, 403)
        self.assertEqual(self.req("get", url, self.maker).status_code, 403)
        body = self.req("get", url, self.checker).json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["results"][0]["actor_name"], "Alice Admin")
        self.assertEqual(body["actions"], ["department.created"])
        self.assertEqual(self.req("get", url + "?q=nothing-matches", self.admin).json()["count"], 0)
        self.assertEqual(self.req("get", url + f"?date_from={timezone.localdate() + timedelta(days=1)}", self.admin).json()["count"], 0)

    def test_reconciliation_scoping_and_resolve(self):
        org_item = ReconciliationException.objects.create(source="MPESA", reference="A1", details={"organization_id": str(self.org.id)})
        mine = ReconciliationException.objects.create(source="MPESA", reference="B1", details={"user_id": str(self.individual.id)})
        ReconciliationException.objects.create(source="MPESA", reference="C1", details={"user_id": str(self.admin.id)})
        listed = self.req("get", f"/api/v1/reconciliation/exceptions/?organization_id={self.org.id}", self.viewer).json()
        self.assertEqual([e["reference"] for e in listed["exceptions"]], ["A1"])
        self.assertEqual([e["reference"] for e in self.req("get", "/api/v1/reconciliation/exceptions/", self.individual).json()["exceptions"]], ["B1"])
        resolve = f"/api/v1/reconciliation/exceptions/{org_item.id}/resolve/"
        self.assertEqual(self.req("post", resolve, self.viewer, {"note": "x"}).status_code, 403)
        self.assertEqual(self.req("post", resolve, self.checker, {}).status_code, 400)
        resolved = self.req("post", resolve, self.checker, {"note": "Matched to bank credit"}).json()["exception"]
        self.assertEqual((resolved["status"], resolved["resolution_note"]), ("RESOLVED", "Matched to bank credit"))
        self.assertEqual(self.req("post", f"/api/v1/reconciliation/exceptions/{mine.id}/resolve/", self.admin, {"note": "x"}).status_code, 403)
        self.assertEqual(self.req("get", "/api/v1/reconciliation/exceptions/?status=RESOLVED&organization_id=" + str(self.org.id), self.admin).json()["counts"]["RESOLVED"], 1)


class ReportTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.dept = Department.objects.create(organization=self.org, name="Payroll")
        self.p1 = self.org_payee("Jane", "254711000201")
        self.p2 = Payee.objects.create(organization=self.org, payee_type="PAYBILL", label="Power", paybill_number="888888", expense_category="electricity")
        PayeeDepartment.objects.create(payee=self.p1, department=self.dept)
        batch = PaymentBatch.objects.create(batch_kind="CORPORATE_UPLOAD", status="PARTIAL", payment_mode="WALLET", organization=self.org,
                                            scheduled_for=timezone.localdate())
        for payee, amount, status in ((self.p1, 1000, "SUCCEEDED"), (self.p1, 2000, "SUCCEEDED"), (self.p2, 500, "SUCCEEDED"), (self.p2, 700, "FAILED")):
            PaymentInstruction.objects.create(batch=batch, payee=payee, recipient_name=payee.label, recipient_type=payee.payee_type,
                                              amount_minor=Decimal(amount), fee_amount_minor=Decimal("10"), category=payee.expense_category, status=status)

    def summary(self, group_by, **extra):
        params = {"organization_id": str(self.org.id), "group_by": group_by, **extra}
        return self.req("get", "/api/v1/reports/summary/", self.viewer, params).json()

    def test_grouping(self):
        by_payee = self.summary("payee")
        self.assertEqual([(r["label"], r["count"], r["amount_minor"]) for r in by_payee["rows"]], [("Jane", 2, 3000), ("Power", 1, 500)])
        self.assertEqual(by_payee["totals"], {"count": 3, "amount_minor": 3500, "fees_minor": 30})
        by_dept = {r["label"]: r["amount_minor"] for r in self.summary("department")["rows"]}
        self.assertEqual(by_dept, {"Payroll": 3000, "Unassigned": 500})
        by_status = {r["key"]: r["count"] for r in self.summary("status")["rows"]}
        self.assertEqual(by_status, {"SUCCEEDED": 3, "FAILED": 1})
        self.assertEqual(len(self.summary("month")["rows"]), 1)
        self.assertEqual({r["key"] for r in self.summary("category")["rows"]}, {"payroll", "electricity"})
        bad = self.req("get", "/api/v1/reports/summary/", self.viewer, {"group_by": "payee", "direction": "pay_in"})
        self.assertEqual(bad.status_code, 400)

    def test_csv_records_export(self):
        response = self.req("get", "/api/v1/reports/summary.csv", self.admin, {"organization_id": str(self.org.id), "group_by": "payee"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Jane", response.content)
        self.assertEqual(ReportExport.objects.filter(organization=self.org).count(), 1)

    @override_settings(EMAIL_LOGO_URL="https://api-quickbills.tanzira.co.ke/static/notifications/quickbills-logo-email.png")
    def test_schedule_crud_and_command(self):
        url = f"/api/v1/reports/schedules/?organization_id={self.org.id}"
        payload = {"organization_id": str(self.org.id), "name": "Monthly", "report_type": "by_department", "file_format": "CSV",
                   "frequency": "MONTHLY", "recipients": ["a@example.com", "b@example.com"]}
        self.assertEqual(self.req("post", url, self.viewer, payload).status_code, 403)
        self.assertEqual(self.req("post", url, self.admin, {**payload, "recipients": ["not-an-email"]}).status_code, 400)
        self.assertEqual(self.req("post", url, self.admin, {**payload, "file_format": "PDF"}).status_code, 400)
        created = self.req("post", url, self.admin, payload)
        self.assertEqual(created.status_code, 201, created.content)
        schedule = created.json()["schedule"]
        self.assertIsNotNone(schedule["next_run_at"])
        self.assertEqual(len(self.req("get", url, self.viewer).json()["schedules"]), 1)
        patched = self.req("patch", f"/api/v1/reports/schedules/{schedule['id']}/", self.admin, {"frequency": "WEEKLY"}).json()["schedule"]
        self.assertEqual(patched["frequency"], "WEEKLY")
        self.assertEqual(self.req("patch", f"/api/v1/reports/schedules/{schedule['id']}/", self.viewer, {"active": False}).status_code, 403)

        ScheduledReport.objects.filter(id=schedule["id"]).update(next_run_at=timezone.now() - timedelta(minutes=1))
        pdf = ScheduledReport.objects.create(organization=self.org, owner=self.admin, name="Statement", report_type="statement",
                                             file_format="PDF", frequency="MONTHLY", recipients=["c@example.com"],
                                             next_run_at=timezone.now() - timedelta(minutes=1))
        ScheduledReport.objects.create(organization=self.org, owner=self.admin, name="Later", report_type="pay_out", file_format="CSV",
                                       frequency="MONTHLY", recipients=["d@example.com"], next_run_at=timezone.now() + timedelta(days=3))
        call_command("send_scheduled_reports", stdout=StringIO())
        self.assertEqual(len(mail.outbox), 2)
        attachments = {m.attachments[0][0].rsplit(".", 1)[1] for m in mail.outbox}
        self.assertEqual(attachments, {"csv", "pdf"})
        for message in mail.outbox:  # plain text body kept, plus the branded HTML with an absolute logo URL
            self.assertIn("Attached is your scheduled QuickBills report", message.body)
            html, mimetype = message.alternatives[0]
            self.assertEqual(mimetype, "text/html")
            self.assertIn('<img src="https://api-quickbills.tanzira.co.ke/static/notifications/quickbills-logo-email.png"', html)
        pdf.refresh_from_db()
        self.assertIsNotNone(pdf.last_sent_at)
        self.assertGreater(pdf.next_run_at, timezone.now())
        self.assertEqual(ReportExport.objects.filter(filters__scheduled_report_id=str(pdf.id)).count(), 1)
        call_command("send_scheduled_reports", stdout=StringIO())  # nothing due any more
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(self.req("delete", f"/api/v1/reports/schedules/{schedule['id']}/", self.admin).status_code, 200)

    def test_next_run_is_monday_or_first(self):
        weekly = timezone.localtime(compute_next_run("WEEKLY"))
        monthly = timezone.localtime(compute_next_run("MONTHLY"))
        self.assertEqual((weekly.weekday(), weekly.hour), (0, 7))
        self.assertEqual((monthly.day, monthly.hour), (1, 7))


class InsightsTests(ApiTestCase):
    def test_corporate_shape(self):
        Department.objects.create(organization=self.org, name="Payroll", monthly_budget_minor=Decimal("1000"))
        self.fund_org(100_000)
        self.pending_batch(5_000)
        body = self.req("get", f"/api/v1/dashboard/insights/?organization_id={self.org.id}&months=3", self.viewer).json()
        self.assertEqual(body["kind"], "CORPORATE")
        self.assertEqual(len(body["monthly"]), 3)
        self.assertEqual(len(body["daily"]), 30)
        self.assertEqual(len(body["forecast"]), 8)
        for key in ("pending_approval_count", "pending_approval_minor", "failed_30d_count", "active_payees", "members", "wallet_balance_minor"):
            self.assertIn(key, body["kpis"])
        self.assertEqual(body["kpis"]["pending_approval_count"], 1)
        self.assertEqual(body["kpis"]["pay_in_this_month_minor"], 100_000)
        for key in ("payouts_by_status", "monthly_by_status", "by_payee", "by_department", "monthly_by_department", "batch_performance", "team_activity"):
            self.assertIn(key, body)
        self.assertEqual(body["monthly_by_department"][0]["values"], {"Payroll": 0})

    def test_outsider_cannot_read_org_insights(self):
        self.assertEqual(self.req("get", f"/api/v1/dashboard/insights/?organization_id={self.org.id}", self.individual).status_code, 403)


class WalletAndTransactionInsightsTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.fund_org(100_000)
        payee = self.org_payee()
        batch = PaymentBatch.objects.create(batch_kind="CORPORATE_UPLOAD", status="PARTIAL", payment_mode="WALLET", organization=self.org,
                                            scheduled_for=timezone.localdate())
        for amount, status in ((1000, "SUCCEEDED"), (3000, "SUCCEEDED"), (500, "FAILED")):
            PaymentInstruction.objects.create(batch=batch, payee=payee, recipient_name=payee.label, recipient_type="MOBILE",
                                              amount_minor=Decimal(amount), fee_amount_minor=Decimal("20"), category="payroll", status=status)

    def test_wallet_insights(self):
        body = self.req("get", f"/api/v1/wallets/insights/?organization_id={self.org.id}&days=30&months=3", self.viewer).json()
        self.assertEqual(body["available_minor"], 100_000)
        self.assertEqual(len(body["balance_series"]), 30)
        self.assertEqual(body["balance_series"][-1]["primary_minor"], 100_000)
        self.assertEqual(body["balance_series"][0]["primary_minor"], 0)
        self.assertEqual(len(body["monthly"]), 3)
        self.assertEqual(body["monthly"][-1]["inflow_minor"], 100_000)
        self.assertEqual(body["monthly"][-1]["fees_minor"], 40)
        self.assertEqual(body["topup_sources"][0]["amount_minor"], 100_000)
        self.assertEqual(self.req("get", f"/api/v1/wallets/insights/?organization_id={self.org.id}", self.individual).status_code, 403)

    def test_transaction_insights(self):
        body = self.req("get", f"/api/v1/reports/transactions/insights/?organization_id={self.org.id}", self.viewer).json()
        self.assertEqual(body["bucket"], "day")
        self.assertEqual(len(body["series"]), 31)
        self.assertEqual(body["totals"]["count"], 3)
        self.assertEqual(body["totals"]["amount_minor"], 4500)
        self.assertEqual(body["totals"]["success_rate"], 66.7)
        self.assertEqual(body["by_rail"][0]["label"], "M-PESA")
        self.assertEqual({s["status"]: s["count"] for s in body["by_status"]}, {"SUCCEEDED": 2, "FAILED": 1})
        failed = self.req("get", f"/api/v1/reports/transactions/insights/?organization_id={self.org.id}&status=FAILED", self.viewer).json()
        self.assertEqual(failed["totals"]["count"], 1)
        weekly = self.req("get", f"/api/v1/reports/transactions/insights/?organization_id={self.org.id}&date_from=2026-01-01", self.viewer).json()
        self.assertEqual(weekly["bucket"], "week")
        pay_in = self.req("get", f"/api/v1/reports/transactions/insights/?organization_id={self.org.id}&transaction_kind=pay_in", self.viewer).json()
        self.assertEqual(pay_in["totals"]["amount_minor"], 100_000)

    def test_dashboard_monthly_success_rate(self):
        body = self.req("get", f"/api/v1/dashboard/insights/?organization_id={self.org.id}", self.viewer).json()
        current = body["monthly"][-1]
        self.assertEqual((current["count"], current["success_rate"]), (3, 66.7))
        self.assertIsNone(body["monthly"][0]["success_rate"])
