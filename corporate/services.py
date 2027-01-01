"""Corporate controls: departments and budgets, approval policies, audit trail, reconciliation inbox,
grouped report summaries and scheduled emailed reports.

Access follows base.services: `get_organization_for_user` resolves the organisation (members, or
SUPERADMIN/SERVICE_PROVIDER support access) and `allowed_roles` restricts writes.
"""
import calendar
import csv
import io
import logging
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncMonth
from django.shortcuts import get_object_or_404
from django.utils import timezone

from audit.models import AuditLog
from base.models import (
    ExpenseCategory,
    Organization,
    OrganizationInvite,
    OrganizationMembership,
    Payee,
    PaymentBatch,
    PaymentInstruction,
    PaymentSchedule,
    ReconciliationException,
)
from base.services import (
    PermissionDeniedError,
    ValidationError,
    _instruction_queryset_for_user,
    approve_batch as base_approve_batch,
    get_organization_for_user,
)
from ledger.models import Account, Transaction as LedgerTransaction
from notifications.models import NotificationEvent
from notifications.services import render_branded_email_html

from .models import (
    ApprovalPolicy,
    BatchApproval,
    Department,
    DepartmentBudgetAlert,
    PayeeDepartment,
    ScheduledReport,
)

logger = logging.getLogger(__name__)


class NotFoundError(ValidationError):
    """Mapped to HTTP 404 by the corporate API views."""

ROLE = OrganizationMembership.Role
READ_ROLES = None  # any active member
ADMIN_ONLY = [ROLE.ADMIN]
AUDIT_ROLES = [ROLE.ADMIN, ROLE.CHECKER]
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


# ----------------------------------------------------------------------------- helpers


def minor(value):
    """Decimal minor units -> int when whole (cents are always whole), else float."""
    amount = Decimal(str(value or "0"))
    if amount == amount.to_integral_value():
        return int(amount)
    return float(amount)


def parse_minor(value, field, *, allow_null=False, minimum=Decimal("0")):
    if value is None or value == "":
        if allow_null:
            return None
        raise ValidationError(f"{field} is required.")
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise ValidationError(f"{field} must be a number (minor units).")
    if amount < minimum:
        raise ValidationError(f"{field} must be at least {minimum}.")
    return amount


def parse_int(value, field, *, minimum=None, maximum=None):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValidationError(f"{field} must be a whole number.")
    if minimum is not None and number < minimum or maximum is not None and number > maximum:
        raise ValidationError(f"{field} must be between {minimum} and {maximum}.")
    return number


def parse_bool(value, default=None):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def parse_date(value, field):
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValidationError(f"{field} must use the format YYYY-MM-DD.")


def paginate(queryset, params):
    try:
        page = max(int(params.get("page") or 1), 1)
        page_size = min(max(int(params.get("page_size") or DEFAULT_PAGE_SIZE), 1), MAX_PAGE_SIZE)
    except (TypeError, ValueError):
        raise ValidationError("page and page_size must be whole numbers.")
    count = queryset.count()
    start = (page - 1) * page_size
    return list(queryset[start : start + page_size]), count, page, page_size


def month_start(target=None):
    target = target or timezone.localdate()
    return target.replace(day=1)


def add_months(target, months):
    index = target.month - 1 + months
    year = target.year + index // 12
    month = index % 12 + 1
    return target.replace(year=year, month=month, day=min(target.day, calendar.monthrange(year, month)[1]))


def category_label(slug):
    if not slug:
        return "Uncategorised"
    category = ExpenseCategory.objects.filter(slug=slug).first()
    return category.name if category else str(slug).replace("_", " ").title()


def org_admin_users(organization):
    return [
        membership.user
        for membership in OrganizationMembership.objects.select_related("user").filter(
            organization=organization, role=ROLE.ADMIN, is_active=True, user__is_active=True
        )
    ]


AUDIT_DESCRIPTIONS = {
    "department.created": "Created department {name}.",
    "department.updated": "Updated department {name}: {fields}.",
    "department.deleted": "Deleted department {name}.",
    "department.budget_alert": "{name} reached {threshold_pct}% of its monthly budget.",
    "approval_policy.created": "Created approval policy {name} ({required_approvals} approvals).",
    "approval_policy.updated": "Updated approval policy {name}: {fields}.",
    "approval_policy.deleted": "Deleted approval policy {name}.",
    "batch.approval_recorded": "Approved {batch_description} ({approvals_received} of {approvals_required} approvals).",
    "reconciliation.resolved": "Resolved reconciliation exception {reference}: {note}",
    "scheduled_report.created": "Scheduled report {name} ({frequency}).",
    "scheduled_report.updated": "Updated scheduled report {name}: {fields}.",
    "scheduled_report.deleted": "Deleted scheduled report {name}.",
}


def audit(actor, action, target_type, target_id, organization=None, **metadata):
    if organization is not None:
        metadata.setdefault("organization_id", str(organization.id))
        metadata.setdefault("organization_name", organization.name)
    context = {key: (", ".join(map(str, value)) if isinstance(value, (list, tuple)) else value) for key, value in metadata.items()}
    try:
        description = AUDIT_DESCRIPTIONS.get(action, "").format(**context)
    except (KeyError, IndexError, ValueError):
        description = ""
    return AuditLog.objects.create(actor=actor, action=action, target_type=target_type, target_id=target_id,
                                   description=description, metadata=metadata)


def in_app_notify(user, title, body, *, event_type="BUDGET_ALERT", severity="warning", cta_url="", badge="Budget"):
    now = timezone.now()
    return NotificationEvent.objects.create(
        user=user,
        template=None,
        channel="IN_APP",
        event_type=event_type,
        status=NotificationEvent.Status.SENT,
        scheduled_for=now,
        sent_at=now,
        unique_identifier=str(uuid.uuid4()),
        recipients=[str(user.id)],
        context={"title": title, "body": body, "badge": badge, "severity": severity, "cta_label": "Open budgets", "cta_url": cta_url},
    )


# ----------------------------------------------------------------------------- departments


def spend_filter():
    """Money that has left, or is leaving, the wallet: succeeded lines plus lines of released batches still in flight."""
    return Q(status=PaymentInstruction.Status.SUCCEEDED) | Q(
        status=PaymentInstruction.Status.PENDING,
        batch__status__in=[PaymentBatch.Status.APPROVED, PaymentBatch.Status.PROCESSING],
    )


def department_spend_map(organization, start=None):
    start = start or month_start()
    end = add_months(start, 1)
    rows = (
        PaymentInstruction.objects.filter(
            batch__organization=organization,
            payee__department_link__department__organization=organization,
            created_at__date__gte=start,
            created_at__date__lt=end,
        )
        .filter(spend_filter())
        .values("payee__department_link__department_id")
        .annotate(total=Sum("amount_minor"))
    )
    return {row["payee__department_link__department_id"]: row["total"] or Decimal("0") for row in rows}


def budget_figures(department, spent):
    budget = department.monthly_budget_minor or Decimal("0")
    if budget <= 0:
        return 0.0, "OK"
    pct = float(spent) / float(budget) * 100
    if pct >= 100:
        status = "OVER"
    elif pct >= department.alert_threshold_pct:
        status = "WARNING"
    else:
        status = "OK"
    return round(pct, 1), status


def serialize_department(department, spent=None, payee_count=None):
    if spent is None:
        spent = department_spend_map(department.organization).get(department.id, Decimal("0"))
    if payee_count is None:
        payee_count = department.payee_links.count()
    utilisation, status = budget_figures(department, spent)
    return {
        "id": str(department.id),
        "organization_id": str(department.organization_id),
        "name": department.name,
        "code": department.code,
        "monthly_budget_minor": minor(department.monthly_budget_minor),
        "alert_threshold_pct": department.alert_threshold_pct,
        "active": department.active,
        "spent_this_month_minor": minor(spent),
        "remaining_minor": minor(max((department.monthly_budget_minor or 0) - spent, 0)),
        "utilisation_pct": utilisation,
        "budget_status": status,
        "payee_count": payee_count,
        "created_at": department.created_at.isoformat(),
    }


def serialize_departments(organization, departments):
    spend = department_spend_map(organization)
    counts = dict(
        PayeeDepartment.objects.filter(department__in=departments).values("department_id").annotate(n=Count("id")).values_list("department_id", "n")
    )
    return [serialize_department(d, spend.get(d.id, Decimal("0")), counts.get(d.id, 0)) for d in departments]


def list_departments(user, organization_id, filters=None):
    organization = get_organization_for_user(user, organization_id)
    queryset = Department.objects.filter(organization=organization)
    active = parse_bool((filters or {}).get("active"))
    if active is not None:
        queryset = queryset.filter(active=active)
    return organization, list(queryset.order_by("name"))


def _department_fields(payload, department=None):
    fields = {}
    if "name" in payload or department is None:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValidationError("name is required.")
        fields["name"] = name[:120]
    if "code" in payload:
        fields["code"] = str(payload.get("code") or "").strip().upper()[:32]
    if "monthly_budget_minor" in payload:
        fields["monthly_budget_minor"] = parse_minor(payload.get("monthly_budget_minor"), "monthly_budget_minor")
    if "alert_threshold_pct" in payload:
        fields["alert_threshold_pct"] = parse_int(payload.get("alert_threshold_pct"), "alert_threshold_pct", minimum=1, maximum=100)
    if "active" in payload:
        fields["active"] = bool(parse_bool(payload.get("active"), default=True))
    return fields


def create_department(user, organization_id, payload):
    organization = get_organization_for_user(user, organization_id, allowed_roles=ADMIN_ONLY)
    fields = _department_fields(payload)
    if Department.objects.filter(organization=organization, name__iexact=fields["name"]).exists():
        raise ValidationError("A department with this name already exists.")
    department = Department.objects.create(organization=organization, **fields)
    audit(user, "department.created", "department", department.id, organization, name=department.name,
          monthly_budget_minor=department.monthly_budget_minor)
    return department


def get_department(user, organization_id, department_id, allowed_roles=None):
    organization = get_organization_for_user(user, organization_id, allowed_roles=allowed_roles)
    department = Department.objects.filter(organization=organization, id=department_id).first()
    if not department:
        raise NotFoundError("Department not found.")
    return department


def update_department(user, organization_id, department_id, payload):
    department = get_department(user, organization_id, department_id, allowed_roles=ADMIN_ONLY)
    fields = _department_fields(payload, department)
    if "name" in fields and Department.objects.filter(organization=department.organization, name__iexact=fields["name"]).exclude(id=department.id).exists():
        raise ValidationError("A department with this name already exists.")
    for key, value in fields.items():
        setattr(department, key, value)
    if fields:
        department.save()
        audit(user, "department.updated", "department", department.id, department.organization, name=department.name, fields=sorted(fields))
    return department


def delete_department(user, organization_id, department_id):
    department = get_department(user, organization_id, department_id, allowed_roles=ADMIN_ONLY)
    organization, name, department_pk = department.organization, department.name, department.id
    department.delete()  # payee links cascade; payees themselves are kept
    audit(user, "department.deleted", "department", department_pk, organization, name=name)
    return department_pk


# payee <-> department ------------------------------------------------------------------

_UNSET = object()


def resolve_payee_department(user, organization_id, department_id):
    """Validate a department_id from a payee payload. Returns a Department, or None to clear it."""
    if department_id in (None, "", "null"):
        return None
    if not organization_id:
        raise ValidationError("Only organisation payees can belong to a department.")
    try:
        uuid.UUID(str(department_id))
    except ValueError:
        raise ValidationError("department_id is not valid.")
    department = Department.objects.filter(id=department_id, organization_id=organization_id).first()
    if not department:
        raise ValidationError("Department not found in this organisation.")
    if not department.active:
        raise ValidationError("This department is inactive.")
    return department


def assign_payee_department(payee, department):
    if department is None:
        PayeeDepartment.objects.filter(payee=payee).delete()
        return None
    if department.organization_id != payee.organization_id:
        raise ValidationError("Department not found in this organisation.")
    PayeeDepartment.objects.update_or_create(payee=payee, defaults={"department": department})
    return department


def payee_department_fields(payee):
    link = PayeeDepartment.objects.select_related("department").filter(payee_id=payee.id).first() if payee.organization_id else None
    return {
        "department_id": str(link.department_id) if link else None,
        "department_name": link.department.name if link else None,
    }


# budget alerts -------------------------------------------------------------------------


def check_department_budget_alerts(department, start=None):
    """Notify org admins the first time this month the department crosses its alert threshold and 100%."""
    if not department.active or (department.monthly_budget_minor or 0) <= 0:
        return []
    start = start or month_start()
    spent = department_spend_map(department.organization, start).get(department.id, Decimal("0"))
    pct, _ = budget_figures(department, spent)
    created = []
    for threshold in sorted({department.alert_threshold_pct, 100}):
        if pct < threshold:
            continue
        alert, is_new = DepartmentBudgetAlert.objects.get_or_create(
            department=department, month=start, threshold_pct=threshold, defaults={"spent_minor": spent}
        )
        if not is_new:
            continue
        created.append(alert)
        over = threshold >= 100
        title = f"{department.name} is over budget" if over else f"{department.name} has used {threshold}% of its budget"
        body = (
            f"{department.name} has spent KES {spent / 100:,.0f} of its KES {department.monthly_budget_minor / 100:,.0f} "
            f"monthly budget ({pct:.0f}%) in {start:%B %Y}."
        )
        frontend = getattr(settings, "FRONTEND_BASE_URL", "")
        for admin in org_admin_users(department.organization):
            in_app_notify(admin, title, body, severity="critical" if over else "warning",
                          cta_url=f"{frontend}/departments" if frontend else "")
        audit(None, "department.budget_alert", "department", department.id, department.organization,
              name=department.name, threshold_pct=threshold, spent_minor=spent, month=start.isoformat())
    return created


def check_budget_alerts_for_instruction(instruction):
    if not instruction.payee_id:
        return []
    link = PayeeDepartment.objects.select_related("department__organization").filter(payee_id=instruction.payee_id).first()
    if not link:
        return []
    instruction_month = month_start(timezone.localtime(instruction.created_at).date() if instruction.created_at else None)
    if instruction_month != month_start():
        return []
    return check_department_budget_alerts(link.department)


# ----------------------------------------------------------------------------- approval policies


def serialize_policy(policy):
    return {
        "id": str(policy.id),
        "organization_id": str(policy.organization_id),
        "name": policy.name,
        "min_amount_minor": minor(policy.min_amount_minor),
        "max_amount_minor": minor(policy.max_amount_minor) if policy.max_amount_minor is not None else None,
        "required_approvals": policy.required_approvals,
        "active": policy.active,
        "created_at": policy.created_at.isoformat(),
    }


def list_policies(user, organization_id):
    organization = get_organization_for_user(user, organization_id)
    return list(ApprovalPolicy.objects.filter(organization=organization).order_by("min_amount_minor", "name"))


def _policy_fields(payload, policy=None):
    fields = {}
    if "name" in payload or policy is None:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValidationError("name is required.")
        fields["name"] = name[:120]
    if "min_amount_minor" in payload or policy is None:
        fields["min_amount_minor"] = parse_minor(payload.get("min_amount_minor") or 0, "min_amount_minor")
    if "max_amount_minor" in payload:
        fields["max_amount_minor"] = parse_minor(payload.get("max_amount_minor"), "max_amount_minor", allow_null=True)
    if "required_approvals" in payload or policy is None:
        fields["required_approvals"] = parse_int(payload.get("required_approvals") or 1, "required_approvals", minimum=1, maximum=5)
    if "active" in payload:
        fields["active"] = bool(parse_bool(payload.get("active"), default=True))
    low = fields.get("min_amount_minor", policy.min_amount_minor if policy else Decimal("0"))
    high = fields["max_amount_minor"] if "max_amount_minor" in fields else (policy.max_amount_minor if policy else None)
    if high is not None and high < low:
        raise ValidationError("max_amount_minor must be greater than or equal to min_amount_minor.")
    return fields


def create_policy(user, organization_id, payload):
    organization = get_organization_for_user(user, organization_id, allowed_roles=ADMIN_ONLY)
    policy = ApprovalPolicy.objects.create(organization=organization, **_policy_fields(payload))
    audit(user, "approval_policy.created", "approval_policy", policy.id, organization, name=policy.name,
          required_approvals=policy.required_approvals, min_amount_minor=policy.min_amount_minor)
    return policy


def get_policy(user, organization_id, policy_id, allowed_roles=None):
    organization = get_organization_for_user(user, organization_id, allowed_roles=allowed_roles)
    policy = ApprovalPolicy.objects.filter(organization=organization, id=policy_id).first()
    if not policy:
        raise NotFoundError("Approval policy not found.")
    return policy


def update_policy(user, organization_id, policy_id, payload):
    policy = get_policy(user, organization_id, policy_id, allowed_roles=ADMIN_ONLY)
    fields = _policy_fields(payload, policy)
    for key, value in fields.items():
        setattr(policy, key, value)
    if fields:
        policy.save()
        audit(user, "approval_policy.updated", "approval_policy", policy.id, policy.organization, name=policy.name, fields=sorted(fields))
    return policy


def delete_policy(user, organization_id, policy_id):
    policy = get_policy(user, organization_id, policy_id, allowed_roles=ADMIN_ONLY)
    organization, name, policy_pk = policy.organization, policy.name, policy.id
    policy.delete()
    audit(user, "approval_policy.deleted", "approval_policy", policy_pk, organization, name=name)
    return policy_pk


def matching_policy(organization_id, amount_minor):
    """The strictest active policy whose band contains the batch amount (base amount, before fees)."""
    if not organization_id:
        return None
    return (
        ApprovalPolicy.objects.filter(organization_id=organization_id, active=True, min_amount_minor__lte=amount_minor)
        .filter(Q(max_amount_minor__isnull=True) | Q(max_amount_minor__gte=amount_minor))
        .order_by("-required_approvals", "-min_amount_minor")
        .first()
    )


def approval_state(batch):
    approvals = list(BatchApproval.objects.select_related("approver").filter(batch=batch))
    if approvals and batch.status != PaymentBatch.Status.PENDING_APPROVAL:
        # Released batches keep the rule they were approved under.
        last = approvals[-1]
        required, policy_name = last.required_approvals, last.policy_name or None
    else:
        policy = matching_policy(batch.organization_id, batch.total_amount_minor)
        required, policy_name = (policy.required_approvals, policy.name) if policy else (1, None)
    approvers = [a.approver.full_name or a.approver.phone_number for a in approvals]
    if not approvals and batch.approved_by_id:
        approvers = [batch.approved_by.full_name or batch.approved_by.phone_number]
    return {
        "approvals_required": required,
        "approvals_received": len(approvers),
        "approvers": approvers,
        "policy_name": policy_name,
    }


@transaction.atomic
def approve_batch_with_policy(user, batch_id):
    """Record one approval. The batch is released (base approve_batch) once the matching policy is satisfied.

    No matching policy -> one approval releases it, exactly like before. With a policy, approvers must be
    distinct and the maker who submitted the batch cannot approve it.
    """
    batch = get_object_or_404(PaymentBatch.objects.select_for_update().select_related("organization"), id=batch_id)
    if not batch.organization_id:
        batch = base_approve_batch(user, batch_id)
        BatchApproval.objects.get_or_create(batch=batch, approver=user, defaults={"required_approvals": 1})
        return batch
    get_organization_for_user(user, batch.organization_id, allowed_roles=[ROLE.ADMIN, ROLE.CHECKER])
    if batch.status != PaymentBatch.Status.PENDING_APPROVAL:
        raise ValidationError("Only pending approval batches can be approved.")
    policy = matching_policy(batch.organization_id, batch.total_amount_minor)
    required = policy.required_approvals if policy else 1
    if policy and batch.submitted_by_id == user.id:
        raise PermissionDeniedError("You submitted this batch, so another approver must approve it.")
    if BatchApproval.objects.filter(batch=batch, approver=user).exists():
        raise ValidationError("You have already approved this batch. It is waiting for another approver.")
    BatchApproval.objects.create(
        batch=batch, approver=user, policy=policy, policy_name=policy.name if policy else "", required_approvals=required
    )
    received = BatchApproval.objects.filter(batch=batch).count()
    if received >= required:
        return base_approve_batch(user, batch_id)

    history = list((batch.metadata or {}).get("approval_history") or [])
    history.append({"action": "APPROVAL_RECORDED", "actor_user_id": str(user.id), "at": timezone.now().isoformat(),
                    "approvals_received": received, "approvals_required": required})
    batch.metadata["approval_history"] = history
    batch.save(update_fields=["metadata", "updated_at"])
    audit(user, "batch.approval_recorded", "batch", batch.id, batch.organization, batch_description=batch.description,
          approvals_received=received, approvals_required=required, policy_name=policy.name if policy else "")
    return batch


def decorate_approval_queue(queue):
    batches = {
        str(b.id): b
        for b in PaymentBatch.objects.select_related("approved_by").filter(id__in=[item["batch_id"] for item in queue])
    }
    for item in queue:
        batch = batches.get(item["batch_id"])
        if batch:
            item.update(approval_state(batch))
    return queue


# ----------------------------------------------------------------------------- audit trail


def org_audit_queryset(organization):
    related = (
        Q(target_id=organization.id)
        | Q(metadata__organization_id=str(organization.id))
        | Q(target_id__in=Payee.objects.filter(organization=organization).values("id"))
        | Q(target_id__in=PaymentBatch.objects.filter(organization=organization).values("id"))
        | Q(target_id__in=OrganizationMembership.objects.filter(organization=organization).values("id"))
        | Q(target_id__in=OrganizationInvite.objects.filter(organization=organization).values("id"))
        | Q(target_id__in=PaymentSchedule.objects.filter(payee__organization=organization).values("id"))
        | Q(target_id__in=Department.objects.filter(organization=organization).values("id"))
        | Q(target_id__in=ApprovalPolicy.objects.filter(organization=organization).values("id"))
    )
    return AuditLog.objects.select_related("actor").filter(related).exclude(action="http.request")


def filter_audit_queryset(queryset, params):
    term = str(params.get("q") or "").strip()
    if term:
        queryset = queryset.filter(
            Q(description__icontains=term) | Q(action__icontains=term) | Q(actor__full_name__icontains=term)
            | Q(actor__phone_number__icontains=term) | Q(target_type__icontains=term)
        )
    if params.get("action"):
        queryset = queryset.filter(action=str(params["action"]).strip())
    date_from = parse_date(params.get("date_from"), "date_from")
    date_to = parse_date(params.get("date_to"), "date_to")
    if date_from:
        queryset = queryset.filter(created_at__date__gte=date_from)
    if date_to:
        queryset = queryset.filter(created_at__date__lte=date_to)
    return queryset.order_by("-created_at")


def serialize_audit_log(entry):
    return {
        "id": str(entry.id),
        "actor_id": str(entry.actor_id) if entry.actor_id else None,
        "actor_name": (entry.actor.full_name or entry.actor.phone_number) if entry.actor_id else "System",
        "action": entry.action,
        "description": entry.description,
        "target_type": entry.target_type,
        "target_id": str(entry.target_id),
        "metadata": entry.metadata or {},
        "created_at": entry.created_at.isoformat(),
    }


def audit_log_page(base_queryset, params):
    actions = sorted(set(base_queryset.order_by().values_list("action", flat=True).distinct()))
    rows, count, page, page_size = paginate(filter_audit_queryset(base_queryset, params), params)
    return {
        "results": [serialize_audit_log(row) for row in rows],
        "count": count,
        "page": page,
        "page_size": page_size,
        "actions": actions,
    }


def org_audit_logs(user, organization_id, params):
    organization = get_organization_for_user(user, organization_id, allowed_roles=AUDIT_ROLES)
    return audit_log_page(org_audit_queryset(organization), params)


# ----------------------------------------------------------------------------- reconciliation


def reconciliation_queryset(user, organization_id=None, *, write=False):
    """Exceptions carry their owner in `details`: {"organization_id": ...} or {"user_id": ...}."""
    if organization_id:
        organization = get_organization_for_user(user, organization_id, allowed_roles=AUDIT_ROLES if write else None)
        return ReconciliationException.objects.filter(details__organization_id=str(organization.id)), organization
    return ReconciliationException.objects.filter(details__user_id=str(user.id)), None


def serialize_exception(item):
    details = item.details or {}
    resolution = details.get("resolution") or {}
    expected = item.expected_amount_minor
    actual = item.actual_amount_minor
    return {
        "id": str(item.id),
        "source": item.source,
        "reference": item.reference,
        "internal_reference": item.internal_reference,
        "expected_amount_minor": minor(expected) if expected is not None else None,
        "actual_amount_minor": minor(actual) if actual is not None else None,
        "difference_minor": minor((actual or 0) - (expected or 0)) if expected is not None and actual is not None else None,
        "currency": item.currency,
        "status": item.status,
        "reason": details.get("reason", ""),
        "details": details,
        "resolution_note": resolution.get("note", ""),
        "resolved_by_name": resolution.get("resolved_by_name"),
        "resolved_at": resolution.get("resolved_at"),
        "organization_id": details.get("organization_id"),
        "created_at": item.created_at.isoformat(),
    }


def list_reconciliation_exceptions(user, organization_id=None, status=None):
    queryset, _ = reconciliation_queryset(user, organization_id)
    status = str(status or "").strip().upper()
    if status:
        if status not in ReconciliationException.Status.values:
            raise ValidationError("status must be OPEN, INVESTIGATING or RESOLVED.")
        queryset = queryset.filter(status=status)
    counts = dict(queryset.model.objects.filter(pk__in=reconciliation_queryset(user, organization_id)[0].values("pk"))
                  .values("status").annotate(n=Count("id")).values_list("status", "n"))
    return list(queryset.order_by("-created_at")[:200]), {s: counts.get(s, 0) for s in ReconciliationException.Status.values}


@transaction.atomic
def resolve_reconciliation_exception(user, exception_id, payload):
    item = ReconciliationException.objects.select_for_update().filter(id=exception_id).first()
    if not item:
        raise NotFoundError("Reconciliation exception not found.")
    details = dict(item.details or {})
    organization = None
    if details.get("organization_id"):
        organization = get_organization_for_user(user, details["organization_id"], allowed_roles=AUDIT_ROLES)
    elif str(details.get("user_id")) != str(user.id):
        raise PermissionDeniedError("You cannot resolve this exception.")
    if item.status == ReconciliationException.Status.RESOLVED:
        raise ValidationError("This exception is already resolved.")
    note = str(payload.get("note") or "").strip()
    if not note:
        raise ValidationError("note is required.")
    details["resolution"] = {
        "note": note[:1000],
        "resolved_by_id": str(user.id),
        "resolved_by_name": user.full_name or user.phone_number,
        "resolved_at": timezone.now().isoformat(),
    }
    item.details = details
    item.status = ReconciliationException.Status.RESOLVED
    item.save(update_fields=["details", "status", "updated_at"])
    audit(user, "reconciliation.resolved", "reconciliation_exception", item.id, organization,
          reference=item.reference, note=note[:200], **({} if organization else {"user_id": str(user.id)}))
    return item


# ----------------------------------------------------------------------------- report summaries

GROUP_BYS = ("category", "payee", "department", "month", "status")
DIRECTIONS = ("pay_out", "pay_in")


def _report_window(params):
    today = timezone.localdate()
    date_from = parse_date(params.get("date_from"), "date_from") or month_start(add_months(today, -5))
    date_to = parse_date(params.get("date_to"), "date_to") or today
    if date_to < date_from:
        raise ValidationError("date_to must be on or after date_from.")
    return date_from, date_to


def _instruction_status_label(status, batch_status):
    if status == PaymentInstruction.Status.PENDING and batch_status in {PaymentBatch.Status.APPROVED, PaymentBatch.Status.PROCESSING}:
        return "PROCESSING"
    return status


def build_report_summary(user, organization_id, params):
    group_by = str(params.get("group_by") or "category").strip().lower()
    direction = str(params.get("direction") or "pay_out").strip().lower()
    if group_by not in GROUP_BYS:
        raise ValidationError(f"group_by must be one of: {', '.join(GROUP_BYS)}.")
    if direction not in DIRECTIONS:
        raise ValidationError("direction must be pay_out or pay_in.")
    date_from, date_to = _report_window(params)
    status = str(params.get("status") or "").strip().upper()
    rows = []
    if direction == "pay_out":
        if organization_id:
            get_organization_for_user(user, organization_id)
        queryset = _instruction_queryset_for_user(user, organization_id).filter(
            created_at__date__gte=date_from, created_at__date__lte=date_to
        )
        if status:
            queryset = queryset.filter(status=status)
        elif group_by != "status":
            queryset = queryset.filter(status=PaymentInstruction.Status.SUCCEEDED)
        queryset = queryset.order_by()
        sums = {"count": Count("id"), "amount": Sum("amount_minor"), "fees": Sum("fee_amount_minor")}
        if group_by == "category":
            for r in queryset.values("category").annotate(**sums):
                rows.append((r["category"] or "general", category_label(r["category"]), r))
        elif group_by == "payee":
            for r in queryset.values("payee_id", "recipient_name").annotate(**sums):
                rows.append((str(r["payee_id"]) if r["payee_id"] else r["recipient_name"], r["recipient_name"], r))
        elif group_by == "department":
            for r in queryset.values("payee__department_link__department_id", "payee__department_link__department__name").annotate(**sums):
                dept_id = r["payee__department_link__department_id"]
                rows.append((str(dept_id) if dept_id else "unassigned", r["payee__department_link__department__name"] or "Unassigned", r))
        elif group_by == "month":
            for r in queryset.annotate(m=TruncMonth("created_at")).values("m").annotate(**sums):
                rows.append((r["m"].strftime("%Y-%m"), r["m"].strftime("%b %Y"), r))
        else:  # status, folding in-flight lines into PROCESSING
            folded = {}
            for r in queryset.values("status", "batch__status").annotate(**sums):
                key = _instruction_status_label(r["status"], r["batch__status"])
                acc = folded.setdefault(key, {"count": 0, "amount": Decimal("0"), "fees": Decimal("0")})
                acc["count"] += r["count"]
                acc["amount"] += r["amount"] or 0
                acc["fees"] += r["fees"] or 0
            rows = [(key, key.title(), r) for key, r in folded.items()]
    else:
        if group_by in {"payee", "department"}:
            raise ValidationError("Pay-ins can be grouped by category, month or status.")
        if organization_id:
            organization = get_organization_for_user(user, organization_id)
            accounts = Account.objects.filter(organization=organization)
        else:
            accounts = Account.objects.filter(user=user)
        queryset = LedgerTransaction.objects.filter(
            account__in=accounts, direction=LedgerTransaction.Direction.PAY_IN,
            created_at__date__gte=date_from, created_at__date__lte=date_to,
        )
        if status:
            queryset = queryset.filter(status=status)
        elif group_by != "status":
            queryset = queryset.filter(status=LedgerTransaction.Status.COMPLETED)
        queryset = queryset.order_by()
        sums = {"count": Count("id"), "amount": Sum("amount_minor")}
        if group_by == "category":
            for r in queryset.values("transaction_type__name", "transaction_type__simple_name").annotate(**sums):
                rows.append((r["transaction_type__name"], r["transaction_type__simple_name"] or r["transaction_type__name"], r))
        elif group_by == "month":
            for r in queryset.annotate(m=TruncMonth("created_at")).values("m").annotate(**sums):
                rows.append((r["m"].strftime("%Y-%m"), r["m"].strftime("%b %Y"), r))
        else:
            for r in queryset.values("status").annotate(**sums):
                rows.append((r["status"], r["status"].title(), r))

    result_rows = [
        {
            "key": key,
            "label": label,
            "count": r["count"],
            "amount_minor": minor(r.get("amount") or 0),
            "fees_minor": minor(r.get("fees") or 0),
        }
        for key, label, r in rows
    ]
    if group_by == "month":
        result_rows.sort(key=lambda row: row["key"])
    else:
        result_rows.sort(key=lambda row: row["amount_minor"], reverse=True)
    totals = {
        "count": sum(row["count"] for row in result_rows),
        "amount_minor": minor(sum(Decimal(str(row["amount_minor"])) for row in result_rows)),
        "fees_minor": minor(sum(Decimal(str(row["fees_minor"])) for row in result_rows)),
    }
    return {
        "group_by": group_by,
        "direction": direction,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "currency": "KES",
        "rows": result_rows,
        "totals": totals,
    }


def summary_csv(summary):
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([summary["group_by"], "label", "count", "amount_kes", "fees_kes", "amount_minor", "fees_minor"])
    for row in summary["rows"]:
        writer.writerow([row["key"], row["label"], row["count"], f"{row['amount_minor'] / 100:.2f}", f"{row['fees_minor'] / 100:.2f}",
                         row["amount_minor"], row["fees_minor"]])
    totals = summary["totals"]
    writer.writerow(["TOTAL", "", totals["count"], f"{totals['amount_minor'] / 100:.2f}", f"{totals['fees_minor'] / 100:.2f}",
                     totals["amount_minor"], totals["fees_minor"]])
    return buffer.getvalue()


# ----------------------------------------------------------------------------- scheduled reports

PDF_REPORT_TYPES = {ScheduledReport.ReportType.STATEMENT, ScheduledReport.ReportType.PAY_OUT, ScheduledReport.ReportType.PAY_IN}
GROUPED_REPORT_TYPES = {
    ScheduledReport.ReportType.BY_CATEGORY: "category",
    ScheduledReport.ReportType.BY_DEPARTMENT: "department",
    ScheduledReport.ReportType.BY_PAYEE: "payee",
}
SEND_HOUR = 7


def compute_next_run(frequency, after=None):
    """Next send time: Mondays (weekly) or the 1st (monthly), 07:00 local time."""
    after = timezone.localtime(after or timezone.now())
    today = after.date()
    if frequency == ScheduledReport.Frequency.WEEKLY:
        candidate = today + timedelta(days=(7 - today.weekday()) % 7)
    else:
        candidate = today.replace(day=1)
    run = timezone.make_aware(datetime.combine(candidate, time(SEND_HOUR)))
    while run <= after:
        candidate = candidate + timedelta(days=7) if frequency == ScheduledReport.Frequency.WEEKLY else add_months(candidate.replace(day=1), 1)
        run = timezone.make_aware(datetime.combine(candidate, time(SEND_HOUR)))
    return run


def report_period(frequency, run_at=None):
    """The completed period a report covers: the previous 7 days, or the previous calendar month."""
    run_date = timezone.localtime(run_at or timezone.now()).date()
    if frequency == ScheduledReport.Frequency.WEEKLY:
        return run_date - timedelta(days=7), run_date - timedelta(days=1)
    last_month_end = run_date.replace(day=1) - timedelta(days=1)
    return last_month_end.replace(day=1), last_month_end


def serialize_scheduled_report(report):
    return {
        "id": str(report.id),
        "organization_id": str(report.organization_id) if report.organization_id else None,
        "owner_id": str(report.owner_id),
        "owner_name": report.owner.full_name if report.owner_id else None,
        "name": report.name,
        "report_type": report.report_type,
        "report_type_label": report.get_report_type_display(),
        "file_format": report.file_format,
        "frequency": report.frequency,
        "recipients": list(report.recipients or []),
        "active": report.active,
        "last_sent_at": report.last_sent_at.isoformat() if report.last_sent_at else None,
        "next_run_at": report.next_run_at.isoformat() if report.next_run_at else None,
        "last_error": report.last_error,
        "created_at": report.created_at.isoformat(),
    }


def _clean_recipients(value):
    if isinstance(value, str):
        value = [part for part in value.replace(";", ",").split(",")]
    if not isinstance(value, (list, tuple)):
        raise ValidationError("recipients must be a list of email addresses.")
    cleaned = []
    for raw in value:
        email = str(raw or "").strip().lower()
        if not email:
            continue
        try:
            validate_email(email)
        except DjangoValidationError:
            raise ValidationError(f"{email} is not a valid email address.")
        if email not in cleaned:
            cleaned.append(email)
    if not cleaned:
        raise ValidationError("Add at least one recipient email address.")
    if len(cleaned) > 20:
        raise ValidationError("A scheduled report can have at most 20 recipients.")
    return cleaned


def _scheduled_report_fields(payload, report=None):
    fields = {}
    if "name" in payload or report is None:
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ValidationError("name is required.")
        fields["name"] = name[:120]
    if "report_type" in payload or report is None:
        report_type = str(payload.get("report_type") or ScheduledReport.ReportType.STATEMENT).strip().lower()
        if report_type not in ScheduledReport.ReportType.values:
            raise ValidationError(f"report_type must be one of: {', '.join(ScheduledReport.ReportType.values)}.")
        fields["report_type"] = report_type
    if "file_format" in payload or report is None:
        file_format = str(payload.get("file_format") or ScheduledReport.FileFormat.CSV).strip().upper()
        if file_format not in ScheduledReport.FileFormat.values:
            raise ValidationError("file_format must be CSV or PDF.")
        fields["file_format"] = file_format
    if "frequency" in payload or report is None:
        frequency = str(payload.get("frequency") or ScheduledReport.Frequency.MONTHLY).strip().upper()
        if frequency not in ScheduledReport.Frequency.values:
            raise ValidationError("frequency must be WEEKLY or MONTHLY.")
        fields["frequency"] = frequency
    if "recipients" in payload or report is None:
        fields["recipients"] = _clean_recipients(payload.get("recipients") or [])
    if "active" in payload:
        fields["active"] = bool(parse_bool(payload.get("active"), default=True))
    report_type = fields.get("report_type", report.report_type if report else None)
    file_format = fields.get("file_format", report.file_format if report else None)
    if file_format == ScheduledReport.FileFormat.PDF and report_type not in PDF_REPORT_TYPES:
        raise ValidationError("PDF is available for statement, pay_out and pay_in reports; grouped reports are sent as CSV.")
    return fields


def scheduled_reports_queryset(user, organization_id=None, *, write=False):
    if organization_id:
        organization = get_organization_for_user(user, organization_id, allowed_roles=ADMIN_ONLY if write else None)
        return ScheduledReport.objects.select_related("owner", "organization").filter(organization=organization), organization
    return ScheduledReport.objects.select_related("owner").filter(organization__isnull=True, owner=user), None


def create_scheduled_report(user, organization_id, payload):
    _, organization = scheduled_reports_queryset(user, organization_id, write=True)
    fields = _scheduled_report_fields(payload)
    report = ScheduledReport.objects.create(
        organization=organization, owner=user, next_run_at=compute_next_run(fields["frequency"]), **fields
    )
    audit(user, "scheduled_report.created", "scheduled_report", report.id, organization, name=report.name,
          report_type=report.report_type, frequency=report.frequency, **({} if organization else {"user_id": str(user.id)}))
    return report


def get_scheduled_report(user, report_id, *, write=False):
    report = ScheduledReport.objects.select_related("owner", "organization").filter(id=report_id).first()
    if not report:
        raise NotFoundError("Scheduled report not found.")
    if report.organization_id:
        get_organization_for_user(user, report.organization_id, allowed_roles=ADMIN_ONLY if write else None)
    elif report.owner_id != user.id:
        raise PermissionDeniedError("You cannot access this scheduled report.")
    return report


def update_scheduled_report(user, report_id, payload):
    report = get_scheduled_report(user, report_id, write=True)
    fields = _scheduled_report_fields(payload, report)
    for key, value in fields.items():
        setattr(report, key, value)
    if "frequency" in fields or ("active" in fields and fields["active"]):
        report.next_run_at = compute_next_run(report.frequency)
    if fields:
        report.save()
        audit(user, "scheduled_report.updated", "scheduled_report", report.id, report.organization, name=report.name,
              fields=sorted(fields), **({} if report.organization_id else {"user_id": str(user.id)}))
    return report


def delete_scheduled_report(user, report_id):
    report = get_scheduled_report(user, report_id, write=True)
    organization, name, report_pk = report.organization, report.name, report.id
    report.delete()
    audit(user, "scheduled_report.deleted", "scheduled_report", report_pk, organization, name=name,
          **({} if organization else {"user_id": str(user.id)}))
    return report_pk


def render_scheduled_report(report, date_from, date_to):
    """Return (bytes, file_name, mimetype) for one scheduled report run."""
    from reports.services import generate_transaction_statement_pdf  # avoid import cycles at module load

    organization = report.organization
    organization_id = str(organization.id) if organization else None
    stamp = f"{date_from:%Y%m%d}-{date_to:%Y%m%d}"
    slug = report.report_type.replace("_", "-")
    if report.file_format == ScheduledReport.FileFormat.PDF:
        kind = {"statement": "statement", "pay_out": "pay_out", "pay_in": "pay_in"}[report.report_type]
        pdf_bytes, file_name = generate_transaction_statement_pdf(
            report.owner, organization=organization,
            filters={"date_from": date_from.isoformat(), "date_to": date_to.isoformat(), "transaction_kind": kind},
        )
        return pdf_bytes, file_name, "application/pdf"

    if report.report_type in GROUPED_REPORT_TYPES:
        summary = build_report_summary(report.owner, organization_id, {
            "group_by": GROUPED_REPORT_TYPES[report.report_type], "direction": "pay_out",
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
        })
        content = summary_csv(summary)
    else:
        from base.services import build_transaction_summary

        kind = {"statement": "statement", "pay_out": "pay_out", "pay_in": "pay_in"}[report.report_type]
        summary = build_transaction_summary(report.owner, organization_id, {
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(), "transaction_kind": kind,
        })
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["date", "reference", "description", "status", "amount_kes", "fee_kes", "gross_kes"])
        for tx in summary["transactions"]:
            gross = tx.get("gross_amount_minor", tx.get("amount_minor", 0)) or 0
            fee = tx.get("fee_amount_minor", 0) or 0
            base_amount = tx.get("base_amount_minor", gross - fee) or 0
            writer.writerow([tx.get("created_at", ""), tx.get("reference", ""), tx.get("description") or tx.get("recipient_name", ""),
                             tx.get("status", ""), f"{float(base_amount) / 100:.2f}", f"{float(fee) / 100:.2f}", f"{float(gross) / 100:.2f}"])
        content = buffer.getvalue()
    return content.encode("utf-8"), f"quickbills-{slug}-{stamp}.csv", "text/csv"


def send_scheduled_report(report, now=None):
    """Generate one report, email it to its recipients and log a ReportExport. Raises on failure."""
    from reports.models import ReportExport
    from reports.services import record_transaction_export

    now = now or timezone.now()
    if report.organization_id:
        get_organization_for_user(report.owner, report.organization_id)  # owner must still have access
    date_from, date_to = report_period(report.frequency, now)
    content, file_name, mimetype = render_scheduled_report(report, date_from, date_to)
    workspace = report.organization.name if report.organization_id else (report.owner.full_name or report.owner.phone_number)
    message = EmailMultiAlternatives(
        subject=f"{report.name} — {workspace} ({date_from:%d %b} to {date_to:%d %b %Y})",
        body=(
            f"Attached is your scheduled QuickBills report “{report.name}” for {workspace}, "
            f"covering {date_from:%d %b %Y} to {date_to:%d %b %Y}.\n\n"
            "You receive this because you are on the report's recipient list. An admin can change it under Reports > Schedules."
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=list(report.recipients or []),
    )
    message.attach_alternative(
        render_branded_email_html(
            title=report.name,
            badge="Scheduled report",
            intro=(
                f"Attached is your scheduled QuickBills report for {workspace}, "
                f"covering {date_from:%d %b %Y} to {date_to:%d %b %Y}. "
                "You receive this because you are on the report's recipient list. An admin can change it under Reports > Schedules."
            ),
            details=[("Workspace", workspace), ("Period", f"{date_from:%d %b %Y} to {date_to:%d %b %Y}"), ("File", file_name)],
        ),
        "text/html",
    )
    message.attach(file_name, content, mimetype)
    message.send(fail_silently=False)
    export = record_transaction_export(
        report.owner,
        organization=report.organization,
        file_name=file_name,
        file_format=ReportExport.FileFormat.PDF if report.file_format == "PDF" else ReportExport.FileFormat.CSV,
        filters={
            "scheduled_report_id": str(report.id), "report_type": report.report_type,
            "date_from": date_from.isoformat(), "date_to": date_to.isoformat(), "recipients": list(report.recipients or []),
        },
    )
    report.last_sent_at = now
    report.last_error = ""
    report.next_run_at = compute_next_run(report.frequency, now)
    report.save(update_fields=["last_sent_at", "last_error", "next_run_at", "updated_at"])
    return export


def send_due_scheduled_reports(now=None, report_ids=None, force=False):
    now = now or timezone.now()
    queryset = ScheduledReport.objects.select_related("owner", "organization").filter(active=True)
    if report_ids:
        queryset = queryset.filter(id__in=report_ids)
    if not force:
        queryset = queryset.filter(Q(next_run_at__lte=now) | Q(next_run_at__isnull=True))
    sent, failed = [], []
    for report in queryset:
        try:
            sent.append((report, send_scheduled_report(report, now)))
        except Exception as exc:  # one broken report must not stop the others
            logger.exception("scheduled_report.send_failed report_id=%s", report.id)
            report.last_error = str(exc)[:255]
            report.next_run_at = compute_next_run(report.frequency, now)
            report.save(update_fields=["last_error", "next_run_at", "updated_at"])
            failed.append((report, exc))
    return sent, failed


def active_organizations():
    """Organisations considered active: KYC not rejected and at least one active member."""
    return Organization.objects.exclude(kyc_status=Organization.KycStatus.REJECTED).filter(memberships__is_active=True).distinct()
