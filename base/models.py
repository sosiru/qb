from django.db import models
from django.template.defaultfilters import slugify
from django.utils import timezone

from base.common import TimestampedModel, json_safe
from base.utils import generate_uuid


class PayeeType(models.TextChoices):
    PAYBILL = "PAYBILL", "M-Pesa Paybill"
    TILL = "TILL", "M-Pesa Till"
    MOBILE = "MOBILE", "Mobile Send Money"
    BANK = "BANK", "Bank Account"


class Organization(TimestampedModel):
    class KycStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        VERIFIED = "VERIFIED", "Verified"
        REJECTED = "REJECTED", "Rejected"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True)
    registration_number = models.CharField(max_length=64, blank=True)
    tax_identification_document = models.FileField(upload_to="organization_kyc/tax_identification/", blank=True)
    business_registration_certificate = models.FileField(upload_to="organization_kyc/business_registration/", blank=True)
    kyc_status = models.CharField(max_length=16, choices=KycStatus.choices, default=KycStatus.PENDING)
    default_currency = models.CharField(max_length=3, default="KES")
    push_notifications_enabled = models.BooleanField(default=True)
    sms_notifications_enabled = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class OrganizationMembership(TimestampedModel):
    class Role(models.TextChoices):
        ADMIN = "ADMIN", "Admin"
        MAKER = "MAKER", "Maker"
        CHECKER = "CHECKER", "Checker"
        VIEWER = "VIEWER", "Viewer"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    user = models.ForeignKey("eusers.User", on_delete=models.CASCADE, related_name="organization_memberships")
    organization = models.ForeignKey("base.Organization", on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=16, choices=Role.choices)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "organization"], name="uniq_org_membership"),
        ]


class OrganizationInvite(TimestampedModel):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        ACCEPTED = "ACCEPTED", "Accepted"
        REVOKED = "REVOKED", "Revoked"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    organization = models.ForeignKey("base.Organization", on_delete=models.CASCADE, related_name="invites")
    invited_by = models.ForeignKey("eusers.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="sent_organization_invites")
    email = models.EmailField()
    role = models.CharField(max_length=16, choices=OrganizationMembership.Role.choices)
    token = models.CharField(max_length=96, unique=True, db_index=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    expires_at = models.DateTimeField()
    accepted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "email"],
                condition=models.Q(status="PENDING"),
                name="uniq_pending_org_invite_email",
            ),
        ]


class IdempotencyRecord(TimestampedModel):
    class Status(models.TextChoices):
        PROCESSING = "PROCESSING", "Processing"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    user = models.ForeignKey("eusers.User", on_delete=models.CASCADE, null=True, blank=True, related_name="idempotency_records")
    key = models.CharField(max_length=128)
    method = models.CharField(max_length=12)
    path = models.CharField(max_length=255)
    request_hash = models.CharField(max_length=64)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PROCESSING)
    response_status = models.PositiveSmallIntegerField(null=True, blank=True)
    response_body = models.JSONField(default=dict, blank=True)
    locked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "key", "method", "path"], name="uniq_user_idempotency_scope"),
        ]

    def save(self, *args, **kwargs):
        self.response_body = json_safe(self.response_body or {})
        super().save(*args, **kwargs)


class TransactionEvent(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    aggregate_type = models.CharField(max_length=64, db_index=True)
    aggregate_id = models.UUIDField(db_index=True)
    event_type = models.CharField(max_length=64)
    from_status = models.CharField(max_length=32, blank=True)
    to_status = models.CharField(max_length=32, blank=True)
    actor = models.ForeignKey("eusers.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="transaction_events")
    microservice_request_id = models.CharField(max_length=120, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["aggregate_type", "aggregate_id", "created_at"], name="tx_event_aggregate_created"),
        ]

    def save(self, *args, **kwargs):
        self.payload = json_safe(self.payload or {})
        super().save(*args, **kwargs)


class ReconciliationException(TimestampedModel):
    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        INVESTIGATING = "INVESTIGATING", "Investigating"
        RESOLVED = "RESOLVED", "Resolved"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    source = models.CharField(max_length=64)
    reference = models.CharField(max_length=120)
    internal_reference = models.CharField(max_length=120, blank=True)
    expected_amount_minor = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    actual_amount_minor = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default="KES")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.OPEN)
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "reference"], name="uniq_reconciliation_source_reference"),
        ]

    def save(self, *args, **kwargs):
        self.details = json_safe(self.details or {})
        super().save(*args, **kwargs)


class PayeePreset(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    label = models.CharField(max_length=255, unique=True)
    payee_type = models.CharField(max_length=16, choices=PayeeType.choices)
    paybill_number = models.CharField(max_length=20, blank=True)
    till_number = models.CharField(max_length=20, blank=True)
    expense_category = models.CharField(max_length=64, default="general")
    active = models.BooleanField(default=True)


class ExpenseCategoryManager(models.Manager):
    def get_by_natural_key(self, slug):
        return self.get(slug=slug)


class ExpenseCategory(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    name = models.CharField(max_length=64, unique=True)
    slug = models.SlugField(max_length=64, unique=True, blank=True)
    description = models.CharField(max_length=255, blank=True)
    category_type = models.CharField(max_length=32, default="PAYMENT")
    icon = models.CharField(max_length=64, blank=True)
    display_order = models.PositiveIntegerField(default=1000)
    active = models.BooleanField(default=True)
    is_system_defined = models.BooleanField(default=True)

    # Migrations seed these rows with random ids, so fixtures refer to them by slug (see base/fixtures.py).
    objects = ExpenseCategoryManager()

    class Meta:
        ordering = ["display_order", "name", "created_at"]

    def __str__(self):
        return self.name

    def natural_key(self):
        return (self.slug,)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name).replace("-", "_")
        super().save(*args, **kwargs)


class Bank(TimestampedModel):
    """A Kenyan bank and the M-PESA paybill that credits its customers' accounts.

    Bank payouts go to `paybill_number` with the customer's account number as the account
    reference, so users only pick the bank (by `code`, the CBK bank code) and type the account
    number. Only banks with a verified paybill are routable (see base.banks.resolve_bank_destination).
    """

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    name = models.CharField(max_length=120)
    short_name = models.CharField(max_length=60, blank=True, default="")
    code = models.CharField(max_length=20, unique=True, help_text="CBK bank code, e.g. 01 for KCB")
    paybill_number = models.CharField(max_length=12, blank=True, default="")
    paybill_verified = models.BooleanField(default=False, help_text="Paybill confirmed from the bank's official source")
    account_format = models.CharField(max_length=120, blank=True, default="", help_text="What goes in the M-PESA account field")
    account_min_length = models.PositiveSmallIntegerField(null=True, blank=True)
    account_max_length = models.PositiveSmallIntegerField(null=True, blank=True)
    source_url = models.URLField(max_length=300, blank=True, default="")
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name", "code"]

    def __str__(self):
        return f"{self.name} ({self.code})"

    @property
    def routable(self):
        return bool(self.active and self.paybill_number and self.paybill_verified)


class Payee(TimestampedModel):
    PayeeType = PayeeType

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    user = models.ForeignKey("eusers.User", on_delete=models.CASCADE, null=True, blank=True, related_name="payees")
    organization = models.ForeignKey(
        "base.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="payees",
    )
    preset = models.ForeignKey(
        "base.PayeePreset",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payees",
    )
    payee_type = models.CharField(max_length=16, choices=PayeeType.choices)
    label = models.CharField(max_length=255)
    account_reference = models.CharField(max_length=120, blank=True)
    phone_number = models.CharField(max_length=20, blank=True)
    paybill_number = models.CharField(max_length=20, blank=True)
    till_number = models.CharField(max_length=20, blank=True)
    bank_name = models.CharField(max_length=120, blank=True)
    bank_code = models.CharField(max_length=20, blank=True)
    account_number = models.CharField(max_length=40, blank=True)
    expense_category = models.CharField(max_length=64, default="general")
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.label


class PaymentSchedule(TimestampedModel):
    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    payee = models.ForeignKey("base.Payee", on_delete=models.CASCADE, related_name="schedules")
    amount_minor = models.DecimalField(max_digits=14, decimal_places=2)
    day_of_month = models.PositiveSmallIntegerField()
    interval_months = models.PositiveSmallIntegerField(default=1)
    next_due_date = models.DateField(default=timezone.localdate)
    requires_approval = models.BooleanField(default=False)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(day_of_month__gte=1) & models.Q(day_of_month__lte=31),
                name="schedule_day_between_1_31",
            ),
            models.CheckConstraint(
                condition=models.Q(interval_months__gte=1),
                name="schedule_interval_months_gte_1",
            ),
        ]


class PaymentBatch(TimestampedModel):
    class BatchKind(models.TextChoices):
        INDIVIDUAL_MONTHLY = "INDIVIDUAL_MONTHLY", "Individual Monthly"
        INDIVIDUAL_ADHOC = "INDIVIDUAL_ADHOC", "Individual Ad Hoc"
        CORPORATE_UPLOAD = "CORPORATE_UPLOAD", "Corporate Upload"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        PENDING_APPROVAL = "PENDING_APPROVAL", "Pending Approval"
        APPROVED = "APPROVED", "Approved"
        REJECTED = "REJECTED", "Rejected"
        PROCESSING = "PROCESSING", "Processing"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        PARTIAL = "PARTIAL", "Partial"
        FAILED = "FAILED", "Failed"

    class PaymentMode(models.TextChoices):
        WALLET = "WALLET", "Wallet"
        STK = "STK", "STK Push"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    batch_kind = models.CharField(max_length=32, choices=BatchKind.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    payment_mode = models.CharField(max_length=10, choices=PaymentMode.choices)
    user = models.ForeignKey("eusers.User", on_delete=models.CASCADE, null=True, blank=True, related_name="payment_batches")
    organization = models.ForeignKey(
        "base.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="payment_batches",
    )
    scheduled_for = models.DateField()
    description = models.CharField(max_length=255, blank=True)
    source_file_name = models.CharField(max_length=255, blank=True)
    total_amount_minor = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    fee_amount_minor = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    submitted_by = models.ForeignKey(
        "eusers.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="submitted_batches",
    )
    approved_by = models.ForeignKey(
        "eusers.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_batches",
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        # Hot reads: batch lists (newest first) per user / organisation and pending-approval counts.
        indexes = [
            models.Index(fields=["user", "-created_at"], name="base_batch_user_created_idx"),
            models.Index(fields=["organization", "-created_at"], name="base_batch_org_created_idx"),
            models.Index(fields=["organization", "status"], name="base_batch_org_status_idx"),
        ]

    def save(self, *args, **kwargs):
        self.metadata = json_safe(self.metadata or {})
        super().save(*args, **kwargs)

    def recalculate_totals(self):
        total = self.instructions.aggregate(total=models.Sum("amount_minor"))["total"] or 0
        self.total_amount_minor = total
        self.save(update_fields=["total_amount_minor", "updated_at"])


class PaymentInstruction(TimestampedModel):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        FAILED = "FAILED", "Failed"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    batch = models.ForeignKey("base.PaymentBatch", on_delete=models.CASCADE, related_name="instructions")
    payee = models.ForeignKey("base.Payee", on_delete=models.SET_NULL, null=True, blank=True, related_name="instructions")
    recipient_name = models.CharField(max_length=255)
    recipient_type = models.CharField(max_length=16, choices=Payee.PayeeType.choices)
    destination = models.JSONField(default=dict)
    amount_minor = models.DecimalField(max_digits=14, decimal_places=2)
    fee_amount_minor = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    category = models.CharField(max_length=64, default="general")
    external_reference = models.CharField(max_length=120, blank=True)
    microservice_request_id = models.CharField(max_length=120, blank=True)
    microservice_response = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    failure_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        # Transactions, dashboard activity and reports list instructions newest first, per batch or by status.
        indexes = [
            models.Index(fields=["batch", "-created_at"], name="base_instr_batch_created_idx"),
            models.Index(fields=["status", "-created_at"], name="base_instr_status_created_idx"),
        ]

    def save(self, *args, **kwargs):
        self.destination = json_safe(self.destination or {})
        self.microservice_response = json_safe(self.microservice_response or {})
        super().save(*args, **kwargs)


class OutboxEvent(TimestampedModel):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        PROCESSING = "PROCESSING", "Processing"
        DONE = "DONE", "Done"
        FAILED = "FAILED", "Failed"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    topic = models.CharField(max_length=64, db_index=True)
    aggregate_type = models.CharField(max_length=64)
    aggregate_id = models.UUIDField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    last_error = models.CharField(max_length=255, blank=True)
    payload = models.JSONField(default=dict, blank=True)

    def save(self, *args, **kwargs):
        self.payload = json_safe(self.payload or {})
        super().save(*args, **kwargs)


class CircuitBreakerState(TimestampedModel):
    class Status(models.TextChoices):
        CLOSED = "CLOSED", "Closed"
        OPEN = "OPEN", "Open"
        HALF_OPEN = "HALF_OPEN", "Half Open"

    id = models.UUIDField(primary_key=True, default=generate_uuid, editable=False)
    name = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.CLOSED)
    failure_count = models.PositiveIntegerField(default=0)
    opened_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=255, blank=True)
