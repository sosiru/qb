from django.db import models

from base.common import TimestampedModel, json_safe
from base.utils import generate_uuid


class Department(TimestampedModel):
    """A cost centre inside an organisation, with an optional monthly spending budget."""

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    organization = models.ForeignKey("base.Organization", on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=32, blank=True)
    monthly_budget_minor = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    alert_threshold_pct = models.PositiveSmallIntegerField(default=80)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="uniq_department_name_per_org"),
        ]

    def __str__(self):
        return self.name


class PayeeDepartment(TimestampedModel):
    """Optional department for a payee (kept beside base.Payee so the payee table is untouched)."""

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    payee = models.OneToOneField("base.Payee", on_delete=models.CASCADE, related_name="department_link")
    department = models.ForeignKey("corporate.Department", on_delete=models.CASCADE, related_name="payee_links")


class DepartmentBudgetAlert(TimestampedModel):
    """One row per department, month and threshold crossed, so each alert is sent only once."""

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    department = models.ForeignKey("corporate.Department", on_delete=models.CASCADE, related_name="budget_alerts")
    month = models.DateField()
    threshold_pct = models.PositiveSmallIntegerField()
    spent_minor = models.DecimalField(max_digits=14, decimal_places=2, default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["department", "month", "threshold_pct"], name="uniq_department_alert_month"),
        ]


class ApprovalPolicy(TimestampedModel):
    """Maker-checker rule: batches in [min_amount_minor, max_amount_minor] need `required_approvals` approvers."""

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    organization = models.ForeignKey("base.Organization", on_delete=models.CASCADE, related_name="approval_policies")
    name = models.CharField(max_length=120)
    min_amount_minor = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    max_amount_minor = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    required_approvals = models.PositiveSmallIntegerField(default=1)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["min_amount_minor", "name"]


class BatchApproval(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    batch = models.ForeignKey("base.PaymentBatch", on_delete=models.CASCADE, related_name="approvals")
    approver = models.ForeignKey("eusers.User", on_delete=models.CASCADE, related_name="batch_approvals")
    policy = models.ForeignKey("corporate.ApprovalPolicy", on_delete=models.SET_NULL, null=True, blank=True, related_name="approvals")
    policy_name = models.CharField(max_length=120, blank=True)
    required_approvals = models.PositiveSmallIntegerField(default=1)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["batch", "approver"], name="uniq_batch_approver"),
        ]


class ScheduledReport(TimestampedModel):
    class ReportType(models.TextChoices):
        STATEMENT = "statement", "Statement"
        PAY_OUT = "pay_out", "Pay-outs"
        PAY_IN = "pay_in", "Pay-ins"
        BY_CATEGORY = "by_category", "Spend by category"
        BY_DEPARTMENT = "by_department", "Spend by department"
        BY_PAYEE = "by_payee", "Spend by payee"

    class FileFormat(models.TextChoices):
        CSV = "CSV", "CSV"
        PDF = "PDF", "PDF"

    class Frequency(models.TextChoices):
        WEEKLY = "WEEKLY", "Weekly"
        MONTHLY = "MONTHLY", "Monthly"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    organization = models.ForeignKey("base.Organization", on_delete=models.CASCADE, null=True, blank=True, related_name="scheduled_reports")
    owner = models.ForeignKey("eusers.User", on_delete=models.CASCADE, related_name="scheduled_reports")
    name = models.CharField(max_length=120)
    report_type = models.CharField(max_length=20, choices=ReportType.choices, default=ReportType.STATEMENT)
    file_format = models.CharField(max_length=4, choices=FileFormat.choices, default=FileFormat.CSV)
    frequency = models.CharField(max_length=10, choices=Frequency.choices, default=Frequency.MONTHLY)
    recipients = models.JSONField(default=list, blank=True)
    active = models.BooleanField(default=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    next_run_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["name", "created_at"]

    def save(self, *args, **kwargs):
        self.recipients = json_safe(self.recipients or [])
        super().save(*args, **kwargs)
