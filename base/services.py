import calendar
import csv
import io
import logging
import random
import secrets
import uuid
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.contrib.auth import authenticate
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.shortcuts import get_object_or_404
from django.template.defaultfilters import slugify
from django.utils import timezone

from api.models import IntegrationApiKey
from qb.environment import dev_otp_allowed, fixed_otp_code, simulated_payments_allowed
from audit.models import AuditLog
from eusers.models import AccessToken, LoginOtp, User
from eusers.utils import normalize_phone_number
from notifications.services import queue_email_notification, queue_notifications_for_user, queue_wallet_owner_notifications
from ledger.models import Account, Transaction as LedgerTransactionRecord
from ledger.services import (
    PaymentService,
    complete_pay_in,
    complete_payout,
    get_or_create_organization_account,
    get_or_create_user_account,
    initiate_pay_in,
    initiate_payout,
    transfer_between_accounts,
    unique_transaction_reference,
)

from .banks import BankRoutingError, resolve_bank_destination
from .models import (
    Bank,
    Organization,
    OrganizationInvite,
    OrganizationMembership,
    ExpenseCategory,
    OutboxEvent,
    Payee,
    PayeePreset,
    PaymentBatch,
    PaymentInstruction,
    PaymentSchedule,
    ReconciliationException,
    TransactionEvent,
)
from .utils import TransactionRefGenerator

SERVICE_FEE_BPS = 200
logger = logging.getLogger(__name__)
DEFAULT_TEST_OTP_PHONE = "254700000633"
LOGIN_OTP_TTL_MINUTES = 10
LOGIN_OTP_RETRY_AFTER_SECONDS = 60
TRANSACTION_REF_GENERATOR = TransactionRefGenerator(prefix="RT")
DEFAULT_EXPENSE_CATEGORY_SLUG = "professional_business_services"

PREDEFINED_EXPENSE_CATEGORIES = [
    {"slug": "electricity", "name": "Electricity", "description": "Electricity providers and power bills.", "icon": "bolt", "display_order": 10},
    {"slug": "water", "name": "Water", "description": "Water utilities and county water providers.", "icon": "droplets", "display_order": 20},
    {"slug": "internet", "name": "Internet", "description": "Home internet, business internet, and fiber providers.", "icon": "wifi", "display_order": 30},
    {"slug": "mobile_telecommunications", "name": "Mobile / Telecommunications", "description": "Airtime, mobile network, and telecommunications services.", "icon": "smartphone", "display_order": 40},
    {"slug": "tv_entertainment", "name": "TV / Entertainment", "description": "Pay TV, streaming, and entertainment subscriptions.", "icon": "tv", "display_order": 50},
    {"slug": "rent_property", "name": "Rent / Property", "description": "Rent, landlords, property managers, and property service payments.", "icon": "home", "display_order": 60},
    {"slug": "insurance", "name": "Insurance", "description": "Health, motor, life, and general insurance payments.", "icon": "shield", "display_order": 70},
    {"slug": "banking_loans", "name": "Banking / Loans", "description": "Bank repayments, loans, credit facilities, and financial institutions.", "icon": "landmark", "display_order": 80},
    {"slug": "education", "name": "School / Education", "description": "School fees, colleges, universities, and education payments.", "icon": "graduation-cap", "display_order": 90},
    {"slug": "government_taxes", "name": "Government / Taxes", "description": "Government services, taxes, licenses, and public-service payments.", "icon": "building-2", "display_order": 100},
    {"slug": "security_services", "name": "Security Services", "description": "Home security, business security, and alarm monitoring.", "icon": "lock", "display_order": 110},
    {"slug": "waste_management", "name": "Waste Management", "description": "Garbage collection, disposal, and environmental services.", "icon": "trash-2", "display_order": 120},
    {"slug": "healthcare", "name": "Healthcare", "description": "Hospitals, clinics, medical facilities, and medical subscriptions.", "icon": "heart-pulse", "display_order": 130},
    {"slug": "transport_parking", "name": "Transport / Parking", "description": "Parking, transport services, and fleet-related recurring payments.", "icon": "car", "display_order": 140},
    {"slug": "professional_business_services", "name": "Professional / Business Services", "description": "Accounting, legal, SaaS, and professional subscriptions.", "icon": "briefcase-business", "display_order": 150},
]

LEGACY_EXPENSE_CATEGORY_ALIASES = {
    "general": DEFAULT_EXPENSE_CATEGORY_SLUG,
    "utilities": "electricity",
    "utility": "electricity",
    "power": "electricity",
    "kplc": "electricity",
    "rent": "rent_property",
    "property": "rent_property",
    "housing": "rent_property",
    "school": "education",
    "schools": "education",
    "mobile": "mobile_telecommunications",
    "telecommunications": "mobile_telecommunications",
    "telco": "mobile_telecommunications",
    "tv": "tv_entertainment",
    "entertainment": "tv_entertainment",
    "loans": "banking_loans",
    "loan": "banking_loans",
    "banking": "banking_loans",
    "tax": "government_taxes",
    "taxes": "government_taxes",
    "government": "government_taxes",
    "security": "security_services",
    "waste": "waste_management",
    "transport": "transport_parking",
    "parking": "transport_parking",
    "business": "professional_business_services",
    "professional": "professional_business_services",
    "family": "professional_business_services",
    "audit": "professional_business_services",
    "payroll": "professional_business_services",
}

PAYMENT_BATCH_TRANSITIONS = {
    PaymentBatch.Status.DRAFT: {PaymentBatch.Status.PENDING_APPROVAL},
    PaymentBatch.Status.PENDING_APPROVAL: {PaymentBatch.Status.APPROVED, PaymentBatch.Status.REJECTED, PaymentBatch.Status.FAILED},
    PaymentBatch.Status.APPROVED: {PaymentBatch.Status.PROCESSING, PaymentBatch.Status.SUCCEEDED, PaymentBatch.Status.FAILED},
    PaymentBatch.Status.PROCESSING: {PaymentBatch.Status.SUCCEEDED, PaymentBatch.Status.PARTIAL, PaymentBatch.Status.FAILED},
    PaymentBatch.Status.PARTIAL: set(),
    PaymentBatch.Status.SUCCEEDED: set(),
    PaymentBatch.Status.FAILED: set(),
    PaymentBatch.Status.REJECTED: set(),
}
PAYMENT_INSTRUCTION_TRANSITIONS = {
    PaymentInstruction.Status.PENDING: {PaymentInstruction.Status.SUCCEEDED, PaymentInstruction.Status.FAILED},
    PaymentInstruction.Status.SUCCEEDED: set(),
    PaymentInstruction.Status.FAILED: set(),
}


class DomainError(Exception):
    pass


class InsufficientFundsError(DomainError):
    def __init__(self, wallet, amount_minor, available_balance_minor):
        super().__init__(f"Insufficient funds for wallet {wallet.id}.")
        self.wallet = wallet
        self.amount_minor = amount_minor
        self.available_balance_minor = available_balance_minor


def generate_transaction_reference():
    return unique_transaction_reference("RT")


def format_internal_reference(prefix, created_at=None, seed=""):
    created_at = created_at or timezone.now()
    token = str(seed or "").replace("-", "").upper()[:8] or secrets.token_hex(4).upper()
    return f"{prefix}-QB-{created_at:%Y%m%d}-{token}"


def instruction_receipt_number(instruction):
    response = instruction.microservice_response or {}
    candidates = [
        response.get("transaction_receipt"),
        response.get("receipt"),
        response.get("mpesa_receipt_number"),
        (response.get("callback") or {}).get("transaction_receipt") if isinstance(response.get("callback"), dict) else "",
        (response.get("callback") or {}).get("receipt") if isinstance(response.get("callback"), dict) else "",
        (response.get("callback") or {}).get("mpesa_receipt_number") if isinstance(response.get("callback"), dict) else "",
        (response.get("submission_response") or {}).get("transaction_receipt") if isinstance(response.get("submission_response"), dict) else "",
        instruction.microservice_request_id,
    ]
    for candidate in candidates:
        candidate = str(candidate or "").strip()
        if candidate:
            return candidate
    return format_internal_reference("POT", instruction.created_at, instruction.id)


def record_transaction_event(aggregate_type, aggregate_id, event_type, *, actor=None, from_status="", to_status="", payload=None, microservice_request_id=""):
    return TransactionEvent.objects.create(
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        event_type=event_type,
        from_status=from_status or "",
        to_status=to_status or "",
        actor=actor,
        microservice_request_id=microservice_request_id or "",
        payload=payload or {},
    )


def transition_payment_batch(batch, to_status, *, actor=None, event_type=None, payload=None, update_fields=None):
    from_status = batch.status
    if from_status == to_status:
        return batch
    if to_status not in PAYMENT_BATCH_TRANSITIONS.get(from_status, set()):
        AuditLog.objects.create(
            actor=actor,
            action="payment_batch.invalid_transition",
            target_type="payment_batch",
            target_id=batch.id,
            metadata={"from_status": from_status, "to_status": to_status, "payload": payload or {}},
        )
        raise ValidationError(f"Invalid payment batch transition {from_status} -> {to_status}.")
    batch.status = to_status
    fields = ["status", "updated_at"]
    if update_fields:
        fields.extend(field for field in update_fields if field not in fields)
    batch.save(update_fields=fields)
    record_transaction_event(
        "payment_batch",
        batch.id,
        event_type or f"payment_batch.{to_status.lower()}",
        actor=actor,
        from_status=from_status,
        to_status=to_status,
        payload=payload,
    )
    return batch


def transition_payment_instruction(instruction, to_status, *, actor=None, event_type=None, payload=None, microservice_request_id=""):
    from_status = instruction.status
    if from_status == to_status:
        return instruction
    if to_status not in PAYMENT_INSTRUCTION_TRANSITIONS.get(from_status, set()):
        AuditLog.objects.create(
            actor=actor,
            action="payment_instruction.invalid_transition",
            target_type="payment_instruction",
            target_id=instruction.id,
            metadata={"from_status": from_status, "to_status": to_status, "payload": payload or {}},
        )
        raise ValidationError(f"Invalid payment instruction transition {from_status} -> {to_status}.")
    instruction.status = to_status
    instruction.save(update_fields=["status", "microservice_request_id", "microservice_response", "failure_reason", "updated_at"])
    record_transaction_event(
        "payment_instruction",
        instruction.id,
        event_type or f"payment_instruction.{to_status.lower()}",
        actor=actor,
        from_status=from_status,
        to_status=to_status,
        payload=payload,
        microservice_request_id=microservice_request_id,
    )
    return instruction


def ledger_description(entry_type, metadata=None):
    metadata = metadata or {}
    if metadata.get("description"):
        return metadata["description"]
    descriptions = {
        "TOP_UP": "Top up of funds",
        "TRANSFER_TO_VAULT": "Funds moved to vault",
        "TRANSFER_FROM_VAULT": "Funds received from vault transfer",
        "DISBURSEMENT": "Withdrawal of funds",
        "WITHDRAWAL": "Withdrawal of funds",
        "ADJUSTMENT": "Wallet adjustment",
    }
    return descriptions.get(entry_type, "Wallet transaction")


def _wallet_account_code(wallet):
    if wallet.organization_id:
        owner = f"ORG:{wallet.organization_id}"
    else:
        owner = f"USER:{wallet.user_id}"
    return f"WALLET:{owner}:{wallet.wallet_type}"


def _wallet_movement_ref(wallet):
    return None


def _wallet_idempotency_key(prefix, reference):
    return f"{prefix}:{reference}"


class PermissionDeniedError(DomainError):
    pass


class ValidationError(DomainError):
    pass


class OtpRequired(DomainError):
    def __init__(self, message, phone_number=None, dev_otp=None, expires_in_seconds=None, retry_after_seconds=None):
        super().__init__(message)
        self.phone_number = phone_number
        self.dev_otp = dev_otp
        self.expires_in_seconds = expires_in_seconds
        self.retry_after_seconds = retry_after_seconds


def can_manage_all_organizations(user):
    return user.account_type in {User.AccountType.SUPERADMIN, User.AccountType.SERVICE_PROVIDER}


def can_access_individual_features(user):
    # Corporate users also keep a personal workspace (own wallet, payees and schedules) next to their organisations.
    return user.account_type in {User.AccountType.INDIVIDUAL, User.AccountType.SUPERADMIN, User.AccountType.CORPORATE}


def can_access_corporate_features(user):
    return user.account_type in {User.AccountType.CORPORATE, User.AccountType.SUPERADMIN, User.AccountType.SERVICE_PROVIDER}


def _parse_date(value):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValidationError("Dates must use ISO format YYYY-MM-DD.") from exc


def _clamp_day_for_month(year, month, day):
    return min(day, calendar.monthrange(year, month)[1])


def _compute_initial_due_date(day_of_month, base_date=None):
    base_date = base_date or timezone.localdate()
    year = base_date.year
    month = base_date.month
    due_day = _clamp_day_for_month(year, month, day_of_month)
    due_date = base_date.replace(day=due_day)
    if due_date < base_date:
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
        due_day = _clamp_day_for_month(year, month, day_of_month)
        due_date = due_date.replace(year=year, month=month, day=due_day)
    return due_date


def _add_months(source_date, months, day_of_month):
    month_index = (source_date.month - 1) + months
    year = source_date.year + month_index // 12
    month = month_index % 12 + 1
    day = _clamp_day_for_month(year, month, day_of_month)
    return source_date.replace(year=year, month=month, day=day)


def _start_of_month(target_date):
    return target_date.replace(day=1)


def _end_of_month(target_date):
    return target_date.replace(day=calendar.monthrange(target_date.year, target_date.month)[1])


def _format_schedule_cadence(interval_months):
    if interval_months == 1:
        return "Every month"
    return f"Every {interval_months} months"


def _instruction_queryset_for_user(user, organization_id=None):
    queryset = PaymentInstruction.objects.select_related("batch", "payee").order_by("-created_at")
    if organization_id:
        organization = get_organization_for_user(user, organization_id)
        return queryset.filter(batch__organization=organization)
    if can_manage_all_organizations(user):
        return queryset
    # No organization_id means the personal workspace, for corporate users too.
    return queryset.filter(batch__user=user)


def _serialize_activity_instruction(instruction):
    destination = instruction.destination or {}
    receipt_number = instruction_receipt_number(instruction)
    sub_parts = []
    if instruction.recipient_type == Payee.PayeeType.PAYBILL and destination.get("paybill_number"):
        sub_parts.append(f"Paybill {destination['paybill_number']}")
    elif instruction.recipient_type == Payee.PayeeType.TILL and destination.get("till_number"):
        sub_parts.append(f"Till {destination['till_number']}")
    elif instruction.recipient_type == Payee.PayeeType.MOBILE and destination.get("phone_number"):
        sub_parts.append(destination["phone_number"])
    elif instruction.recipient_type == Payee.PayeeType.BANK and destination.get("bank_name"):
        sub_parts.append(destination["bank_name"] + (f" via paybill {destination['paybill_number']}" if destination.get("paybill_number") else ""))
    if instruction.external_reference:
        sub_parts.append(instruction.external_reference)
    return {
        "instruction_id": str(instruction.id),
        "batch_id": str(instruction.batch_id),
        "recipient_name": instruction.recipient_name,
        "recipient_type": instruction.recipient_type,
        "category": instruction.category,
        "base_amount_minor": _minor_amount(instruction.amount_minor),
        "fee_amount_minor": _minor_amount(instruction.fee_amount_minor),
        "gross_amount_minor": _minor_amount(instruction.amount_minor + instruction.fee_amount_minor),
        "status": instruction.status,
        "reference": receipt_number,
        "receipt_number": receipt_number,
        "description": instruction.recipient_name,
        "subtext": " · ".join(part for part in sub_parts if part),
        "created_at": instruction.created_at.isoformat(),
    }


def payment_microservice_dispatch_enabled():
    return bool(getattr(settings, "PAYMENT_MICROSERVICE_URL", ""))


def should_simulate_payment_collection(payment_mode, payload=None):
    payload = payload or {}
    if "simulate_collection" in payload and simulated_payments_allowed():
        return bool(payload.get("simulate_collection"))
    return payment_mode != PaymentBatch.PaymentMode.STK


def should_simulate_wallet_topup(payload=None):
    payload = payload or {}
    if not simulated_payments_allowed():
        return False
    if "simulate_collection" in payload:
        return bool(payload.get("simulate_collection"))
    if "simulate" in payload:
        return bool(payload.get("simulate"))
    if not getattr(settings, "PAYMENT_MICROSERVICE_URL", ""):
        return True
    return bool(getattr(settings, "PAYMENT_MICROSERVICE_SANDBOX", False))


def payment_stk_phone_number(phone_number):
    override = getattr(settings, "PAYMENT_MICROSERVICE_STK_PHONE_OVERRIDE", "")
    if override:
        normalized_override = normalize_phone_number(override)
        logger.warning(
            "payment_microservice.stk.phone_override.active original_phone=%s override_phone=%s",
            phone_number,
            normalized_override,
        )
        return normalized_override
    return normalize_phone_number(phone_number)


def dispatch_outbox_event_inline(event):
    if not getattr(settings, "PAYMENT_MICROSERVICE_INLINE_DISPATCH", False):
        logger.info(
            "outbox.inline_dispatch.skipped event_id=%s topic=%s aggregate_type=%s aggregate_id=%s",
            event.id,
            event.topic,
            event.aggregate_type,
            event.aggregate_id,
        )
        return False
    logger.info(
        "outbox.inline_dispatch.start event_id=%s topic=%s aggregate_type=%s aggregate_id=%s payload=%s",
        event.id,
        event.topic,
        event.aggregate_type,
        event.aggregate_id,
        event.payload,
    )
    try:
        from base.payment_microservice_executor import fail_instruction_event, process_outbox_event

        event.status = OutboxEvent.Status.PROCESSING
        event.attempts += 1
        event.save(update_fields=["status", "attempts", "updated_at"])
        process_outbox_event(event)
        event.status = OutboxEvent.Status.DONE
        event.last_error = ""
        event.save(update_fields=["status", "last_error", "updated_at"])
        logger.info("outbox.inline_dispatch.success event_id=%s topic=%s", event.id, event.topic)
        return True
    except Exception as exc:
        event.status = OutboxEvent.Status.FAILED
        event.last_error = str(exc)[:255]
        event.save(update_fields=["status", "last_error", "updated_at"])
        logger.exception("outbox.inline_dispatch.failed event_id=%s topic=%s error=%s", event.id, event.topic, exc)
        fail_instruction_event(event, exc)
        return False


def amount_minor_to_payment_amount(amount_minor):
    return str(_money_amount(amount_minor))


def _money_amount(value):
    return Decimal(str(value or "0")).quantize(Decimal("0.01"))


def _minor_amount(value):
    amount = _money_amount(value)
    return int(amount) if amount == amount.to_integral_value() else float(amount)


def build_microservice_request_id(prefix, entity_id):
    return f"{prefix}-{str(entity_id).split('-')[0]}-{uuid.uuid4().hex[:8]}"


def ensure_wallet_balance(wallet):
    return wallet


def _apply_wallet_balance_delta(wallet, *, current_delta=0, uncleared_delta=0, reserved_delta=0, available_delta=0):
    raise ValidationError("Direct wallet balance deltas are no longer supported. Use ledger execution profiles.")


def ensure_user_wallets(user):
    primary = get_or_create_user_account(
        user,
        account_kind=Account.AccountKind.PRIMARY,
    )
    vault = None
    if can_access_individual_features(user):
        vault = get_or_create_user_account(
            user,
            account_kind=Account.AccountKind.VAULT,
        )
    return primary, vault


def ensure_organization_wallet(organization):
    return get_or_create_organization_account(organization)


@transaction.atomic
def place_wallet_hold(wallet, amount_minor, *, reason, reference, expires_at=None, metadata=None):
    if amount_minor <= 0:
        raise ValidationError("amount_minor must be greater than 0.")
    if wallet.available_balance_minor < amount_minor:
        raise InsufficientFundsError(wallet, amount_minor, wallet.available_balance_minor)
    return initiate_payout(
        wallet,
        amount_minor=amount_minor,
        reference=reference,
        idempotency_key=_wallet_idempotency_key("reserve", reference),
        description=reason,
        metadata={**(metadata or {}), "reason": reason, "expires_at": expires_at.isoformat() if expires_at else None},
    )


@transaction.atomic
def release_wallet_hold(hold_id):
    hold = LedgerTransactionRecord.objects.select_related("account").get(id=hold_id)
    from ledger.services import fail_transaction

    return fail_transaction(hold, reason="Reserve released")


@transaction.atomic
def post_uncleared_wallet_entry(wallet, amount_minor, *, entry_type, reference, metadata=None):
    return initiate_pay_in(
        wallet,
        amount_minor=amount_minor,
        reference=reference,
        idempotency_key=_wallet_idempotency_key("uncleared", reference),
        description=ledger_description(entry_type, metadata),
        metadata={**(metadata or {}), "entry_type": entry_type},
    )


@transaction.atomic
def mark_wallet_entry_cleared(entry_id):
    entry = LedgerTransactionRecord.objects.select_related("account").get(id=entry_id)
    return complete_pay_in(entry)


def issue_token(user):
    logger.info("auth.token.issue.start user_id=%s phone=%s", user.id, user.phone_number)
    _, raw_token = AccessToken.issue(user)
    logger.info("auth.token.issue.success user_id=%s phone=%s", user.id, user.phone_number)
    return raw_token


def _generate_login_otp(phone_number):
    return fixed_otp_code() or f"{random.SystemRandom().randint(0, 99999):05d}"


def _create_user_otp(user, purpose):
    code = _generate_login_otp(user.phone_number)
    LoginOtp.objects.filter(
        user=user,
        purpose=purpose,
        consumed_at__isnull=True,
    ).update(consumed_at=timezone.now())
    LoginOtp.objects.create(
        user=user,
        purpose=purpose,
        code_hash=LoginOtp.hash_code(code),
        expires_at=timezone.now() + timedelta(minutes=LOGIN_OTP_TTL_MINUTES),
    )
    logger.info("auth.otp.created user_id=%s phone=%s purpose=%s", user.id, user.phone_number, purpose)
    if dev_otp_allowed():
        logger.info("auth.otp.dev_code user_id=%s phone=%s purpose=%s otp=%s", user.id, user.phone_number, purpose, code)
    return code


def _create_login_otp(user):
    return _create_user_otp(user, LoginOtp.Purpose.LOGIN)


def _verify_user_otp(user, code, purpose):
    normalized_code = str(code or "").strip()
    otp = (
        LoginOtp.objects.filter(
            user=user,
            purpose=purpose,
            consumed_at__isnull=True,
        )
        .order_by("-created_at")
        .first()
    )
    if not otp or not otp.is_active():
        logger.warning("auth.otp.verify.expired_or_missing user_id=%s phone=%s", user.id, user.phone_number)
        raise ValidationError("OTP expired or missing. Request a new OTP.")

    otp.attempts += 1
    if otp.code_hash != LoginOtp.hash_code(normalized_code):
        otp.save(update_fields=["attempts", "updated_at"])
        logger.warning(
            "auth.otp.verify.failed user_id=%s phone=%s attempts=%s",
            user.id,
            user.phone_number,
            otp.attempts,
        )
        raise ValidationError("Invalid OTP.")

    otp.consumed_at = timezone.now()
    otp.save(update_fields=["attempts", "consumed_at", "updated_at"])
    logger.info("auth.otp.verify.success user_id=%s phone=%s", user.id, user.phone_number)


def _verify_login_otp(user, code):
    return _verify_user_otp(user, code, LoginOtp.Purpose.LOGIN)


def issue_integration_api_key(user, payload):
    name = (payload.get("name") or "").strip()
    if not name:
        raise ValidationError("API key name is required.")

    organization = None
    if payload.get("organization_id"):
        organization = get_organization_for_user(
            user,
            payload["organization_id"],
            allowed_roles=[OrganizationMembership.Role.ADMIN],
        )

    target_user = user
    scopes = payload.get("scopes") or ["read", "write"]
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise ValidationError("scopes must be a list of strings.")

    api_key, raw_key = IntegrationApiKey.issue(
        user=target_user,
        name=name,
        organization=organization,
        created_by=user,
        scopes=scopes,
        ttl_days=int(payload.get("ttl_days") or 365),
    )
    AuditLog.objects.create(
        actor=user,
        action="integration_api_key.created",
        target_type="integration_api_key",
        target_id=api_key.id,
        metadata={
            "name": api_key.name,
            "organization_id": str(organization.id) if organization else None,
            "scopes": scopes,
        },
    )
    return api_key, raw_key


def list_integration_api_keys(user, organization_id=None):
    queryset = IntegrationApiKey.objects.select_related("user", "organization", "created_by").order_by("-created_at")
    if can_manage_all_organizations(user) and not organization_id:
        return queryset
    if organization_id:
        organization = get_organization_for_user(user, organization_id, allowed_roles=[OrganizationMembership.Role.ADMIN])
        return queryset.filter(organization=organization)
    return queryset.filter(user=user)


def revoke_integration_api_key(user, api_key_id):
    api_key = get_object_or_404(IntegrationApiKey.objects.select_related("organization", "user"), id=api_key_id)
    if api_key.organization_id:
        get_organization_for_user(user, api_key.organization_id, allowed_roles=[OrganizationMembership.Role.ADMIN])
    elif api_key.user_id != user.id and not can_manage_all_organizations(user):
        raise PermissionDeniedError("You do not have permission to revoke this API key.")
    api_key.is_active = False
    api_key.revoked_at = timezone.now()
    api_key.save(update_fields=["is_active", "revoked_at", "updated_at"])
    AuditLog.objects.create(
        actor=user,
        action="integration_api_key.revoked",
        target_type="integration_api_key",
        target_id=api_key.id,
        metadata={"name": api_key.name, "organization_id": str(api_key.organization_id) if api_key.organization_id else None},
    )
    return api_key


@transaction.atomic
def register_user(payload):
    logger.info("auth.register.start account_type=%s", payload.get("account_type"))
    phone_number = normalize_phone_number(payload.get("phone_number"))
    password = payload.get("password") or ""
    full_name = (payload.get("full_name") or "").strip()
    account_type = payload.get("account_type")

    if not phone_number or not password or not full_name or not account_type:
        raise ValidationError("phone_number, password, full_name, and account_type are required.")
    if account_type not in User.AccountType.values:
        raise ValidationError("account_type must be INDIVIDUAL, CORPORATE, SERVICE_PROVIDER, or SUPERADMIN.")

    user = User.objects.create_user(
        phone_number=phone_number,
        password=password,
        full_name=full_name,
        email=(payload.get("email") or "").strip(),
        account_type=account_type,
        default_payment_mode=payload.get("default_payment_mode", User.PaymentMode.WALLET),
    )
    logger.info("auth.register.user_created user_id=%s phone=%s account_type=%s", user.id, user.phone_number, user.account_type)
    ensure_user_wallets(user)
    logger.info("auth.register.wallets_ready user_id=%s phone=%s", user.id, user.phone_number)

    if can_access_corporate_features(user) and payload.get("organization_name"):
        create_organization(
            user,
            {
                "name": payload["organization_name"],
                "registration_number": payload.get("registration_number", ""),
                "tax_identification_document": payload.get("tax_identification_document"),
                "business_registration_certificate": payload.get("business_registration_certificate"),
                "kyc_status": payload.get("kyc_status", Organization.KycStatus.PENDING),
                "role": payload.get("organization_role", OrganizationMembership.Role.ADMIN),
            },
        )

    token = issue_token(user)
    queue_notifications_for_user(
        user,
        "SELF_ONBOARDING",
        {
            "user_name": user.full_name,
            "phone_number": user.phone_number,
            "account_type": user.account_type,
            "cta_url": getattr(settings, "FRONTEND_BASE_URL", "http://localhost:4200"),
        },
        scheduled_for=timezone.now(),
    )
    logger.info("auth.register.success user_id=%s phone=%s", user.id, user.phone_number)
    return user, token


def login_user(payload):
    phone_number = normalize_phone_number(payload.get("phone_number"))
    password = payload.get("password")
    otp = payload.get("otp")
    logger.info("auth.login.start phone=%s otp_present=%s", phone_number, bool(otp))
    if not phone_number or not password:
        raise ValidationError("phone_number and password are required.")
    user = authenticate(phone_number=phone_number, password=password)
    if not user:
        logger.warning("auth.login.invalid_credentials phone=%s", phone_number)
        raise ValidationError("Invalid credentials.")
    logger.info("auth.login.password_verified user_id=%s phone=%s", user.id, user.phone_number)

    if not otp:
        dev_otp = _create_login_otp(user)
        queue_notifications_for_user(
            user,
            "LOGIN_OTP",
            {
                "user_name": user.full_name,
                "phone_number": user.phone_number,
                "otp": dev_otp,
                "expires_in": f"{LOGIN_OTP_TTL_MINUTES} minutes",
                "message": (
                    f"Your QuickBills login code is {dev_otp}. "
                    f"It expires in {LOGIN_OTP_TTL_MINUTES} minutes. Do not share it."
                ),
                "cta_url": getattr(settings, "FRONTEND_BASE_URL", "http://localhost:4200"),
            },
            scheduled_for=timezone.now(),
        )
        raise OtpRequired(
            "OTP required. Enter the code sent to your phone.",
            phone_number=user.phone_number,
            dev_otp=dev_otp if dev_otp_allowed() else None,
            expires_in_seconds=LOGIN_OTP_TTL_MINUTES * 60,
            retry_after_seconds=LOGIN_OTP_RETRY_AFTER_SECONDS,
        )

    _verify_login_otp(user, otp)
    token = issue_token(user)
    ensure_user_wallets(user)
    queue_notifications_for_user(
        user,
        "LOGIN_SUCCESS",
        {
            "user_name": user.full_name,
            "phone_number": user.phone_number,
            "login_time": timezone.localtime(timezone.now()).strftime("%d %b %Y, %I:%M %p"),
            "cta_url": getattr(settings, "FRONTEND_BASE_URL", "http://localhost:4200"),
        },
        scheduled_for=timezone.now(),
    )
    logger.info("auth.login.success user_id=%s phone=%s", user.id, user.phone_number)
    return user, token


def request_password_reset(payload):
    phone_number = normalize_phone_number(payload.get("phone_number"))
    logger.info("auth.password_reset.request.start phone=%s", phone_number)
    if not phone_number:
        raise ValidationError("phone_number is required.")

    user = User.objects.filter(phone_number=phone_number, is_active=True).first()
    if not user:
        logger.info("auth.password_reset.request.unknown_phone phone=%s", phone_number)
        return {
            "phone_number": phone_number,
            "otp_expires_in_seconds": LOGIN_OTP_TTL_MINUTES * 60,
            "retry_after_seconds": LOGIN_OTP_RETRY_AFTER_SECONDS,
        }

    code = _create_user_otp(user, LoginOtp.Purpose.PASSWORD_RESET)
    queue_notifications_for_user(
        user,
        "PASSWORD_RESET",
        {
            "user_name": user.full_name,
            "phone_number": user.phone_number,
            "otp": code,
            "expires_in": f"{LOGIN_OTP_TTL_MINUTES} minutes",
            "message": (
                f"Your QuickBills password reset code is {code}. "
                f"It expires in {LOGIN_OTP_TTL_MINUTES} minutes. Do not share it."
            ),
            "cta_url": getattr(settings, "FRONTEND_BASE_URL", "http://localhost:4200"),
        },
        scheduled_for=timezone.now(),
    )
    logger.info("auth.password_reset.request.success user_id=%s phone=%s", user.id, user.phone_number)
    response = {
        "phone_number": user.phone_number,
        "otp_expires_in_seconds": LOGIN_OTP_TTL_MINUTES * 60,
        "retry_after_seconds": LOGIN_OTP_RETRY_AFTER_SECONDS,
    }
    if dev_otp_allowed():
        response["dev_otp"] = code
    return response


@transaction.atomic
def reset_user_password(payload):
    phone_number = normalize_phone_number(payload.get("phone_number"))
    otp = payload.get("otp")
    new_password = payload.get("new_password") or payload.get("password") or ""
    logger.info("auth.password_reset.confirm.start phone=%s otp_present=%s", phone_number, bool(otp))
    if not phone_number or not otp or not new_password:
        raise ValidationError("phone_number, otp, and new_password are required.")
    if len(new_password) < 8:
        raise ValidationError("new_password must be at least 8 characters.")

    user = User.objects.filter(phone_number=phone_number, is_active=True).first()
    if not user:
        raise ValidationError("Invalid or expired reset code.")

    _verify_user_otp(user, otp, LoginOtp.Purpose.PASSWORD_RESET)
    user.set_password(new_password)
    user.save(update_fields=["password", "updated_at"])
    AccessToken.objects.filter(user=user, revoked_at__isnull=True).update(revoked_at=timezone.now())
    queue_notifications_for_user(
        user,
        "LOGIN_SUCCESS",
        {
            "user_name": user.full_name,
            "phone_number": user.phone_number,
            "login_time": timezone.localtime(timezone.now()).strftime("%d %b %Y, %I:%M %p"),
            "subject": "Your QuickBills password was changed",
            "title": "Your QuickBills password was changed",
            "intro": "Your password was reset successfully. If this was not you, contact support immediately.",
            "badge": "Password changed",
            "cta_label": "Review your account",
            "cta_url": getattr(settings, "FRONTEND_BASE_URL", "http://localhost:4200"),
        },
        scheduled_for=timezone.now(),
    )
    logger.info("auth.password_reset.confirm.success user_id=%s phone=%s", user.id, user.phone_number)
    return user


def update_user_profile(user, payload):
    update_fields = []

    if "full_name" in payload:
        full_name = (payload.get("full_name") or "").strip()
        if not full_name:
            raise ValidationError("full_name cannot be blank.")
        user.full_name = full_name
        update_fields.append("full_name")

    if "email" in payload:
        email = (payload.get("email") or "").strip()
        if email.lower() != user.email.lower():
            user.holiday_emails = user.monthly_reviews = False
            update_fields.extend(["holiday_emails", "monthly_reviews"])
        user.email = email
        update_fields.append("email")

    if "phone_number" in payload:
        phone_number = normalize_phone_number(payload.get("phone_number"))
        if not phone_number:
            raise ValidationError("phone_number cannot be blank.")
        user.phone_number = phone_number
        update_fields.append("phone_number")

    if "default_payment_mode" in payload:
        payment_mode = payload.get("default_payment_mode")
        if payment_mode not in User.PaymentMode.values:
            raise ValidationError("Invalid default_payment_mode.")
        user.default_payment_mode = payment_mode
        update_fields.append("default_payment_mode")

    for field_name in [
        "sms_notifications_enabled",
        "email_notifications_enabled",
        "push_notifications_enabled",
        "mfa_enabled",
        "payouts_require_owner_approval",
    ]:
        if field_name in payload:
            setattr(user, field_name, bool(payload.get(field_name)))
            update_fields.append(field_name)

    for preference in ("holiday_emails", "monthly_reviews"):
        if preference in payload:
            if not isinstance(payload[preference], bool):
                raise ValidationError(f"{preference} must be a boolean.")
            setattr(user, preference, payload[preference])
            update_fields.append(preference)

    if "mpesa_withdrawal_phone" in payload:
        phone_number = normalize_phone_number(payload.get("mpesa_withdrawal_phone"))
        user.mpesa_withdrawal_phone = phone_number or ""
        update_fields.append("mpesa_withdrawal_phone")

    if not update_fields:
        return user

    user.save(update_fields=update_fields + ["updated_at"])
    AuditLog.objects.create(
        actor=user,
        action="user.profile_updated",
        target_type="user",
        target_id=user.id,
        metadata={"fields": update_fields},
    )
    return user


def change_user_password(user, payload):
    current_password = payload.get("current_password") or ""
    new_password = payload.get("new_password") or ""

    if not current_password or not new_password:
        raise ValidationError("current_password and new_password are required.")
    if not user.check_password(current_password):
        raise ValidationError("Current password is invalid.")
    if len(new_password) < 8:
        raise ValidationError("new_password must be at least 8 characters.")

    user.set_password(new_password)
    user.save(update_fields=["password", "updated_at"])
    AuditLog.objects.create(actor=user, action="user.password_changed", target_type="user", target_id=user.id)
    return user


def verify_payout_owner_approval(user, payload):
    if not user.payouts_require_owner_approval:
        return

    if payload.get("mobile_biometric_confirmed") is True:
        return

    password = payload.get("approval_password") or payload.get("password")
    if not password or not user.check_password(password):
        raise PermissionDeniedError("Enter your password to approve this payout.")


def list_organizations(user, filters=None):
    filters = filters or {}
    queryset = Organization.objects.all().order_by("name")
    if user.account_type == User.AccountType.CORPORATE:
        memberships = OrganizationMembership.objects.filter(user=user, is_active=True).values_list("organization_id", flat=True)
        queryset = queryset.filter(id__in=memberships)
    elif user.account_type not in {
        User.AccountType.CORPORATE,
        User.AccountType.SUPERADMIN,
        User.AccountType.SERVICE_PROVIDER,
    }:
        return Organization.objects.none()

    if filters.get("q"):
        queryset = queryset.filter(name__icontains=filters["q"].strip())
    if filters.get("kyc_status") in Organization.KycStatus.values:
        queryset = queryset.filter(kyc_status=filters["kyc_status"])
    return queryset


def create_organization(user, payload):
    if not can_access_corporate_features(user):
        raise PermissionDeniedError("Only corporate or superadmin users can create organizations.")

    name = (payload.get("name") or "").strip()
    if not name:
        raise ValidationError("Organization name is required.")

    base_slug = slugify(name)
    slug = base_slug
    counter = 1
    while Organization.objects.filter(slug=slug).exists():
        counter += 1
        slug = f"{base_slug}-{counter}"

    role = payload.get("role", OrganizationMembership.Role.ADMIN)
    if role not in OrganizationMembership.Role.values:
        raise ValidationError("Invalid organization role.")

    organization = Organization.objects.create(
        name=name,
        slug=slug,
        registration_number=(payload.get("registration_number") or "").strip(),
        tax_identification_document=payload.get("tax_identification_document"),
        business_registration_certificate=payload.get("business_registration_certificate"),
        kyc_status=payload.get("kyc_status", Organization.KycStatus.PENDING),
    )
    OrganizationMembership.objects.create(user=user, organization=organization, role=role)
    ensure_organization_wallet(organization)
    AuditLog.objects.create(
        actor=user,
        action="organization.created",
        target_type="organization",
        target_id=organization.id,
        metadata={"organization_name": organization.name, "role": role},
    )
    return organization


def update_organization(actor, organization_id, payload):
    organization = get_organization_for_user(actor, organization_id, allowed_roles=[OrganizationMembership.Role.ADMIN])
    update_fields = []

    if "name" in payload:
        name = (payload.get("name") or "").strip()
        if not name:
            raise ValidationError("Organization name cannot be blank.")
        if name != organization.name:
            base_slug = slugify(name)
            slug = base_slug
            counter = 1
            while Organization.objects.exclude(id=organization.id).filter(slug=slug).exists():
                counter += 1
                slug = f"{base_slug}-{counter}"
            organization.name = name
            organization.slug = slug
            update_fields.extend(["name", "slug"])

    if "default_currency" in payload:
        currency = (payload.get("default_currency") or "").strip().upper()
        if len(currency) != 3:
            raise ValidationError("default_currency must be a 3-letter ISO code.")
        organization.default_currency = currency
        update_fields.append("default_currency")

    if "registration_number" in payload:
        organization.registration_number = (payload.get("registration_number") or "").strip()
        update_fields.append("registration_number")

    for field_name in ["push_notifications_enabled", "sms_notifications_enabled"]:
        if field_name in payload:
            setattr(organization, field_name, bool(payload.get(field_name)))
            update_fields.append(field_name)

    if "kyc_status" in payload:
        if actor.account_type != User.AccountType.SUPERADMIN:
            raise PermissionDeniedError("Only superadmin users can update kyc_status.")
        kyc_status = payload.get("kyc_status")
        if kyc_status not in Organization.KycStatus.values:
            raise ValidationError("Invalid kyc_status.")
        organization.kyc_status = kyc_status
        update_fields.append("kyc_status")

    if not update_fields:
        return organization

    organization.save(update_fields=update_fields + ["updated_at"])
    AuditLog.objects.create(
        actor=actor,
        action="organization.updated",
        target_type="organization",
        target_id=organization.id,
        metadata={"fields": update_fields, "organization_name": organization.name},
    )
    return organization


def add_organization_member(actor, organization_id, payload):
    organization = get_organization_for_user(actor, organization_id, allowed_roles=[OrganizationMembership.Role.ADMIN])
    member_user_id = payload.get("user_id")
    role = payload.get("role")
    if not member_user_id or role not in OrganizationMembership.Role.values:
        raise ValidationError("user_id and a valid role are required.")
    member = get_object_or_404(User, id=member_user_id)
    membership, created = OrganizationMembership.objects.update_or_create(
        organization=organization,
        user=member,
        defaults={"role": role, "is_active": True},
    )
    AuditLog.objects.create(
        actor=actor,
        action="organization.member_upserted",
        target_type="membership",
        target_id=membership.id,
        metadata={
            "created": created,
            "role": role,
            "member_name": member.full_name,
            "user_id": str(member.id),
            "organization_id": str(organization.id),
            "organization_name": organization.name,
        },
    )
    return membership


def invite_organization_member(actor, organization_id, payload):
    organization = get_organization_for_user(actor, organization_id, allowed_roles=[OrganizationMembership.Role.ADMIN])
    email = (payload.get("email") or "").strip().lower()
    role = payload.get("role")
    if not email or "@" not in email or role not in OrganizationMembership.Role.values:
        raise ValidationError("email and a valid role are required.")

    token = secrets.token_urlsafe(32)
    invite, created = OrganizationInvite.objects.update_or_create(
        organization=organization,
        email=email,
        status=OrganizationInvite.Status.PENDING,
        defaults={
            "role": role,
            "token": token,
            "invited_by": actor,
            "expires_at": timezone.now() + timedelta(days=7),
        },
    )
    frontend_base_url = (payload.get("frontend_base_url") or getattr(settings, "FRONTEND_BASE_URL", "http://localhost:4200")).rstrip("/")
    invite_link = f"{frontend_base_url}/accept-invite?token={invite.token}"
    queue_email_notification(
        [invite.email],
        "ORGANIZATION_INVITE",
        {
            "email": invite.email,
            "role": invite.role,
            "organization_id": str(organization.id),
            "organization_name": organization.name,
            "invite_link": invite_link,
            "invited_by": actor.full_name,
        },
        scheduled_for=timezone.now(),
    )
    AuditLog.objects.create(
        actor=actor,
        action="organization.member_invited",
        target_type="organization_invite",
        target_id=invite.id,
        metadata={
            "created": created,
            "email": email,
            "role": role,
            "organization_id": str(organization.id),
            "organization_name": organization.name,
        },
    )
    return invite, invite_link


@transaction.atomic
def accept_organization_invite(payload):
    token = (payload.get("token") or "").strip()
    if not token:
        raise ValidationError("token is required.")
    invite = get_object_or_404(
        OrganizationInvite.objects.select_related("organization"),
        token=token,
        status=OrganizationInvite.Status.PENDING,
    )
    if invite.expires_at < timezone.now():
        invite.status = OrganizationInvite.Status.REVOKED
        invite.save(update_fields=["status", "updated_at"])
        raise ValidationError("Invite has expired.")

    phone_number = normalize_phone_number(payload.get("phone_number"))
    password = payload.get("password") or ""
    full_name = (payload.get("full_name") or "").strip()
    if not phone_number or not password or not full_name:
        raise ValidationError("phone_number, password, and full_name are required.")

    existing_user = User.objects.filter(phone_number=phone_number).first()
    if existing_user:
        user = existing_user
        user.email = invite.email
        user.full_name = full_name
        if not user.account_type == User.AccountType.CORPORATE:
            user.account_type = User.AccountType.CORPORATE
        user.set_password(password)
        user.save(update_fields=["email", "full_name", "account_type", "password", "updated_at"])
        token_value = issue_token(user)
    else:
        user, token_value = register_user(
            {
                "phone_number": phone_number,
                "password": password,
                "full_name": full_name,
                "email": invite.email,
                "account_type": User.AccountType.CORPORATE,
            }
        )

    membership, _ = OrganizationMembership.objects.update_or_create(
        organization=invite.organization,
        user=user,
        defaults={"role": invite.role, "is_active": True},
    )
    invite.status = OrganizationInvite.Status.ACCEPTED
    invite.accepted_at = timezone.now()
    invite.save(update_fields=["status", "accepted_at", "updated_at"])
    AuditLog.objects.create(
        actor=user,
        action="organization.invite_accepted",
        target_type="organization_invite",
        target_id=invite.id,
        metadata={
            "organization_id": str(invite.organization_id),
            "organization_name": invite.organization.name,
            "membership_id": str(membership.id),
            "role": membership.role,
        },
    )
    return user, token_value, membership


def list_organization_members(actor, organization_id, filters=None):
    organization = get_organization_for_user(actor, organization_id, allowed_roles=[OrganizationMembership.Role.ADMIN])
    filters = filters or {}
    queryset = (
        OrganizationMembership.objects.select_related("user", "organization")
        .filter(organization=organization)
        .order_by("user__full_name", "created_at")
    )
    if filters.get("role") in OrganizationMembership.Role.values:
        queryset = queryset.filter(role=filters["role"])
    if filters.get("is_active") is not None:
        queryset = queryset.filter(is_active=bool(filters["is_active"]))
    if filters.get("q"):
        term = filters["q"].strip()
        queryset = queryset.filter(Q(user__full_name__icontains=term) | Q(user__phone_number__icontains=term) | Q(user__email__icontains=term))
    return queryset


def update_organization_member(actor, organization_id, membership_id, payload):
    organization = get_organization_for_user(actor, organization_id, allowed_roles=[OrganizationMembership.Role.ADMIN])
    membership = get_object_or_404(
        OrganizationMembership.objects.select_related("user", "organization"),
        id=membership_id,
        organization=organization,
    )
    update_fields = []
    if "role" in payload:
        role = payload.get("role")
        if role not in OrganizationMembership.Role.values:
            raise ValidationError("Invalid membership role.")
        membership.role = role
        update_fields.append("role")
    if "is_active" in payload:
        membership.is_active = bool(payload.get("is_active"))
        update_fields.append("is_active")
    if not update_fields:
        return membership
    membership.save(update_fields=update_fields + ["updated_at"])
    AuditLog.objects.create(
        actor=actor,
        action="organization.member_updated",
        target_type="membership",
        target_id=membership.id,
        metadata={
            "fields": update_fields,
            "member_name": membership.user.full_name,
            "user_id": str(membership.user_id),
            "organization_id": str(organization.id),
            "organization_name": organization.name,
        },
    )
    return membership


def deactivate_organization_member(actor, organization_id, membership_id):
    membership = update_organization_member(actor, organization_id, membership_id, {"is_active": False})
    AuditLog.objects.create(
        actor=actor,
        action="organization.member_removed",
        target_type="membership",
        target_id=membership.id,
        metadata={"member_name": membership.user.full_name, "user_id": str(membership.user_id)},
    )
    return membership


def get_organization_for_user(user, organization_id, allowed_roles=None):
    if can_manage_all_organizations(user):
        organization = Organization.objects.filter(id=organization_id).first()
        if not organization:
            raise PermissionDeniedError("Organization not found.")
        return organization
    membership = (
        OrganizationMembership.objects.select_related("organization")
        .filter(user=user, organization_id=organization_id, is_active=True)
        .first()
    )
    if not membership:
        raise PermissionDeniedError("You do not belong to this organization.")
    if allowed_roles and membership.role not in allowed_roles:
        raise PermissionDeniedError("You do not have permission for this organization action.")
    return membership.organization


def _normalize_payee_payload(payload):
    normalized = dict(payload or {})
    payee_type = normalized.get("payee_type") or normalized.get("type") or ""
    if payee_type and not normalized.get("payee_type"):
        normalized["payee_type"] = payee_type

    destination = normalized.get("destination") or normalized.get("destination_value") or ""
    if destination:
        if not normalized.get("phone_number") and not normalized.get("paybill_number") and not normalized.get("till_number"):
            if payee_type == Payee.PayeeType.PAYBILL:
                normalized["paybill_number"] = destination
            elif payee_type == Payee.PayeeType.TILL:
                normalized["till_number"] = destination
            elif payee_type == Payee.PayeeType.BANK:
                normalized["account_number"] = destination
            else:
                normalized["phone_number"] = destination

    reference = normalized.get("reference") or normalized.get("destination_reference") or ""
    if reference and not normalized.get("account_reference"):
        normalized["account_reference"] = reference

    return normalized


def _resolve_payee_preset(payload):
    payload = _normalize_payee_payload(payload)
    preset_id = payload.get("preset_id")
    if not preset_id:
        return payload, None

    preset = PayeePreset.objects.filter(id=preset_id, active=True).first()
    if not preset:
        raise ValidationError("Invalid preset_id.")

    resolved = dict(payload)
    if payload.get("payee_type") and payload["payee_type"] != preset.payee_type:
        raise ValidationError("payee_type must match the selected preset.")

    resolved["payee_type"] = preset.payee_type
    if not (resolved.get("label") or "").strip():
        resolved["label"] = preset.label
    if not (resolved.get("expense_category") or "").strip():
        resolved["expense_category"] = preset.expense_category

    if preset.payee_type == Payee.PayeeType.PAYBILL:
        provided_number = (payload.get("paybill_number") or "").strip()
        if provided_number and provided_number != preset.paybill_number:
            raise ValidationError("paybill_number must match the selected preset.")
        resolved["paybill_number"] = preset.paybill_number
        resolved["till_number"] = ""
    elif preset.payee_type == Payee.PayeeType.TILL:
        provided_number = (payload.get("till_number") or "").strip()
        if provided_number and provided_number != preset.till_number:
            raise ValidationError("till_number must match the selected preset.")
        resolved["till_number"] = preset.till_number
        resolved["paybill_number"] = ""

    return resolved, preset


def _validate_payee(payload):
    payee_type = payload.get("payee_type")
    if payee_type not in Payee.PayeeType.values:
        raise ValidationError("Invalid payee_type.")
    label = (payload.get("label") or "").strip()
    if not label:
        raise ValidationError("Payee label is required.")
    if payee_type == Payee.PayeeType.PAYBILL and not payload.get("paybill_number"):
        raise ValidationError("paybill_number is required for paybill payees.")
    if payee_type == Payee.PayeeType.TILL and not payload.get("till_number"):
        raise ValidationError("till_number is required for till payees.")
    if payee_type == Payee.PayeeType.MOBILE and not payload.get("phone_number"):
        raise ValidationError("phone_number is required for mobile payees.")
    if payee_type == Payee.PayeeType.BANK:
        if not payload.get("bank_code") or not payload.get("account_number"):
            raise ValidationError("bank_code and account_number are required for bank payees.")
        # The bank's name and paybill come from the Bank table; the user only gives code + account number.
        try:
            resolved = resolve_bank_destination(payload.get("bank_code"), payload.get("account_number"))
        except BankRoutingError as exc:
            raise ValidationError(str(exc))
        payload.update(bank_name=resolved["bank_name"], bank_code=resolved["bank_code"], account_number=resolved["account_number"])


def _category_lookup_key(value):
    key = slugify((value or "").strip()).replace("-", "_")
    return key or DEFAULT_EXPENSE_CATEGORY_SLUG


def _canonical_category_slug(value):
    key = _category_lookup_key(value)
    return LEGACY_EXPENSE_CATEGORY_ALIASES.get(key, key)


def seed_predefined_expense_categories():
    categories = []
    for definition in PREDEFINED_EXPENSE_CATEGORIES:
        category, created = ExpenseCategory.objects.get_or_create(
            slug=definition["slug"],
            defaults={
                "name": definition["name"],
                "description": definition["description"],
                "category_type": "PAYMENT",
                "icon": definition["icon"],
                "display_order": definition["display_order"],
                "active": True,
                "is_system_defined": True,
            },
        )
        if not created:
            for field in ["name", "description", "icon", "display_order"]:
                setattr(category, field, definition[field])
            category.category_type = "PAYMENT"
            category.is_system_defined = True
            category.save(update_fields=["name", "description", "category_type", "icon", "display_order", "is_system_defined", "updated_at"])
        categories.append(category)
    return categories


def ensure_expense_category(name):
    seed_predefined_expense_categories()
    slug = _canonical_category_slug(name)
    category = (
        ExpenseCategory.objects.filter(slug=slug, active=True).first()
        or ExpenseCategory.objects.filter(name__iexact=(name or "").strip(), active=True).first()
    )
    if not category:
        raise ValidationError("Select a valid predefined payment category.")
    return category


def create_payee(user, payload):
    resolved_payload, preset = _resolve_payee_preset(payload)
    _validate_payee(resolved_payload)
    organization = None
    if resolved_payload.get("organization_id"):
        organization = get_organization_for_user(
            user,
            resolved_payload["organization_id"],
            allowed_roles=[
                OrganizationMembership.Role.ADMIN,
                OrganizationMembership.Role.MAKER,
                OrganizationMembership.Role.CHECKER,
            ],
        )

    phone_number = normalize_phone_number(resolved_payload.get("phone_number"))
    expense_category = ensure_expense_category(resolved_payload.get("expense_category")).slug
    payee = Payee.objects.create(
        user=None if organization else user,
        organization=organization,
        preset=preset,
        payee_type=resolved_payload["payee_type"],
        label=resolved_payload["label"].strip(),
        account_reference=(resolved_payload.get("account_reference") or "").strip(),
        phone_number=phone_number,
        paybill_number=(resolved_payload.get("paybill_number") or "").strip(),
        till_number=(resolved_payload.get("till_number") or "").strip(),
        bank_name=(resolved_payload.get("bank_name") or "").strip(),
        bank_code=(resolved_payload.get("bank_code") or "").strip(),
        account_number=(resolved_payload.get("account_number") or "").strip(),
        expense_category=expense_category,
        active=resolved_payload.get("active", True),
    )
    AuditLog.objects.create(
        actor=user,
        action="payee.created",
        target_type="payee",
        target_id=payee.id,
        metadata={
            "payee_label": payee.label,
            "payee_type": payee.payee_type,
            "organization_id": str(payee.organization_id) if payee.organization_id else None,
        },
    )
    return payee


def get_payee_for_user(user, payee_id):
    payee = get_object_or_404(Payee, id=payee_id)
    if payee.organization_id:
        get_organization_for_user(
            user,
            payee.organization_id,
            allowed_roles=[
                OrganizationMembership.Role.ADMIN,
                OrganizationMembership.Role.MAKER,
                OrganizationMembership.Role.CHECKER,
            ],
        )
    elif payee.user_id != user.id:
        raise PermissionDeniedError("You do not own this payee.")
    return payee


def update_payee(user, payee_id, payload):
    payee = get_payee_for_user(user, payee_id)
    normalized_payload = _normalize_payee_payload(payload)
    candidate = {
        "payee_type": normalized_payload.get("payee_type", payee.payee_type),
        "label": normalized_payload.get("label", payee.label),
        "paybill_number": normalized_payload.get("paybill_number", payee.paybill_number),
        "till_number": normalized_payload.get("till_number", payee.till_number),
        "phone_number": normalize_phone_number(normalized_payload.get("phone_number", payee.phone_number)),
        "bank_name": normalized_payload.get("bank_name", payee.bank_name),
        "bank_code": normalized_payload.get("bank_code", payee.bank_code),
        "account_number": normalized_payload.get("account_number", payee.account_number),
    }
    _validate_payee(candidate)
    if candidate.get("payee_type") == Payee.PayeeType.BANK:
        # Keep the bank name/code/account in step with the Bank table lookup done during validation.
        normalized_payload.update({k: candidate[k] for k in ("bank_name", "bank_code", "account_number")})

    update_fields = []
    for field_name in [
        "payee_type",
        "label",
        "account_reference",
        "phone_number",
        "paybill_number",
        "till_number",
        "bank_name",
        "bank_code",
        "account_number",
        "expense_category",
        "active",
    ]:
        if field_name in normalized_payload:
            value = normalized_payload.get(field_name)
            if isinstance(getattr(payee, field_name), str):
                value = (value or "").strip()
            if field_name == "phone_number":
                value = normalize_phone_number(value)
            if field_name == "expense_category":
                value = ensure_expense_category(value).slug
            if field_name == "active":
                value = bool(value)
            setattr(payee, field_name, value)
            update_fields.append(field_name)

    if not update_fields:
        return payee

    payee.save(update_fields=update_fields + ["updated_at"])
    AuditLog.objects.create(
        actor=user,
        action="payee.updated",
        target_type="payee",
        target_id=payee.id,
        metadata={"fields": update_fields, "payee_label": payee.label, "payee_type": payee.payee_type},
    )
    return payee


def delete_payee(user, payee_id):
    payee = get_payee_for_user(user, payee_id)
    payee_identifier = payee.id
    payee_label = payee.label
    payee_type = payee.payee_type
    payee.delete()
    AuditLog.objects.create(
        actor=user,
        action="payee.deleted",
        target_type="payee",
        target_id=payee_identifier,
        metadata={"payee_label": payee_label, "payee_type": payee_type},
    )
    return payee_identifier


def create_schedule(user, payload):
    payee_id = payload.get("payee_id")
    amount_minor = payload.get("amount_minor")
    day_of_month = payload.get("day_of_month")
    if not payee_id or amount_minor is None or day_of_month is None:
        raise ValidationError("payee_id, amount_minor, and day_of_month are required.")
    if int(day_of_month) < 1 or int(day_of_month) > 31:
        raise ValidationError("day_of_month must be between 1 and 31.")
    payee = get_object_or_404(Payee, id=payee_id)
    if payee.user_id and payee.user_id != user.id:
        raise PermissionDeniedError("You do not own this payee.")
    if payee.organization_id:
        get_organization_for_user(
            user,
            payee.organization_id,
            allowed_roles=[
                OrganizationMembership.Role.ADMIN,
                OrganizationMembership.Role.MAKER,
            ],
        )

    interval_months = int(payload.get("interval_months") or 1)
    if interval_months < 1:
        raise ValidationError("interval_months must be at least 1.")
    next_due_date = _parse_date(payload.get("next_due_date")) if payload.get("next_due_date") else _compute_initial_due_date(int(day_of_month))

    schedule = PaymentSchedule.objects.create(
        payee=payee,
        amount_minor=_money_amount(amount_minor),
        day_of_month=int(day_of_month),
        interval_months=interval_months,
        next_due_date=next_due_date,
        requires_approval=bool(payload.get("requires_approval", False)),
        active=payload.get("active", True),
    )
    AuditLog.objects.create(
        actor=user,
        action="schedule.created",
        target_type="schedule",
        target_id=schedule.id,
        metadata={
            "payee_label": payee.label,
            "amount_minor": schedule.amount_minor,
            "day_of_month": schedule.day_of_month,
            "interval_months": schedule.interval_months,
            "next_due_date": schedule.next_due_date.isoformat(),
        },
    )
    return schedule


def get_schedule_for_user(user, schedule_id):
    schedule = get_object_or_404(PaymentSchedule.objects.select_related("payee"), id=schedule_id)
    if schedule.payee.organization_id:
        get_organization_for_user(
            user,
            schedule.payee.organization_id,
            allowed_roles=[
                OrganizationMembership.Role.ADMIN,
                OrganizationMembership.Role.MAKER,
                OrganizationMembership.Role.CHECKER,
            ],
        )
    elif schedule.payee.user_id != user.id:
        raise PermissionDeniedError("You do not own this schedule.")
    return schedule


def update_schedule(user, schedule_id, payload):
    schedule = get_schedule_for_user(user, schedule_id)
    update_fields = []

    if "payee_id" in payload and payload.get("payee_id"):
        payee = get_object_or_404(Payee, id=payload.get("payee_id"))
        if payee.user_id and payee.user_id != user.id:
            raise PermissionDeniedError("You do not own this payee.")
        if payee.organization_id:
            get_organization_for_user(
                user,
                payee.organization_id,
                allowed_roles=[
                    OrganizationMembership.Role.ADMIN,
                    OrganizationMembership.Role.MAKER,
                ],
            )
        if schedule.payee.organization_id != payee.organization_id:
            raise ValidationError("Schedule recipient must belong to the same workspace.")
        schedule.payee = payee
        update_fields.append("payee")

    if "amount_minor" in payload:
        amount_minor = _money_amount(payload.get("amount_minor"))
        if amount_minor <= 0:
            raise ValidationError("amount_minor must be greater than 0.")
        schedule.amount_minor = amount_minor
        update_fields.append("amount_minor")

    if "day_of_month" in payload:
        day_of_month = int(payload.get("day_of_month") or 0)
        if day_of_month < 1 or day_of_month > 31:
            raise ValidationError("day_of_month must be between 1 and 31.")
        schedule.day_of_month = day_of_month
        update_fields.append("day_of_month")

    if "interval_months" in payload:
        interval_months = int(payload.get("interval_months") or 0)
        if interval_months < 1:
            raise ValidationError("interval_months must be at least 1.")
        schedule.interval_months = interval_months
        update_fields.append("interval_months")

    if "next_due_date" in payload:
        schedule.next_due_date = _parse_date(payload.get("next_due_date"))
        update_fields.append("next_due_date")

    if "requires_approval" in payload:
        schedule.requires_approval = bool(payload.get("requires_approval"))
        update_fields.append("requires_approval")

    if "active" in payload:
        schedule.active = bool(payload.get("active"))
        update_fields.append("active")

    if not update_fields:
        return schedule

    schedule.save(update_fields=update_fields + ["updated_at"])
    AuditLog.objects.create(
        actor=user,
        action="schedule.updated",
        target_type="schedule",
        target_id=schedule.id,
        metadata={"fields": update_fields, "payee_label": schedule.payee.label, "amount_minor": schedule.amount_minor},
    )
    return schedule


def delete_schedule(user, schedule_id):
    schedule = get_schedule_for_user(user, schedule_id)
    schedule_identifier = schedule.id
    payee_label = schedule.payee.label
    schedule.delete()
    AuditLog.objects.create(
        actor=user,
        action="schedule.deleted",
        target_type="schedule",
        target_id=schedule_identifier,
        metadata={"payee_label": payee_label},
    )
    return schedule_identifier


def list_payees(user, organization_id=None, filters=None):
    filters = filters or {}
    if organization_id:
        organization = get_organization_for_user(user, organization_id)
        queryset = Payee.objects.filter(organization=organization)
    else:
        queryset = Payee.objects.filter(user=user)

    if filters.get("payee_type") in Payee.PayeeType.values:
        queryset = queryset.filter(payee_type=filters["payee_type"])
    if filters.get("active") is not None:
        queryset = queryset.filter(active=bool(filters["active"]))
    if filters.get("q"):
        term = filters["q"].strip()
        queryset = queryset.filter(
            Q(label__icontains=term)
            | Q(account_reference__icontains=term)
            | Q(phone_number__icontains=term)
            | Q(paybill_number__icontains=term)
            | Q(till_number__icontains=term)
            | Q(account_number__icontains=term)
        )
    return queryset.order_by("label", "created_at")


def list_payee_presets(filters=None):
    filters = filters or {}
    queryset = PayeePreset.objects.all()

    if filters.get("payee_type") in Payee.PayeeType.values:
        queryset = queryset.filter(payee_type=filters["payee_type"])

    active = filters.get("active")
    if active is None:
        queryset = queryset.filter(active=True)
    else:
        queryset = queryset.filter(active=bool(active))

    if filters.get("q"):
        term = filters["q"].strip()
        queryset = queryset.filter(
            Q(label__icontains=term)
            | Q(paybill_number__icontains=term)
            | Q(till_number__icontains=term)
            | Q(expense_category__icontains=term)
        )
    return queryset.order_by("label", "created_at")


def list_expense_categories(filters=None):
    filters = filters or {}
    seed_predefined_expense_categories()
    queryset = ExpenseCategory.objects.all()
    active = filters.get("active")
    if active is None:
        queryset = queryset.filter(active=True)
    else:
        queryset = queryset.filter(active=bool(active))
    if filters.get("q"):
        term = filters["q"].strip()
        queryset = queryset.filter(Q(name__icontains=term) | Q(slug__icontains=term) | Q(description__icontains=term))
    return queryset.order_by("display_order", "name", "created_at")


def list_banks(filters=None):
    filters = filters or {}
    queryset = Bank.objects.all()
    active = filters.get("active")
    if active is None:
        queryset = queryset.filter(active=True)
    else:
        queryset = queryset.filter(active=bool(active))
    if filters.get("q"):
        term = filters["q"].strip()
        queryset = queryset.filter(Q(name__icontains=term) | Q(code__icontains=term))
    return queryset.order_by("name", "code")


def list_schedules(user, organization_id=None, filters=None):
    filters = filters or {}
    if organization_id:
        organization = get_organization_for_user(user, organization_id)
        queryset = PaymentSchedule.objects.filter(payee__organization=organization)
    else:
        queryset = PaymentSchedule.objects.filter(payee__user=user)

    queryset = queryset.select_related("payee")
    if filters.get("active") is not None:
        queryset = queryset.filter(active=bool(filters["active"]))
    if filters.get("category"):
        queryset = queryset.filter(payee__expense_category=_canonical_category_slug(filters["category"]))
    if filters.get("q"):
        term = filters["q"].strip()
        queryset = queryset.filter(Q(payee__label__icontains=term) | Q(payee__account_reference__icontains=term))
    return queryset.order_by("next_due_date", "day_of_month", "payee__label")


def top_up_wallet(user, payload):
    amount_minor = _money_amount(payload.get("amount_minor"))
    if amount_minor <= 0:
        raise ValidationError("amount_minor must be greater than 0.")
    requested_wallet_type = payload.get("wallet_type", Account.AccountKind.PRIMARY)
    if requested_wallet_type not in Account.AccountKind.values:
        raise ValidationError("Invalid wallet_type.")

    if payload.get("organization_id"):
        if requested_wallet_type != Account.AccountKind.PRIMARY:
            raise ValidationError("Organization top-ups can only target the primary wallet.")
        organization = get_organization_for_user(
            user,
            payload["organization_id"],
            allowed_roles=[OrganizationMembership.Role.ADMIN, OrganizationMembership.Role.CHECKER],
        )
        wallet = ensure_organization_wallet(organization)
    else:
        primary_wallet, vault_wallet = ensure_user_wallets(user)
        if requested_wallet_type == Account.AccountKind.VAULT:
            if not vault_wallet:
                raise ValidationError("Vault top-ups are only available for individual accounts.")
            wallet = vault_wallet
        else:
            wallet = primary_wallet

    phone_number = payment_stk_phone_number(
        payload.get("phone_number")
        or payload.get("mobile_number")
        or payload.get("stk_phone_number")
        or user.phone_number
    )
    if not phone_number:
        raise ValidationError("A valid phone number is required to initiate wallet top-up STK.")
    payment_request = PaymentService(sandbox=should_simulate_wallet_topup(payload)).initiate_stk_push(
        wallet,
        amount_minor=amount_minor,
        phone_number=phone_number,
        idempotency_key=payload.get("idempotency_key") or "",
        metadata={
            "description": "Top up of funds",
            "entry_type": "TOP_UP",
            "payment_service": payload.get("payment_service", "payment_microservice"),
            "wallet_type": wallet.wallet_type,
            "stk_phone_number": phone_number,
            "base_amount_minor": amount_minor,
            "fee_amount_minor": 0,
            "gross_amount_minor": amount_minor,
            "status": "PROCESSING",
        },
    )
    wallet.refresh_from_db()
    if payment_request.status == "PROCESSING":
        queue_wallet_owner_notifications(
            wallet,
            "WALLET_TOPUP_REQUESTED",
            {
                "amount_minor": amount_minor,
                "phone_number": phone_number,
                "transaction_id": str(payment_request.transaction_id),
            },
            scheduled_for=timezone.now(),
        )
    return wallet


def list_wallet_ledger(user, organization_id=None, filters=None):
    filters = filters or {}
    if organization_id:
        organization = get_organization_for_user(user, organization_id)
        wallets = Account.objects.filter(organization=organization)
    else:
        wallets = Account.objects.filter(user=user)

    if filters.get("wallet_type") in Account.AccountKind.values:
        wallets = wallets.filter(account_kind=filters["wallet_type"])

    queryset = LedgerTransactionRecord.objects.select_related("account", "transaction_type").filter(account__in=wallets)
    if filters.get("entry_type"):
        queryset = queryset.filter(transaction_type__name=filters["entry_type"])
    if filters.get("direction") in LedgerTransactionRecord.Direction.values:
        queryset = queryset.filter(direction=filters["direction"])
    if filters.get("status") in LedgerTransactionRecord.Status.values:
        queryset = queryset.filter(status=filters["status"])
    return queryset.order_by("-created_at")


@transaction.atomic
def transfer_to_vault(user, payload):
    amount_minor = _money_amount(payload.get("amount_minor"))
    direction = (payload.get("direction") or "TO_VAULT").upper()
    if amount_minor <= 0:
        raise ValidationError("amount_minor must be greater than 0.")
    if direction not in {"TO_VAULT", "TO_PRIMARY"}:
        raise ValidationError("direction must be TO_VAULT or TO_PRIMARY.")
    primary_wallet, vault_wallet = ensure_user_wallets(user)
    if not vault_wallet:
        raise ValidationError("Vaulting is only available for individual accounts.")

    if direction == "TO_VAULT":
        if primary_wallet.available_balance_minor < amount_minor:
            raise ValidationError("Insufficient primary wallet balance.")
        debit_wallet = primary_wallet
        credit_wallet = vault_wallet
        debit_description = "Funds moved to vault"
        credit_description = "Funds received in vault"
    else:
        if vault_wallet.available_balance_minor < amount_minor:
            raise ValidationError("Insufficient vault balance.")
        debit_wallet = vault_wallet
        credit_wallet = primary_wallet
        debit_description = "Funds moved from vault"
        credit_description = "Funds returned to primary wallet"

    transfer_between_accounts(
        debit_wallet,
        credit_wallet,
        amount_minor=amount_minor,
        reference=generate_transaction_reference(),
        description=debit_description,
        metadata={
            "direction": direction,
            "base_amount_minor": amount_minor,
            "fee_amount_minor": 0,
            "gross_amount_minor": amount_minor,
            "status": "SUCCEEDED",
        },
    )
    primary_wallet.refresh_from_db()
    vault_wallet.refresh_from_db()
    return primary_wallet, vault_wallet


@transaction.atomic
def withdraw_to_mpesa(user, payload):
    amount_minor = _money_amount(payload.get("amount_minor"))
    logger.info(
        "payment.withdrawal.start user_id=%s amount_minor=%s simulate=%s",
        user.id,
        amount_minor,
        should_simulate_wallet_topup(payload),
    )
    if amount_minor <= 0:
        raise ValidationError("amount_minor must be greater than 0.")
    verify_payout_owner_approval(user, payload)

    phone_number = normalize_phone_number(payload.get("phone_number") or user.mpesa_withdrawal_phone or user.phone_number)
    if not phone_number:
        raise ValidationError("A valid M-Pesa withdrawal phone number is required.")

    primary_wallet, _ = ensure_user_wallets(user)
    logger.info(
        "payment.withdrawal.wallet_checked user_id=%s wallet_id=%s available_minor=%s requested_minor=%s",
        user.id,
        primary_wallet.id,
        primary_wallet.available_balance_minor,
        amount_minor,
    )
    if primary_wallet.available_balance_minor < amount_minor:
        raise ValidationError("Insufficient wallet balance.")

    payment_request = PaymentService(sandbox=should_simulate_wallet_topup(payload)).initiate_payout(
        primary_wallet,
        amount_minor=amount_minor,
        destination={"type": "MPESA", "phone_number": phone_number},
        idempotency_key=payload.get("idempotency_key") or "",
        metadata={
            "description": "Withdrawal of funds",
            "destination_type": "MPESA",
            "phone_number": phone_number,
            "requires_owner_approval": user.payouts_require_owner_approval,
            "status": "PENDING_APPROVAL" if user.payouts_require_owner_approval else "SUBMITTED",
            "base_amount_minor": amount_minor,
            "fee_amount_minor": 0,
            "gross_amount_minor": amount_minor,
        },
    )
    primary_wallet.refresh_from_db()
    logger.info(
        "payment.withdrawal.submitted user_id=%s wallet_id=%s payment_request_id=%s transaction_id=%s request_status=%s",
        user.id,
        primary_wallet.id,
        payment_request.id,
        payment_request.transaction_id,
        payment_request.status,
    )
    queue_wallet_owner_notifications(
        primary_wallet,
        "WALLET_WITHDRAWAL_REQUESTED",
        {
            "amount_minor": amount_minor,
            "phone_number": phone_number,
            "transaction_id": str(payment_request.transaction_id),
        },
        scheduled_for=timezone.now(),
    )
    AuditLog.objects.create(
        actor=user,
        action="wallet.withdrawal_requested",
        target_type="wallet",
        target_id=primary_wallet.id,
        metadata={
            "amount_minor": amount_minor,
            "phone_number": phone_number,
            "transaction_id": str(payment_request.transaction_id),
            "requires_owner_approval": user.payouts_require_owner_approval,
        },
    )
    return primary_wallet, payment_request.transaction


def _build_destination_from_payee(payee):
    destination = {
        "account_reference": payee.account_reference,
        "phone_number": payee.phone_number,
        "paybill_number": payee.paybill_number,
        "till_number": payee.till_number,
        "bank_name": payee.bank_name,
        "bank_code": payee.bank_code,
        "account_number": payee.account_number,
    }
    if payee.payee_type == Payee.PayeeType.BANK:
        destination.update(_bank_destination(payee.bank_code, payee.account_number))
    return destination


def _bank_destination(bank_code, account_number):
    """Bank payouts go to the bank's M-PESA paybill with the account number as the account reference."""
    try:
        return resolve_bank_destination(bank_code, account_number)
    except BankRoutingError as exc:
        raise ValidationError(str(exc))


def calculate_payout_fee_amount_minor(amount_minor):
    amount = _money_amount(amount_minor)
    fee_minor = max(Decimal("0"), (amount * Decimal(SERVICE_FEE_BPS) / Decimal(10000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    logger.info(
        "payment.fee.calculated amount_minor=%s fee_bps=%s fee_amount_minor=%s total_amount_minor=%s",
        amount,
        SERVICE_FEE_BPS,
        fee_minor,
        amount + fee_minor,
    )
    return fee_minor


def _calculate_instruction_fee(amount_minor):
    return calculate_payout_fee_amount_minor(amount_minor)


def _batch_required_total(batch):
    return int(batch.total_amount_minor or 0) + int(batch.fee_amount_minor or 0)


def _batch_spendable_wallet(batch):
    if batch.organization_id:
        return ensure_organization_wallet(batch.organization)
    if not batch.user_id:
        raise ValidationError("A user-backed wallet is required for this payout.")
    primary_wallet, _ = ensure_user_wallets(batch.user)
    return primary_wallet


def ensure_wallet_covers_batch(batch):
    """'Pay from wallet' only ever debits the wallet: refuse up front when the balance is short
    instead of silently sending an M-Pesa prompt for the difference (that is what 'STK push' is for)."""
    if batch.payment_mode != PaymentBatch.PaymentMode.WALLET:
        return
    wallet = _batch_spendable_wallet(batch)
    required_total = _batch_required_total(batch)
    if wallet.available_balance_minor < required_total:
        raise ValidationError(
            f"Wallet balance KES {wallet.available_balance_minor:,.2f} is not enough for this payment "
            f"(KES {required_total:,.2f} including fees). Top up your wallet or pay with STK push."
        )


def _batch_collection_actor(batch, actor=None):
    collection_actor = actor or batch.user or batch.approved_by or batch.submitted_by
    if not collection_actor:
        raise ValidationError("A funding phone number is required before this payout can run.")
    return collection_actor


def _queue_batch_wallet_collection(batch, actor, amount_minor, *, reason):
    logger.info(
        "payment.batch.collection.queue_start batch_id=%s actor_id=%s amount_minor=%s reason=%s",
        batch.id,
        actor.id if actor else None,
        amount_minor,
        reason,
    )
    collection_actor = _batch_collection_actor(batch, actor)
    phone_number = payment_stk_phone_number(collection_actor.phone_number)
    if not phone_number:
        raise ValidationError("A valid phone number is required to fund the wallet before payout.")
    from_status = batch.status
    batch.status = PaymentBatch.Status.PROCESSING
    batch.metadata["orchestration_stage"] = "AWAITING_WALLET_FUNDING"
    batch.metadata["collection_status"] = "PROCESSING"
    amount_minor = _money_amount(amount_minor)
    batch.metadata["collection_amount_minor"] = amount_minor
    batch.metadata["collection_reason"] = reason
    batch.metadata["collection_phone_number"] = phone_number
    batch.save(update_fields=["status", "metadata", "updated_at"])
    if batch.organization_id:
        collection_account = get_or_create_organization_account(batch.organization)
    else:
        collection_account = get_or_create_user_account(collection_actor)
    collection_sandbox = (not payment_microservice_dispatch_enabled()) or bool(getattr(settings, "PAYMENT_MICROSERVICE_SANDBOX", False))
    collection_request = PaymentService(sandbox=collection_sandbox).initiate_stk_push(
        collection_account,
        amount_minor=amount_minor,
        phone_number=phone_number,
        idempotency_key=f"quick-pay-stk-collection:{batch.id}",
        metadata={
            "batch_id": str(batch.id),
            "purpose": "batch_collection",
            "funding_reason": reason,
        },
        submit=False,
    )
    batch.metadata["collection_request_id"] = collection_request.request_id
    batch.metadata["collection_originator_ref"] = collection_request.originator_ref
    batch.metadata["collection_transaction_id"] = str(collection_request.transaction_id)
    batch.save(update_fields=["metadata", "updated_at"])
    record_transaction_event(
        "payment_batch",
        batch.id,
        "payment_batch.wallet_funding_requested",
        actor=collection_actor,
        from_status=from_status,
        to_status=batch.status,
        payload={
            "amount_minor": amount_minor,
            "reason": reason,
            "phone_number": phone_number,
            "wallet_source": "PRIMARY",
        },
    )
    event = OutboxEvent.objects.create(
        topic="collection.stk.requested",
        aggregate_type="payment_batch",
        aggregate_id=batch.id,
        payload={
            "amount_minor": amount_minor,
            "phone_number": phone_number,
            "reason": reason,
        },
    )
    logger.info(
        "payment.batch.collection.outbox_created batch_id=%s event_id=%s amount_minor=%s phone_present=%s",
        batch.id,
        event.id,
        amount_minor,
        bool(phone_number),
    )
    dispatch_outbox_event_inline(event)
    return batch


def _recalculate_batch_fee(batch):
    batch.fee_amount_minor = batch.instructions.aggregate(total=Sum("fee_amount_minor"))["total"] or 0
    batch.save(update_fields=["fee_amount_minor", "updated_at"])
    return batch.fee_amount_minor


def _queue_instruction_dispatches(batch):
    logger.info("payment.batch.instructions.queue_start batch_id=%s", batch.id)
    for instruction in batch.instructions.filter(status=PaymentInstruction.Status.PENDING):
        already_queued = OutboxEvent.objects.filter(
            topic="payment.instruction.dispatch",
            aggregate_type="payment_instruction",
            aggregate_id=instruction.id,
            status__in=[OutboxEvent.Status.PENDING, OutboxEvent.Status.PROCESSING, OutboxEvent.Status.DONE],
        ).exists()
        if already_queued:
            logger.info(
                "payment.instruction.dispatch.already_queued instruction_id=%s batch_id=%s",
                instruction.id,
                batch.id,
            )
            continue
        event = OutboxEvent.objects.create(
            topic="payment.instruction.dispatch",
            aggregate_type="payment_instruction",
            aggregate_id=instruction.id,
            payload={"batch_id": str(batch.id)},
        )
        logger.info(
            "payment.instruction.dispatch.outbox_created instruction_id=%s batch_id=%s event_id=%s amount_minor=%s recipient_type=%s",
            instruction.id,
            batch.id,
            event.id,
            instruction.amount_minor,
            instruction.recipient_type,
        )
        dispatch_outbox_event_inline(event)


def _ensure_batch_payout_transaction(batch):
    existing_transaction_id = (batch.metadata or {}).get("ledger_transaction_id")
    if existing_transaction_id:
        return LedgerTransactionRecord.objects.get(id=existing_transaction_id)

    required_total = _batch_required_total(batch)
    if required_total <= 0:
        raise ValidationError("Payout amount must be greater than zero.")

    wallet = _batch_spendable_wallet(batch)
    reference = generate_transaction_reference()
    ledger_tx = initiate_payout(
        wallet,
        amount_minor=required_total,
        reference=reference,
        idempotency_key=_wallet_idempotency_key("batch-disbursement", str(batch.id)),
        description="Batch disbursement",
        metadata={
            "description": "Batch disbursement",
            "batch_id": str(batch.id),
            "base_amount_minor": batch.total_amount_minor,
            "fee_amount_minor": batch.fee_amount_minor,
            "gross_amount_minor": required_total,
            "status": "PROCESSING",
        },
    )
    batch.metadata["ledger_transaction_id"] = str(ledger_tx.id)
    batch.metadata["payout_transaction_status"] = ledger_tx.status
    batch.save(update_fields=["metadata", "updated_at"])
    logger.info(
        "payment.batch.payout_transaction_created batch_id=%s ledger_transaction_id=%s amount_minor=%s",
        batch.id,
        ledger_tx.id,
        required_total,
    )
    return ledger_tx


class PaymentOrchestrationEngine:
    def __init__(self, batch, actor=None):
        self.batch = batch
        self.actor = actor

    @property
    def required_total_minor(self):
        return self.batch.total_amount_minor + self.batch.fee_amount_minor

    def spendable_wallet(self):
        wallet = ensure_organization_wallet(self.batch.organization) if self.batch.organization_id else ensure_user_wallets(self.batch.user)[0]
        if wallet.account_kind != Account.AccountKind.PRIMARY:
            raise ValidationError("Payouts can only be funded from the primary wallet.")
        return wallet

    def collection_phone_number(self):
        candidate = self.batch.user or self.batch.approved_by or self.batch.submitted_by or self.actor
        phone_number = payment_stk_phone_number(getattr(candidate, "phone_number", ""))
        if not phone_number:
            raise ValidationError("A valid phone number is required to fund the wallet before payout.")
        return phone_number

    def mark_processing(self, payload):
        from_status = self.batch.status
        self.batch.status = PaymentBatch.Status.PROCESSING
        self.batch.metadata["orchestration_stage"] = payload.get("orchestration_stage") or "processing"
        self.batch.save(update_fields=["status", "metadata", "updated_at"])
        record_transaction_event(
            "payment_batch",
            self.batch.id,
            "payment_batch.processing",
            actor=self.actor,
            from_status=from_status,
            to_status=self.batch.status,
            payload=payload,
        )

    def request_wallet_funding(self, *, reason):
        self.mark_processing({"dispatch": "collection.stk.requested", "orchestration_stage": "awaiting_wallet_funding", "reason": reason})
        event = OutboxEvent.objects.create(
            topic="collection.stk.requested",
            aggregate_type="payment_batch",
            aggregate_id=self.batch.id,
            payload={
                "amount_minor": self.required_total_minor,
                "phone_number": self.collection_phone_number(),
                "reason": "Wallet funding before payout",
            },
        )
        logger.info(
            "payment.orchestration.collection_queued batch_id=%s event_id=%s amount_minor=%s",
            self.batch.id,
            event.id,
            self.required_total_minor,
        )
        dispatch_outbox_event_inline(event)
        return self.batch

    def queue_payouts(self):
        self.batch.metadata["orchestration_stage"] = "payout_dispatch_queued"
        self.batch.metadata["instruction_dispatch_queued_at"] = timezone.now().isoformat()
        self.batch.save(update_fields=["metadata", "updated_at"])
        _queue_instruction_dispatches(self.batch)
        logger.info("payment.orchestration.payouts_queued batch_id=%s instruction_count=%s", self.batch.id, self.batch.instructions.count())
        return self.batch


def _mark_batch_success(batch, actor=None):
    from_status = batch.status
    batch.status = PaymentBatch.Status.SUCCEEDED
    batch.processed_at = timezone.now()
    batch.save(update_fields=["status", "processed_at", "updated_at"])
    record_transaction_event(
        "payment_batch",
        batch.id,
        "payment_batch.succeeded",
        actor=actor,
        from_status=from_status,
        to_status=batch.status,
        payload={"total_amount_minor": batch.total_amount_minor, "fee_amount_minor": batch.fee_amount_minor},
    )
    schedule_ids = batch.metadata.get("schedule_ids") or []
    if schedule_ids:
        for schedule in PaymentSchedule.objects.filter(id__in=schedule_ids):
            schedule.next_due_date = _add_months(schedule.next_due_date, schedule.interval_months, schedule.day_of_month)
            schedule.save(update_fields=["next_due_date", "updated_at"])
    OutboxEvent.objects.create(
        topic="payment.batch.succeeded",
        aggregate_type="payment_batch",
        aggregate_id=batch.id,
        payload={"total_amount_minor": batch.total_amount_minor, "fee_amount_minor": batch.fee_amount_minor},
    )
    if actor:
        queue_notifications_for_user(
            actor,
            "PAYMENT_SUCCESS",
            _payment_success_notification_context(batch, actor),
            scheduled_for=timezone.now(),
        )


def _mark_batch_failure(batch, actor, reason, status=PaymentBatch.Status.FAILED):
    from_status = batch.status
    batch.status = status
    batch.processed_at = timezone.now()
    batch.save(update_fields=["status", "processed_at", "updated_at"])
    record_transaction_event(
        "payment_batch",
        batch.id,
        "payment_batch.failed",
        actor=actor,
        from_status=from_status,
        to_status=batch.status,
        payload={"reason": reason},
    )
    queue_notifications_for_user(
        actor,
        "PAYMENT_FAILURE",
        {"batch_id": str(batch.id), "reason": reason, "status": status},
        scheduled_for=timezone.now(),
    )


def record_batch_failure(batch, reason, status=PaymentBatch.Status.FAILED):
    actor = _batch_notification_user(batch)
    if actor:
        _mark_batch_failure(batch, actor, reason, status=status)
    else:
        from_status = batch.status
        batch.status = status
        batch.processed_at = timezone.now()
        batch.save(update_fields=["status", "processed_at", "updated_at"])
        record_transaction_event(
            "payment_batch",
            batch.id,
            "payment_batch.failed",
            from_status=from_status,
            to_status=batch.status,
            payload={"reason": reason},
        )


def _batch_notification_user(batch):
    return batch.user or batch.approved_by or batch.submitted_by


def _instruction_destination_phone(instruction):
    destination = instruction.destination or {}
    return destination.get("phone_number") or destination.get("account_number") or ""


def _payment_success_notification_context(batch, user):
    context = {
        "batch_id": str(batch.id),
        "total_amount_minor": batch.total_amount_minor,
        "sender_name": user.full_name if user else "",
        "sender_phone_number": user.phone_number if user else "",
    }
    instructions = list(batch.instructions.all()[:2])
    if len(instructions) == 1:
        instruction = instructions[0]
        context.update(
            {
                "amount_minor": instruction.amount_minor,
                "recipient_name": instruction.recipient_name,
                "recipient_phone_number": _instruction_destination_phone(instruction),
                "recipient_type": instruction.recipient_type,
            }
        )
    else:
        context["payout_count"] = batch.instructions.count()
    return context


@transaction.atomic
def pay_individual_due_items(user, payload):
    if not can_access_individual_features(user):
        raise PermissionDeniedError("Only individual or superadmin users can use pay-all.")
    verify_payout_owner_approval(user, payload)

    schedule_ids = payload.get("schedule_ids")
    payment_mode = payload.get("payment_mode", user.default_payment_mode)
    if payment_mode not in PaymentBatch.PaymentMode.values:
        raise ValidationError("Invalid payment_mode.")

    schedules = PaymentSchedule.objects.filter(payee__user=user, active=True, payee__active=True).select_related("payee")
    if schedule_ids:
        schedules = schedules.filter(id__in=schedule_ids)
    else:
        schedules = schedules.filter(next_due_date__lte=timezone.localdate())
    schedules = list(schedules)
    if not schedules:
        raise ValidationError("No active schedules found for payment.")

    batch = PaymentBatch.objects.create(
        batch_kind=PaymentBatch.BatchKind.INDIVIDUAL_MONTHLY,
        status=PaymentBatch.Status.PENDING_APPROVAL if user.payouts_require_owner_approval else PaymentBatch.Status.PROCESSING,
        payment_mode=payment_mode,
        user=user,
        scheduled_for=timezone.localdate(),
        description="Individual pay-all execution",
        submitted_by=user,
        submitted_at=timezone.now() if user.payouts_require_owner_approval else None,
        metadata={
            "schedule_ids": [str(schedule.id) for schedule in schedules],
            "requires_owner_approval": user.payouts_require_owner_approval,
        },
    )
    for schedule in schedules:
        PaymentInstruction.objects.create(
            batch=batch,
            payee=schedule.payee,
            recipient_name=schedule.payee.label,
            recipient_type=schedule.payee.payee_type,
            destination=_build_destination_from_payee(schedule.payee),
            amount_minor=schedule.amount_minor,
            fee_amount_minor=_calculate_instruction_fee(schedule.amount_minor),
            category=schedule.payee.expense_category,
            external_reference=schedule.payee.account_reference,
        )
    batch.recalculate_totals()
    _recalculate_batch_fee(batch)
    if user.payouts_require_owner_approval:
        AuditLog.objects.create(
            actor=user,
            action="individual_batch.pending_owner_approval",
            target_type="batch",
            target_id=batch.id,
            metadata={
                "batch_description": batch.description,
                "instruction_count": batch.instructions.count(),
                "amount_minor": batch.total_amount_minor,
                "fee_amount_minor": batch.fee_amount_minor,
            },
        )
        return batch
    ensure_wallet_covers_batch(batch)
    settle_batch(batch, actor=user, simulate_collection=should_simulate_payment_collection(payment_mode, payload))
    return batch


def run_due_wallet_autopayments(run_date=None):
    run_date = run_date or timezone.localdate()
    processed = 0
    users = User.objects.filter(
        default_payment_mode=User.PaymentMode.WALLET,
        payees__schedules__active=True,
        payees__active=True,
        payees__schedules__next_due_date__lte=run_date,
        payees__schedules__requires_approval=False,
    ).filter(account_type__in=[User.AccountType.INDIVIDUAL, User.AccountType.SUPERADMIN]).distinct()

    for user in users:
        already_processed = PaymentBatch.objects.filter(
            user=user,
            batch_kind=PaymentBatch.BatchKind.INDIVIDUAL_MONTHLY,
            scheduled_for=run_date,
            status__in=[PaymentBatch.Status.PENDING_APPROVAL, PaymentBatch.Status.PROCESSING, PaymentBatch.Status.SUCCEEDED],
        ).exists()
        if already_processed:
            continue
        schedules = PaymentSchedule.objects.filter(
            payee__user=user,
            active=True,
            payee__active=True,
            next_due_date__lte=run_date,
            requires_approval=False,
        ).values_list("id", flat=True)
        if schedules:
            pay_individual_due_items(
                user,
                {
                    "payment_mode": PaymentBatch.PaymentMode.WALLET,
                    "schedule_ids": list(schedules),
                },
            )
            processed += 1
    return processed


def _create_instruction_from_row(batch, row):
    recipient_type = row.get("recipient_type")
    if recipient_type not in Payee.PayeeType.values:
        raise ValidationError(f"Invalid recipient_type in CSV row: {recipient_type}")
    amount_minor = _money_amount(row.get("amount_minor"))
    if amount_minor <= 0:
        raise ValidationError("CSV amount_minor must be greater than 0.")
    destination = {
        "phone_number": normalize_phone_number(row.get("phone_number")),
        "paybill_number": (row.get("paybill_number") or "").strip(),
        "till_number": (row.get("till_number") or "").strip(),
        "bank_name": (row.get("bank_name") or "").strip(),
        "bank_code": (row.get("bank_code") or "").strip(),
        "account_number": (row.get("account_number") or "").strip(),
        "account_reference": (row.get("account_reference") or "").strip(),
    }
    if recipient_type == Payee.PayeeType.BANK:
        destination.update(_bank_destination(destination["bank_code"], destination["account_number"]))
    PaymentInstruction.objects.create(
        batch=batch,
        recipient_name=(row.get("recipient_name") or "").strip() or "Unnamed Recipient",
        recipient_type=recipient_type,
        destination=destination,
        amount_minor=amount_minor,
        fee_amount_minor=_calculate_instruction_fee(amount_minor),
        category=ensure_expense_category(row.get("category")).slug,
        external_reference=(row.get("external_reference") or "").strip(),
    )


@transaction.atomic
def upload_corporate_batch(user, payload):
    organization_id = payload.get("organization_id")
    organization = get_organization_for_user(
        user,
        organization_id,
        allowed_roles=[OrganizationMembership.Role.ADMIN, OrganizationMembership.Role.MAKER],
    )
    csv_content = payload.get("csv_content")
    if not csv_content:
        raise ValidationError("csv_content is required.")
    scheduled_for = _parse_date(payload.get("scheduled_for") or timezone.localdate())
    payment_mode = payload.get("payment_mode", PaymentBatch.PaymentMode.WALLET)
    if payment_mode not in PaymentBatch.PaymentMode.values:
        raise ValidationError("Invalid payment_mode.")

    batch = PaymentBatch.objects.create(
        batch_kind=PaymentBatch.BatchKind.CORPORATE_UPLOAD,
        status=PaymentBatch.Status.DRAFT,
        payment_mode=payment_mode,
        organization=organization,
        scheduled_for=scheduled_for,
        description=(payload.get("description") or "Corporate upload batch").strip(),
        source_file_name=(payload.get("source_file_name") or "upload.csv").strip(),
        submitted_by=user,
    )

    reader = csv.DictReader(io.StringIO(csv_content))
    if not reader.fieldnames:
        raise ValidationError("CSV content must include a header row.")
    for row in reader:
        _create_instruction_from_row(batch, row)

    if not batch.instructions.exists():
        raise ValidationError("CSV did not contain any payment rows.")

    batch.recalculate_totals()
    _recalculate_batch_fee(batch)
    AuditLog.objects.create(
        actor=user,
        action="batch.uploaded",
        target_type="batch",
        target_id=batch.id,
        metadata={
            "batch_description": batch.description,
            "source_file_name": batch.source_file_name,
            "instruction_count": batch.instructions.count(),
            "amount_minor": batch.total_amount_minor,
            "fee_amount_minor": batch.fee_amount_minor,
            "organization_id": str(organization.id),
            "organization_name": organization.name,
        },
    )
    return batch


@transaction.atomic
def submit_batch_for_approval(user, batch_id):
    batch = get_object_or_404(
        PaymentBatch.objects.select_related("organization"),
        id=batch_id,
        batch_kind=PaymentBatch.BatchKind.CORPORATE_UPLOAD,
    )
    get_organization_for_user(
        user,
        batch.organization_id,
        allowed_roles=[OrganizationMembership.Role.ADMIN, OrganizationMembership.Role.MAKER],
    )
    if batch.status != PaymentBatch.Status.DRAFT:
        raise ValidationError("Only draft batches can be submitted.")
    from_status = batch.status
    batch.status = PaymentBatch.Status.PENDING_APPROVAL
    batch.submitted_by = user
    batch.submitted_at = timezone.now()
    approval_history = list(batch.metadata.get("approval_history") or [])
    approval_history.append(
        {
            "action": "SUBMITTED",
            "actor_user_id": str(user.id),
            "at": timezone.now().isoformat(),
        }
    )
    batch.metadata["approval_history"] = approval_history
    batch.save(update_fields=["status", "submitted_by", "submitted_at", "metadata", "updated_at"])
    record_transaction_event(
        "payment_batch",
        batch.id,
        "payment_batch.submitted",
        actor=user,
        from_status=from_status,
        to_status=batch.status,
        payload={"organization_id": str(batch.organization_id), "instruction_count": batch.instructions.count()},
    )

    checker_members = OrganizationMembership.objects.filter(
        organization=batch.organization,
        is_active=True,
        role__in=[OrganizationMembership.Role.CHECKER, OrganizationMembership.Role.ADMIN],
    ).select_related("user")
    for member in checker_members:
        queue_notifications_for_user(
            member.user,
            "APPROVAL_REQUEST",
            {"batch_id": str(batch.id), "total_amount_minor": batch.total_amount_minor},
            scheduled_for=timezone.now(),
        )
    AuditLog.objects.create(
        actor=user,
        action="batch.submitted",
        target_type="batch",
        target_id=batch.id,
        metadata={
            "batch_description": batch.description,
            "instruction_count": batch.instructions.count(),
            "amount_minor": batch.total_amount_minor,
            "fee_amount_minor": batch.fee_amount_minor,
            "organization_id": str(batch.organization_id),
            "organization_name": batch.organization.name if batch.organization_id else None,
        },
    )
    return batch


@transaction.atomic
def approve_batch(user, batch_id):
    batch = get_object_or_404(
        PaymentBatch.objects.select_related("organization", "user", "submitted_by"),
        id=batch_id,
    )
    if batch.organization_id:
        get_organization_for_user(
            user,
            batch.organization_id,
            allowed_roles=[OrganizationMembership.Role.ADMIN, OrganizationMembership.Role.CHECKER],
        )
    elif batch.user_id != user.id and not can_manage_all_organizations(user):
        raise PermissionDeniedError("You cannot approve this payout batch.")
    if batch.status != PaymentBatch.Status.PENDING_APPROVAL:
        raise ValidationError("Only pending approval batches can be approved.")

    from_status = batch.status
    batch.status = PaymentBatch.Status.APPROVED
    batch.approved_by = user
    batch.approved_at = timezone.now()
    approval_history = list(batch.metadata.get("approval_history") or [])
    approval_history.append(
        {
            "action": "APPROVED",
            "actor_user_id": str(user.id),
            "at": timezone.now().isoformat(),
        }
    )
    batch.metadata["approval_history"] = approval_history
    batch.save(update_fields=["status", "approved_by", "approved_at", "metadata", "updated_at"])
    record_transaction_event(
        "payment_batch",
        batch.id,
        "payment_batch.approved",
        actor=user,
        from_status=from_status,
        to_status=batch.status,
        payload={"organization_id": str(batch.organization_id) if batch.organization_id else None},
    )
    if batch.submitted_by_id and batch.submitted_by_id != user.id:
        queue_notifications_for_user(
            batch.submitted_by,
            "BATCH_APPROVED",
            {"batch_id": str(batch.id), "organization_id": str(batch.organization_id)},
            scheduled_for=timezone.now(),
        )
    ensure_wallet_covers_batch(batch)
    settle_batch(batch, actor=user, simulate_collection=should_simulate_payment_collection(batch.payment_mode))
    AuditLog.objects.create(
        actor=user,
        action="batch.approved",
        target_type="batch",
        target_id=batch.id,
        metadata={
            "batch_description": batch.description,
            "instruction_count": batch.instructions.count(),
            "amount_minor": batch.total_amount_minor,
            "fee_amount_minor": batch.fee_amount_minor,
            "organization_id": str(batch.organization_id) if batch.organization_id else None,
            "organization_name": batch.organization.name if batch.organization_id else None,
        },
    )
    return batch


@transaction.atomic
def reject_batch(user, batch_id, payload):
    batch = get_object_or_404(
        PaymentBatch.objects.select_related("organization", "submitted_by", "user"),
        id=batch_id,
    )
    if batch.organization_id:
        get_organization_for_user(
            user,
            batch.organization_id,
            allowed_roles=[OrganizationMembership.Role.ADMIN, OrganizationMembership.Role.CHECKER],
        )
    elif batch.user_id != user.id and not can_manage_all_organizations(user):
        raise PermissionDeniedError("You cannot reject this payout batch.")
    if batch.status != PaymentBatch.Status.PENDING_APPROVAL:
        raise ValidationError("Only pending approval batches can be rejected.")

    rejection_reason = (payload.get("reason") or "").strip()
    if not rejection_reason:
        raise ValidationError("reason is required.")

    from_status = batch.status
    batch.status = PaymentBatch.Status.REJECTED
    approval_history = list(batch.metadata.get("approval_history") or [])
    approval_history.append(
        {
            "action": "REJECTED",
            "actor_user_id": str(user.id),
            "at": timezone.now().isoformat(),
            "reason": rejection_reason,
        }
    )
    batch.metadata["approval_history"] = approval_history
    batch.metadata["rejection_reason"] = rejection_reason
    batch.processed_at = timezone.now()
    batch.save(update_fields=["status", "metadata", "processed_at", "updated_at"])
    record_transaction_event(
        "payment_batch",
        batch.id,
        "payment_batch.rejected",
        actor=user,
        from_status=from_status,
        to_status=batch.status,
        payload={"reason": rejection_reason},
    )

    if batch.submitted_by_id and batch.submitted_by_id != user.id:
        queue_notifications_for_user(
            batch.submitted_by,
            "BATCH_REJECTED",
            {
                "batch_id": str(batch.id),
                "organization_id": str(batch.organization_id),
                "reason": rejection_reason,
            },
            scheduled_for=timezone.now(),
        )
    AuditLog.objects.create(
        actor=user,
        action="batch.rejected",
        target_type="batch",
        target_id=batch.id,
        metadata={
            "reason": rejection_reason,
            "batch_description": batch.description,
            "instruction_count": batch.instructions.count(),
            "organization_id": str(batch.organization_id) if batch.organization_id else None,
            "organization_name": batch.organization.name if batch.organization_id else None,
        },
    )
    return batch


@transaction.atomic
def settle_batch(batch, actor, simulate_collection=True):
    logger.info(
        "payment.batch.settle.start batch_id=%s actor_id=%s payment_mode=%s simulate_collection=%s status=%s",
        batch.id,
        actor.id if actor else None,
        batch.payment_mode,
        simulate_collection,
        batch.status,
    )
    required_total = _batch_required_total(batch)
    logger.info("payment.batch.settle.total batch_id=%s required_total_minor=%s", batch.id, required_total)
    if batch.payment_mode == PaymentBatch.PaymentMode.WALLET:
        wallet = _batch_spendable_wallet(batch)
        logger.info(
            "payment.batch.settle.wallet_check batch_id=%s wallet_id=%s available_minor=%s required_total_minor=%s",
            batch.id,
            wallet.id,
            wallet.available_balance_minor,
            required_total,
        )
        if wallet.available_balance_minor < required_total:
            shortfall_minor = required_total - wallet.available_balance_minor
            return _queue_batch_wallet_collection(
                batch,
                actor,
                shortfall_minor,
                reason="wallet_shortfall_before_payout",
            )

        reference = generate_transaction_reference()
        ledger_tx = initiate_payout(
            wallet,
            amount_minor=required_total,
            reference=reference,
            idempotency_key=_wallet_idempotency_key("batch-disbursement", str(batch.id)),
            description="Batch disbursement",
            metadata={
                "description": "Batch disbursement",
                "batch_id": str(batch.id),
                "base_amount_minor": batch.total_amount_minor,
                "fee_amount_minor": batch.fee_amount_minor,
                "gross_amount_minor": required_total,
                "status": "PROCESSING" if payment_microservice_dispatch_enabled() and not simulate_collection else "SUCCEEDED",
            },
            reserve=True,
        )
        batch.metadata["ledger_transaction_id"] = str(ledger_tx.id)
        batch.metadata["orchestration_stage"] = (
            "PAYOUT_PENDING_PROVIDER_CALLBACK"
            if payment_microservice_dispatch_enabled() and not simulate_collection
            else "WALLET_RESERVED_FOR_PAYOUT"
        )
        batch.save(update_fields=["metadata", "updated_at"])
        logger.info(
            "payment.batch.settle.ledger_created batch_id=%s ledger_transaction_id=%s reserve_wallet=%s orchestration_stage=%s",
            batch.id,
            ledger_tx.id,
            True,
            batch.metadata.get("orchestration_stage"),
        )
        if not payment_microservice_dispatch_enabled() or simulate_collection:
            logger.info("payment.batch.settle.complete_local_payout batch_id=%s ledger_transaction_id=%s", batch.id, ledger_tx.id)
            complete_payout(ledger_tx)
        wallet.refresh_from_db()
        low_wallet_threshold = getattr(settings, "NOTIFY_LOW_WALLET_THRESHOLD_MINOR", 0)
        if low_wallet_threshold and wallet.available_balance_minor < low_wallet_threshold:
            queue_wallet_owner_notifications(
                wallet,
                "WALLET_LOW",
                {
                    "batch_id": str(batch.id),
                    "wallet_balance_minor": wallet.available_balance_minor,
                    "total_amount_minor": low_wallet_threshold,
                    "shortfall_minor": low_wallet_threshold - wallet.available_balance_minor,
                    "schedule_count": batch.instructions.count(),
                },
                scheduled_for=timezone.now(),
            )
        if payment_microservice_dispatch_enabled() and not simulate_collection:
            from_status = batch.status
            batch.status = PaymentBatch.Status.PROCESSING
            batch.save(update_fields=["status", "updated_at"])
            record_transaction_event(
                "payment_batch",
                batch.id,
                "payment_batch.processing",
                actor=actor,
                from_status=from_status,
                to_status=batch.status,
                payload={"dispatch": "payment_microservice"},
            )
            _queue_instruction_dispatches(batch)
            logger.info("payment.batch.wallet.dispatch_queued batch_id=%s instruction_count=%s", batch.id, batch.instructions.count())
            return batch
    else:
        if not simulate_collection:
            logger.info(
                "payment.batch.settle.stk_collection_required batch_id=%s required_total_minor=%s",
                batch.id,
                required_total,
            )
            return _queue_batch_wallet_collection(
                batch,
                actor,
                required_total,
                reason="stk_selected_before_payout",
            )

    batch.instructions.update(status=PaymentInstruction.Status.SUCCEEDED, failure_reason="")
    logger.info("payment.batch.settle.local_success batch_id=%s instruction_count=%s", batch.id, batch.instructions.count())
    _mark_batch_success(batch, actor=actor)
    return batch


def mark_batch_collection_complete(batch, microservice_response):
    if batch.metadata.get("collection_status") == "SUCCEEDED" and batch.metadata.get("instruction_dispatch_queued_at"):
        logger.info("payment.batch.collection.already_complete batch_id=%s", batch.id)
        return batch
    logger.info("payment.batch.collection.complete batch_id=%s response_keys=%s", batch.id, sorted((microservice_response or {}).keys()))
    batch.metadata["collection_response"] = microservice_response
    batch.metadata["collection_status"] = "SUCCEEDED"
    batch.metadata["orchestration_stage"] = "WALLET_FUNDED_DISPATCHING_PAYOUTS"
    batch.metadata["instruction_dispatch_queued_at"] = timezone.now().isoformat()
    batch.save(update_fields=["metadata", "updated_at"])
    record_transaction_event(
        "payment_batch",
        batch.id,
        "payment_batch.wallet_funding_succeeded",
        actor=_batch_notification_user(batch),
        from_status=batch.status,
        to_status=batch.status,
        payload={"collection_response": microservice_response},
    )
    _ensure_batch_payout_transaction(batch)
    _queue_instruction_dispatches(batch)
    return batch


def finalize_batch_from_instructions(batch):
    summary = batch.instructions.aggregate(
        pending=Count("id", filter=Q(status=PaymentInstruction.Status.PENDING)),
        failed=Count("id", filter=Q(status=PaymentInstruction.Status.FAILED)),
        succeeded=Count("id", filter=Q(status=PaymentInstruction.Status.SUCCEEDED)),
    )
    logger.info(
        "payment.batch.finalize.evaluate batch_id=%s pending=%s succeeded=%s failed=%s",
        batch.id,
        summary["pending"],
        summary["succeeded"],
        summary["failed"],
    )
    if summary["pending"]:
        return batch.status
    from_status = batch.status
    if summary["failed"] and summary["succeeded"]:
        batch.status = PaymentBatch.Status.PARTIAL
    elif summary["failed"]:
        batch.status = PaymentBatch.Status.FAILED
    else:
        batch.status = PaymentBatch.Status.SUCCEEDED
    ledger_transaction_id = (batch.metadata or {}).get("ledger_transaction_id")
    if ledger_transaction_id:
        try:
            ledger_tx = LedgerTransactionRecord.objects.get(id=ledger_transaction_id)
            if batch.status == PaymentBatch.Status.SUCCEEDED:
                complete_payout(ledger_tx)
            elif batch.status in {PaymentBatch.Status.FAILED, PaymentBatch.Status.PARTIAL}:
                from ledger.services import fail_transaction

                fail_transaction(ledger_tx, reason=f"Batch ended as {batch.status}")
        except LedgerTransactionRecord.DoesNotExist:
            logger.warning("payment.batch.ledger_transaction_missing batch_id=%s transaction_id=%s", batch.id, ledger_transaction_id)
    batch.processed_at = timezone.now()
    batch.save(update_fields=["status", "processed_at", "updated_at"])
    logger.info(
        "payment.batch.finalize.complete batch_id=%s from_status=%s to_status=%s",
        batch.id,
        from_status,
        batch.status,
    )
    record_transaction_event(
        "payment_batch",
        batch.id,
        f"payment_batch.{batch.status.lower()}",
        actor=_batch_notification_user(batch),
        from_status=from_status,
        to_status=batch.status,
        payload=summary,
    )
    OutboxEvent.objects.create(
        topic=f"payment.batch.{batch.status.lower()}",
        aggregate_type="payment_batch",
        aggregate_id=batch.id,
        payload={"status": batch.status},
    )
    user = _batch_notification_user(batch)
    if not user:
        return batch.status
    if batch.status == PaymentBatch.Status.SUCCEEDED:
        queue_notifications_for_user(
            user,
            "PAYMENT_SUCCESS",
            _payment_success_notification_context(batch, user),
            scheduled_for=timezone.now(),
        )
    elif batch.status in {PaymentBatch.Status.FAILED, PaymentBatch.Status.PARTIAL}:
        queue_notifications_for_user(
            user,
            "PAYMENT_FAILURE",
            {"batch_id": str(batch.id), "status": batch.status},
            scheduled_for=timezone.now(),
        )
    return batch.status


def _instruction_is_kplc(instruction):
    payee = instruction.payee
    return bool(payee and str(payee.paybill_number or "").strip() == "888880")


def _queue_kplc_payout_notification(instruction):
    if not _instruction_is_kplc(instruction):
        return None
    meter_number = str(instruction.payee.account_number or "").strip()
    if not meter_number:
        logger.warning("kplc.payout_notification.skipped_missing_meter instruction_id=%s", instruction.id)
        return None
    existing = OutboxEvent.objects.filter(
        topic="payment.instruction.kplc_notification",
        aggregate_type="payment_instruction",
        aggregate_id=instruction.id,
    ).first()
    if existing:
        logger.info(
            "kplc.payout_notification.already_queued instruction_id=%s event_id=%s status=%s",
            instruction.id,
            existing.id,
            existing.status,
        )
        return existing
    event = OutboxEvent.objects.create(
        topic="payment.instruction.kplc_notification",
        aggregate_type="payment_instruction",
        aggregate_id=instruction.id,
        payload={
            "batch_id": str(instruction.batch_id),
            "meter_number": meter_number,
            "amount_minor": instruction.amount_minor,
            "fee_amount_minor": instruction.fee_amount_minor,
            "microservice_request_id": instruction.microservice_request_id,
        },
    )
    logger.info(
        "kplc.payout_notification.queued instruction_id=%s event_id=%s meter_number=%s amount_minor=%s fee_amount_minor=%s",
        instruction.id,
        event.id,
        meter_number,
        instruction.amount_minor,
        instruction.fee_amount_minor,
    )
    return event


def _notification_context_for_kplc(instruction, message):
    batch = instruction.batch
    user = _batch_notification_user(batch)
    meter_number = str(instruction.payee.account_number or "").strip() if instruction.payee_id else ""
    reference = instruction.microservice_request_id or instruction.external_reference or str(instruction.id)
    return user, {
        "title": "KPLC payment completed",
        "intro": "Your KPLC payment was completed. Your token or meter response is below.",
        "badge": "KPLC payment",
        "batch_id": str(batch.id),
        "instruction_id": str(instruction.id),
        "amount_minor": instruction.amount_minor,
        "fee_amount_minor": instruction.fee_amount_minor,
        "total_amount_minor": instruction.amount_minor + instruction.fee_amount_minor,
        "recipient_name": instruction.recipient_name,
        "recipient_type": instruction.recipient_type,
        "kplc_meter_number": meter_number,
        "kplc_message": message,
        "message": (
            "Payment completed.\n\n"
            f"Amount: KES {instruction.amount_minor:,.2f}\n"
            f"Fee: KES {instruction.fee_amount_minor:,.2f}\n"
            f"KPLC Meter: {meter_number}\n"
            f"Reference: {reference}\n\n"
            f"KPLC Response:\n{message}"
        ),
        "payment_reference": reference,
        "sender_name": user.full_name if user else "",
        "sender_phone_number": user.phone_number if user else "",
    }


def _queue_kplc_notification_event(user, channel, context):
    from notifications.models import NotificationEvent, NotificationTemplate

    if channel == "IN_APP":
        recipients = []
    elif channel == "SMS":
        recipients = [str(user.phone_number or "").strip()] if user and user.phone_number else []
    else:
        recipients = [str(user.email or "").strip()] if user and user.email else []
    recipients = [recipient for recipient in recipients if recipient]
    if channel != "IN_APP" and not recipients:
        return None
    template = NotificationTemplate.objects.filter(event_type="PAYMENT_SUCCESS", channel=channel, active=True).first()
    if not template and channel != "IN_APP":
        logger.warning("kplc.notification.template_missing channel=%s instruction_id=%s", channel, context.get("instruction_id"))
        return None
    unique_identifier = f"kplc-{context['instruction_id']}-{channel.lower()}"
    event = NotificationEvent.objects.filter(unique_identifier=unique_identifier).first()
    if event:
        logger.info(
            "kplc.notification.already_queued instruction_id=%s channel=%s event_id=%s status=%s",
            context.get("instruction_id"),
            channel,
            event.id,
            event.status,
        )
        return event
    event = NotificationEvent.objects.create(
        user=user,
        template=template,
        channel=channel,
        event_type="PAYMENT_SUCCESS",
        status=NotificationEvent.Status.SENT if channel == "IN_APP" else NotificationEvent.Status.PENDING,
        scheduled_for=timezone.now(),
        sent_at=timezone.now() if channel == "IN_APP" else None,
        unique_identifier=unique_identifier,
        recipients=recipients,
        context=context,
    )
    logger.info(
        "kplc.notification.queued instruction_id=%s channel=%s event_id=%s recipient_count=%s",
        context.get("instruction_id"),
        channel,
        event.id,
        len(recipients),
    )
    return event


def process_kplc_payout_notification(instruction_id):
    from base.providers.service_callbacks import KPLCInterface, kplc_sms_message

    instruction = PaymentInstruction.objects.select_related("batch", "batch__user", "batch__approved_by", "batch__submitted_by", "payee").get(id=instruction_id)
    if not _instruction_is_kplc(instruction):
        return {"status": "skipped", "reason": "not_kplc"}
    response = dict(instruction.microservice_response or {})
    current = response.get("kplc_notification") or {}
    if current.get("status") == "NOTIFICATION_QUEUED":
        logger.info("kplc.payout_notification.already_processed instruction_id=%s", instruction.id)
        return current
    meter_number = str(instruction.payee.account_number or "").strip()
    if not meter_number:
        raise ValidationError("KPLC meter number is required for post-payout processing.")
    try:
        logger.info("kplc.lookup.start instruction_id=%s meter_number=%s", instruction.id, meter_number)
        result = KPLCInterface().get_meter_data(meter_number)
        message = kplc_sms_message(result)
        logger.info("kplc.message.generated instruction_id=%s meter_number=%s", instruction.id, meter_number)
    except Exception as exc:
        response["kplc_notification"] = {
            "status": "FAILED",
            "error": str(exc)[:255],
            "meter_number": meter_number,
            "failed_at": timezone.now().isoformat(),
        }
        instruction.microservice_response = response
        instruction.save(update_fields=["microservice_response", "updated_at"])
        logger.exception("kplc.lookup.failed instruction_id=%s meter_number=%s", instruction.id, meter_number)
        raise
    user, context = _notification_context_for_kplc(instruction, message)
    notification_events = []
    for channel in ("SMS", "EMAIL", "IN_APP"):
        event = _queue_kplc_notification_event(user, channel, context)
        if event:
            notification_events.append(str(event.id))
    response["kplc_notification"] = {
        "status": "NOTIFICATION_QUEUED",
        "meter_number": meter_number,
        "message": message,
        "notification_event_ids": notification_events,
        "processed_at": timezone.now().isoformat(),
    }
    instruction.microservice_response = response
    instruction.save(update_fields=["microservice_response", "updated_at"])
    return response["kplc_notification"]


def record_instruction_success(instruction, microservice_response, microservice_request_id=""):
    from_status = instruction.status
    logger.info(
        "payment.instruction.success instruction_id=%s batch_id=%s from_status=%s microservice_request_id=%s",
        instruction.id,
        instruction.batch_id,
        from_status,
        microservice_request_id or instruction.microservice_request_id,
    )
    instruction.status = PaymentInstruction.Status.SUCCEEDED
    instruction.failure_reason = ""
    instruction.microservice_request_id = microservice_request_id or instruction.microservice_request_id
    instruction.microservice_response = microservice_response or {}
    instruction.save(
        update_fields=["status", "failure_reason", "microservice_request_id", "microservice_response", "updated_at"]
    )
    record_transaction_event(
        "payment_instruction",
        instruction.id,
        "payment_instruction.succeeded",
        from_status=from_status,
        to_status=instruction.status,
        microservice_request_id=instruction.microservice_request_id,
        payload={"microservice_response": microservice_response or {}},
    )
    finalize_batch_from_instructions(instruction.batch)
    if from_status != PaymentInstruction.Status.SUCCEEDED:
        _queue_kplc_payout_notification(instruction)
    return instruction


def record_instruction_failure(instruction, reason, microservice_response=None):
    from_status = instruction.status
    logger.warning(
        "payment.instruction.failure instruction_id=%s batch_id=%s from_status=%s reason=%s",
        instruction.id,
        instruction.batch_id,
        from_status,
        reason,
    )
    instruction.status = PaymentInstruction.Status.FAILED
    instruction.failure_reason = reason[:255]
    instruction.microservice_response = microservice_response or {}
    instruction.save(update_fields=["status", "failure_reason", "microservice_response", "updated_at"])
    record_transaction_event(
        "payment_instruction",
        instruction.id,
        "payment_instruction.failed",
        from_status=from_status,
        to_status=instruction.status,
        microservice_request_id=instruction.microservice_request_id,
        payload={"reason": reason, "microservice_response": microservice_response or {}},
    )
    finalize_batch_from_instructions(instruction.batch)
    return instruction


def get_batch_for_user(user, batch_id):
    batch = get_object_or_404(
        PaymentBatch.objects.select_related("organization", "user", "submitted_by", "approved_by"),
        id=batch_id,
    )
    if batch.organization_id:
        get_organization_for_user(
            user,
            batch.organization_id,
            allowed_roles=[
                OrganizationMembership.Role.ADMIN,
                OrganizationMembership.Role.MAKER,
                OrganizationMembership.Role.CHECKER,
            ],
        )
    elif batch.user_id != user.id and not can_manage_all_organizations(user):
        raise PermissionDeniedError("You do not have access to this batch.")
    return batch


def list_batches(user, organization_id=None, filters=None):
    filters = filters or {}
    queryset = PaymentBatch.objects.all().order_by("-created_at")
    if organization_id:
        organization = get_organization_for_user(user, organization_id)
        queryset = queryset.filter(organization=organization)
    elif can_manage_all_organizations(user):
        queryset = queryset
    else:
        # No organization_id means the personal workspace, for corporate users too.
        queryset = queryset.filter(user=user)

    if filters.get("status") in PaymentBatch.Status.values:
        queryset = queryset.filter(status=filters["status"])
    if filters.get("batch_kind") in PaymentBatch.BatchKind.values:
        queryset = queryset.filter(batch_kind=filters["batch_kind"])
    if filters.get("payment_mode") in PaymentBatch.PaymentMode.values:
        queryset = queryset.filter(payment_mode=filters["payment_mode"])
    return queryset


def _quick_pay_recipient_rows(payload):
    common_amount_minor = _money_amount(payload.get("amount_minor") if payload.get("amount_minor") is not None else payload.get("amount"))
    rows = []
    recipients = payload.get("recipients")

    if isinstance(recipients, list):
        if len(recipients) > 1 and any(
            not isinstance(recipient, dict)
            or (
                recipient.get("amount_minor") in (None, "")
                and recipient.get("amount") in (None, "")
            )
            for recipient in recipients
        ):
            raise ValidationError("Enter an amount for every selected bill.")

        for recipient in recipients:
            if not isinstance(recipient, dict):
                continue

            payee_id = recipient.get("payee_id") or recipient.get("id")
            raw_amount_minor = recipient.get("amount_minor")
            if raw_amount_minor in (None, ""):
                raw_amount_minor = recipient.get("amount")
            amount_minor = _money_amount(raw_amount_minor if raw_amount_minor not in (None, "") else common_amount_minor)
            external_reference = (recipient.get("external_reference") or "").strip()

            row = {
                "payee_id": payee_id,
                "amount_minor": amount_minor,
                "external_reference": external_reference,
            }

            rows.append(row)

    elif isinstance(payload.get("payee_ids"), list):
        payee_ids = payload["payee_ids"]

        if len(payee_ids) > 1:
            raise ValidationError(
                "Use recipients with amount_minor for multiple bill payments."
            )

        rows = [
            {
                "payee_id": payee_id,
                "amount_minor": common_amount_minor,
                "external_reference": "",
            }
            for payee_id in payee_ids
        ]

    elif payload.get("payee_id"):
        payee_id = payload.get("payee_id")
        external_reference = (payload.get("external_reference") or "").strip()

        rows = [
            {
                "payee_id": payee_id,
                "amount_minor": common_amount_minor,
                "external_reference": external_reference,
            }
        ]
    rows = [row for row in rows if row["payee_id"]]
    if not rows:
        raise ValidationError("At least one payee is required.")
    if any(row["amount_minor"] <= 0 for row in rows):
        raise ValidationError(
            "amount_minor must be greater than 0 for every recipient."
        )
    payee_ids = [str(row["payee_id"]) for row in rows]
    if len(payee_ids) != len(set(payee_ids)):
        raise ValidationError("Select each bill only once.")
    return rows


def _quick_pay_organization(user, payees, payload):
    if payload.get("organization_id"):
        organization = get_organization_for_user(
            user,
            payload["organization_id"],
            allowed_roles=[
                OrganizationMembership.Role.ADMIN,
                OrganizationMembership.Role.MAKER,
                OrganizationMembership.Role.CHECKER,
            ],
        )
        for payee in payees:
            if payee.organization_id and payee.organization_id != organization.id:
                raise ValidationError("Every payee must belong to the selected organization.")
            if payee.user_id:
                raise ValidationError("Organization quick pay requires organization payees.")
        return organization

    organization_payees = [payee for payee in payees if payee.organization_id]
    user_payees = [payee for payee in payees if payee.user_id]
    if organization_payees and user_payees:
        raise ValidationError("Select either organization payees or personal payees, not both.")
    if organization_payees:
        organization_ids = {payee.organization_id for payee in organization_payees}
        if len(organization_ids) != 1:
            raise ValidationError("Organization quick pay recipients must belong to the same organization.")
        organization = organization_payees[0].organization
        get_organization_for_user(
            user,
            organization.id,
            allowed_roles=[
                OrganizationMembership.Role.ADMIN,
                OrganizationMembership.Role.MAKER,
                OrganizationMembership.Role.CHECKER,
            ],
        )
        return organization

    for payee in user_payees:
        if payee.user_id != user.id and not can_manage_all_organizations(user):
            raise PermissionDeniedError("You do not own this payee.")
    return None


def quick_pay(user, payload):
    recipient_rows = _quick_pay_recipient_rows(payload)
    verify_payout_owner_approval(user, payload)

    payment_mode = payload.get("payment_mode", user.default_payment_mode)
    if payment_mode not in PaymentBatch.PaymentMode.values:
        raise ValidationError("Invalid payment_mode.")

    payees = {
        str(payee.id): payee
        for payee in Payee.objects.select_related("organization", "user").filter(id__in=[row["payee_id"] for row in recipient_rows])
    }
    missing_ids = [str(row["payee_id"]) for row in recipient_rows if str(row["payee_id"]) not in payees]
    if missing_ids:
        raise ValidationError(
            "We could not find the selected bill recipient. Refresh your bill list and select the bill again."
        )
    organization = _quick_pay_organization(user, list(payees.values()), payload)
    recipient_names = [payees[str(row["payee_id"])].label for row in recipient_rows]
    default_description = f"Quick pay to {recipient_names[0]}" if len(recipient_names) == 1 else f"Quick pay to {len(recipient_names)} recipients"

    batch = PaymentBatch.objects.create(
        batch_kind=PaymentBatch.BatchKind.CORPORATE_UPLOAD if organization else PaymentBatch.BatchKind.INDIVIDUAL_ADHOC,
        status=PaymentBatch.Status.DRAFT if organization else (
            PaymentBatch.Status.PENDING_APPROVAL if user.payouts_require_owner_approval else PaymentBatch.Status.PROCESSING
        ),
        payment_mode=payment_mode,
        user=None if organization else user,
        organization=organization,
        scheduled_for=_parse_date(payload.get("scheduled_for") or timezone.localdate()),
        description=(payload.get("description") or default_description).strip(),
        submitted_by=user if organization or user.payouts_require_owner_approval else None,
        submitted_at=timezone.now() if not organization and user.payouts_require_owner_approval else None,
        metadata={
            **({"requires_owner_approval": user.payouts_require_owner_approval} if not organization else {}),
            "recipient_count": len(recipient_rows),
        },
    )
    for row in recipient_rows:
        payee = payees[str(row["payee_id"])]
        PaymentInstruction.objects.create(
            batch=batch,
            payee=payee,
            recipient_name=payee.label,
            recipient_type=payee.payee_type,
            destination=_build_destination_from_payee(payee),
            amount_minor=row["amount_minor"],
            fee_amount_minor=_calculate_instruction_fee(row["amount_minor"]),
            category=payee.expense_category,
            external_reference=(row["external_reference"] or payload.get("external_reference") or payee.account_reference or "").strip(),
        )
    batch.recalculate_totals()
    _recalculate_batch_fee(batch)

    if organization:
        if payload.get("submit_for_approval", True):
            batch = submit_batch_for_approval(user, batch.id)
        return batch

    if user.payouts_require_owner_approval:
        AuditLog.objects.create(
            actor=user,
            action="quick_pay.pending_owner_approval",
            target_type="batch",
            target_id=batch.id,
            metadata={
                "batch_description": batch.description,
                "payee_labels": recipient_names,
                "instruction_count": batch.instructions.count(),
                "amount_minor": batch.total_amount_minor,
                "fee_amount_minor": batch.fee_amount_minor,
            },
        )
        return batch

    try:
        ensure_wallet_covers_batch(batch)
    except ValidationError:
        batch.delete()  # quick_pay isn't atomic: don't leave an orphan batch behind a refused payment
        raise
    settle_batch(batch, actor=user, simulate_collection=should_simulate_payment_collection(payment_mode, payload))
    return batch


def list_approval_batches(user, organization_id=None):
    return (
        list_batches(
            user,
            organization_id,
            {"status": PaymentBatch.Status.PENDING_APPROVAL},
        )
        .select_related("submitted_by", "organization")
        .prefetch_related("instructions")
    )


def build_approval_queue(user, organization_id=None):
    queue = []
    for batch in list_approval_batches(user, organization_id)[:50]:
        sample_instructions = list(batch.instructions.all()[:5])
        queue.append(
            {
                "batch_id": str(batch.id),
                "name": batch.description or batch.source_file_name or "Approval item",
                "organization_id": str(batch.organization_id) if batch.organization_id else None,
                "organization_name": batch.organization.name if batch.organization_id else None,
                "submitted_by": batch.submitted_by.full_name if batch.submitted_by_id else "",
                "scheduled_for": batch.scheduled_for.isoformat(),
                "base_amount_minor": _minor_amount(batch.total_amount_minor),
                "fee_amount_minor": _minor_amount(batch.fee_amount_minor),
                "gross_amount_minor": _minor_amount(batch.total_amount_minor + batch.fee_amount_minor),
                "instruction_count": batch.instructions.count(),
                "status": batch.status,
                "sample_instructions": [
                    {
                        "recipient_name": instruction.recipient_name,
                        "recipient_type": instruction.recipient_type,
                        "amount_minor": _minor_amount(instruction.amount_minor),
                    }
                    for instruction in sample_instructions
                ],
            }
        )
    return queue


TRANSACTION_STATUS_ALIASES = {
    "PENDING": {
        "instructions": [PaymentInstruction.Status.PENDING],
        "ledger": [],
    },
    "PROCESSING": {
        "instructions": [],
        "ledger": [LedgerTransactionRecord.Status.PROCESSING],
    },
    "SUCCEEDED": {
        "instructions": [PaymentInstruction.Status.SUCCEEDED],
        "ledger": [LedgerTransactionRecord.Status.COMPLETED],
    },
    "FAILED": {
        "instructions": [PaymentInstruction.Status.FAILED],
        "ledger": [LedgerTransactionRecord.Status.FAILED],
    },
}


def _normalized_transaction_status(value):
    status = str(value or "").strip().upper()
    if status in {"SUCCESS", "SUCCESSFUL", "COMPLETED"}:
        return "SUCCEEDED"
    return status


def _apply_instruction_status_filter(queryset, status):
    normalized = _normalized_transaction_status(status)
    if normalized == "PROCESSING":
        return queryset.filter(status=PaymentInstruction.Status.PENDING, batch__status=PaymentBatch.Status.PROCESSING)
    if normalized == "PENDING":
        return queryset.filter(status=PaymentInstruction.Status.PENDING).exclude(batch__status=PaymentBatch.Status.PROCESSING)
    statuses = TRANSACTION_STATUS_ALIASES.get(normalized, {}).get("instructions")
    if statuses is None:
        return queryset
    if not statuses:
        return queryset.none()
    return queryset.filter(status__in=statuses)


def _apply_ledger_status_filter(queryset, status):
    normalized = _normalized_transaction_status(status)
    statuses = TRANSACTION_STATUS_ALIASES.get(normalized, {}).get("ledger")
    if statuses is None:
        return queryset
    if not statuses:
        return queryset.none()
    return queryset.filter(status__in=statuses)


def _serialize_wallet_activity(entry, transaction_kind):
    metadata = entry.metadata or {}
    fee_amount_minor = _money_amount(metadata.get("fee_amount_minor"))
    base_amount_minor = _money_amount(metadata.get("base_amount_minor") or entry.amount_minor - fee_amount_minor)
    signed_amount_minor = -entry.amount_minor if entry.direction == LedgerTransactionRecord.Direction.PAY_OUT else entry.amount_minor
    return {
        "id": str(entry.id),
        "transaction_kind": transaction_kind,
        "wallet_id": str(entry.account_id),
        "wallet_type": entry.account.wallet_type,
        "entry_type": metadata.get("entry_type") or entry.transaction_type.name,
        "amount_minor": signed_amount_minor,
        "base_amount_minor": base_amount_minor,
        "fee_amount_minor": fee_amount_minor,
        "gross_amount_minor": entry.amount_minor,
        "status": "SUCCEEDED" if entry.status == LedgerTransactionRecord.Status.COMPLETED else entry.status,
        "reference": entry.internal_reference,
        "description": entry.description or ledger_description(entry.transaction_type.name, metadata),
        "recipient_name": metadata.get("recipient_name") or entry.description or entry.transaction_type.simple_name,
        "recipient_type": metadata.get("recipient_type") or (entry.payment_method.name if entry.payment_method_id else ""),
        "category": metadata.get("category") or metadata.get("entry_type") or "Wallet",
        "created_at": entry.created_at.isoformat(),
        "metadata": metadata,
    }


def build_transaction_summary(user, organization_id=None, filters=None):
    filters = filters or {}
    transaction_kind = str(filters.get("transaction_kind") or filters.get("kind") or "pay_out").lower()
    instruction_queryset = _instruction_queryset_for_user(user, organization_id)
    if filters.get("status"):
        instruction_queryset = _apply_instruction_status_filter(instruction_queryset, filters["status"])
    if filters.get("category"):
        instruction_queryset = instruction_queryset.filter(category=filters["category"].strip())
    if filters.get("recipient_type") in Payee.PayeeType.values:
        instruction_queryset = instruction_queryset.filter(recipient_type=filters["recipient_type"])
    if filters.get("q"):
        term = filters["q"].strip()
        instruction_queryset = instruction_queryset.filter(
            Q(recipient_name__icontains=term)
            | Q(external_reference__icontains=term)
            | Q(microservice_request_id__icontains=term)
        )

    date_from = _parse_date(filters["date_from"]) if filters.get("date_from") else timezone.localdate() - timedelta(days=30)
    date_to = _parse_date(filters["date_to"]) if filters.get("date_to") else timezone.localdate()
    instruction_queryset = instruction_queryset.filter(created_at__date__gte=date_from, created_at__date__lte=date_to)

    if organization_id:
        wallet_queryset = LedgerTransactionRecord.objects.select_related("account", "transaction_type", "payment_method").filter(account__organization_id=organization_id)
    else:
        wallet_queryset = LedgerTransactionRecord.objects.select_related("account", "transaction_type", "payment_method").filter(account__user=user)
    wallet_queryset = wallet_queryset.filter(created_at__date__gte=date_from, created_at__date__lte=date_to).order_by("created_at")
    if filters.get("status"):
        wallet_queryset = _apply_ledger_status_filter(wallet_queryset, filters["status"])

    summary = instruction_queryset.aggregate(
        total_base=Sum("amount_minor"),
        total_fees=Sum("fee_amount_minor"),
    )
    total_base = summary["total_base"] or 0
    total_fees = summary["total_fees"] or 0
    total_debits = total_base + total_fees
    total_credits = sum(entry.amount_minor for entry in wallet_queryset if entry.transaction_type.name == "WalletTopup")
    opening_balance = 0
    first_entry = wallet_queryset.first()
    if first_entry:
        opening_balance = first_entry.balance_after_minor

    if transaction_kind in {"pay_in", "pay-ins", "payins"}:
        visible_wallet_queryset = wallet_queryset.filter(direction=LedgerTransactionRecord.Direction.PAY_IN).order_by("-created_at")
        transactions = [_serialize_wallet_activity(entry, "PAY_IN") for entry in visible_wallet_queryset[:200]]
    elif transaction_kind == "statement":
        visible_wallet_queryset = wallet_queryset.filter(status=LedgerTransactionRecord.Status.COMPLETED).order_by("-created_at")
        transactions = [_serialize_wallet_activity(entry, "STATEMENT") for entry in visible_wallet_queryset[:200]]
    else:
        transactions = [
            {**_serialize_activity_instruction(instruction), "transaction_kind": "PAY_OUT"}
            for instruction in instruction_queryset[:200]
        ]
    return {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "opening_balance_minor": _minor_amount(opening_balance),
        "total_debits_minor": _minor_amount(total_debits),
        "total_credits_minor": _minor_amount(total_credits),
        "total_fees_minor": _minor_amount(total_fees),
        "transaction_count": len(transactions),
        "transactions": transactions,
    }


def build_dashboard(user, organization_id=None):
    dashboard = {"account_type": user.account_type}
    if can_access_individual_features(user):
        primary_wallet, vault_wallet = ensure_user_wallets(user)
        active_schedules = PaymentSchedule.objects.filter(payee__user=user, active=True, payee__active=True).select_related("payee")
        monthly_commitments = active_schedules.aggregate(total=Sum("amount_minor"))["total"] or 0
        month_start = _start_of_month(timezone.localdate())
        month_end = _end_of_month(timezone.localdate())
        due_this_month = active_schedules.filter(next_due_date__gte=month_start, next_due_date__lte=month_end).order_by("next_due_date", "payee__label")
        personal_instruction_queryset = PaymentInstruction.objects.select_related("batch", "payee").filter(batch__user=user).order_by("-created_at")
        recent_transactions = [_serialize_activity_instruction(item) for item in personal_instruction_queryset[:5]]
        category_source = personal_instruction_queryset.filter(created_at__date__gte=timezone.localdate() - timedelta(days=30))
        category_totals = {}
        for instruction in category_source:
            category_totals.setdefault(instruction.category, 0)
            category_totals[instruction.category] += instruction.amount_minor + instruction.fee_amount_minor

        # Six-month trend in two queries (was two per month), bucketed by local month like created_at__year/__month.
        trend_months = [_start_of_month(_add_months(timezone.localdate(), -offset, 1)) for offset in range(5, -1, -1)]
        trend_window = {"created_at__date__gte": trend_months[0], "created_at__date__lte": _end_of_month(trend_months[-1])}
        income_by_month, spend_by_month = {}, {}
        for created_at, amount in LedgerTransactionRecord.objects.filter(
            account__user=user, transaction_type__name="WalletTopup", **trend_window
        ).values_list("created_at", "amount_minor"):
            local = timezone.localtime(created_at)
            income_by_month[(local.year, local.month)] = income_by_month.get((local.year, local.month), 0) + amount
        for created_at, amount, fee in PaymentInstruction.objects.filter(batch__user=user, **trend_window).values_list(
            "created_at", "amount_minor", "fee_amount_minor"
        ):
            local = timezone.localtime(created_at)
            spend_by_month[(local.year, local.month)] = spend_by_month.get((local.year, local.month), 0) + amount + fee

        monthly_trend = []
        for month_anchor in trend_months:
            month_key = (month_anchor.year, month_anchor.month)
            month_income = income_by_month.get(month_key, 0)
            month_spend = spend_by_month.get(month_key, 0)
            monthly_trend.append(
                {
                    "label": month_anchor.strftime("%b"),
                    "income_minor": month_income,
                    "spend_minor": month_spend,
                }
            )

        individual_dashboard = {
            "wallet_balance_minor": primary_wallet.available_balance_minor,
            "vault_balance_minor": vault_wallet.available_balance_minor if vault_wallet else 0,
            "monthly_commitments_minor": monthly_commitments,
            "missing_capital_minor": max(monthly_commitments - primary_wallet.available_balance_minor, 0),
            "upcoming_schedules": [
                {
                    "schedule_id": str(schedule.id),
                    "payee_label": schedule.payee.label,
                    "amount_minor": schedule.amount_minor,
                    "fee_amount_minor": _calculate_instruction_fee(schedule.amount_minor),
                    "gross_amount_minor": schedule.amount_minor + _calculate_instruction_fee(schedule.amount_minor),
                    "next_due_date": schedule.next_due_date.isoformat(),
                    "interval_months": schedule.interval_months,
                    "cadence_label": _format_schedule_cadence(schedule.interval_months),
                    "category": schedule.payee.expense_category,
                }
                for schedule in active_schedules.order_by("next_due_date", "payee__label")[:10]
            ],
            "due_this_month": [
                {
                    "schedule_id": str(schedule.id),
                    "payee_label": schedule.payee.label,
                    "category": schedule.payee.expense_category,
                    "next_due_date": schedule.next_due_date.isoformat(),
                    "interval_months": schedule.interval_months,
                    "cadence_label": _format_schedule_cadence(schedule.interval_months),
                    "base_amount_minor": schedule.amount_minor,
                    "fee_amount_minor": _calculate_instruction_fee(schedule.amount_minor),
                    "gross_amount_minor": schedule.amount_minor + _calculate_instruction_fee(schedule.amount_minor),
                }
                for schedule in due_this_month
            ],
            "due_this_month_total_minor": sum(
                schedule.amount_minor + _calculate_instruction_fee(schedule.amount_minor) for schedule in due_this_month
            ),
            "recent_transactions": recent_transactions,
            "spending_by_category": [
                {"category": category, "amount_minor": amount}
                for category, amount in sorted(category_totals.items(), key=lambda item: item[1], reverse=True)
            ],
            "monthly_trend": monthly_trend,
        }
        if user.account_type == User.AccountType.INDIVIDUAL:
            return {**dashboard, **individual_dashboard}
        dashboard["individual"] = individual_dashboard

    organizations = []
    selected_organization = None
    if can_access_corporate_features(user):
        membership_map = {}
        if can_manage_all_organizations(user):
            organizations_qs = list(Organization.objects.all().order_by("name"))
        else:
            memberships = OrganizationMembership.objects.filter(user=user, is_active=True).select_related("organization")
            membership_map = {membership.organization_id: membership.role for membership in memberships}
            organizations_qs = [membership.organization for membership in memberships]
        if organization_id:
            selected_organization = get_organization_for_user(user, organization_id)
        elif organizations_qs:
            selected_organization = organizations_qs[0]
        # One grouped count for every organisation instead of one COUNT per organisation.
        pending_by_org = dict(
            PaymentBatch.objects.filter(
                organization__in=organizations_qs, status=PaymentBatch.Status.PENDING_APPROVAL
            ).values_list("organization").annotate(total=Count("id")).values_list("organization", "total")
        ) if organizations_qs else {}
        for organization in organizations_qs:
            wallet = ensure_organization_wallet(organization)
            pending_approvals = pending_by_org.get(organization.id, 0)
            organizations.append(
                {
                    "organization_id": str(organization.id),
                    "name": organization.name,
                    "role": membership_map.get(
                        organization.id,
                        "SERVICE_PROVIDER" if user.account_type == User.AccountType.SERVICE_PROVIDER else "SUPERADMIN",
                    ),
                    "kyc_status": organization.kyc_status,
                    "wallet_balance_minor": wallet.available_balance_minor,
                    "pending_approvals": pending_approvals,
                }
            )

    if selected_organization:
        org_wallet = ensure_organization_wallet(selected_organization)
        recent_org_transactions = [_serialize_activity_instruction(item) for item in _instruction_queryset_for_user(user, str(selected_organization.id))[:5]]
        roles = OrganizationMembership.Role
        member_counts = OrganizationMembership.objects.filter(organization=selected_organization, is_active=True).aggregate(
            total=Count("id"),
            admins=Count("id", filter=Q(role=roles.ADMIN)),
            makers=Count("id", filter=Q(role=roles.MAKER)),
            checkers=Count("id", filter=Q(role=roles.CHECKER)),
            viewers=Count("id", filter=Q(role=roles.VIEWER)),
        )
        dashboard["selected_organization"] = {
            "organization_id": str(selected_organization.id),
            "name": selected_organization.name,
            "registration_number": selected_organization.registration_number,
            "kyc_status": selected_organization.kyc_status,
            "wallet_balance_minor": org_wallet.available_balance_minor,
            "pending_approvals": PaymentBatch.objects.filter(
                organization=selected_organization,
                status=PaymentBatch.Status.PENDING_APPROVAL,
            ).count(),
            "recent_batches": [
                {
                    "batch_id": str(batch.id),
                    "description": batch.description,
                    "status": batch.status,
                    "scheduled_for": batch.scheduled_for.isoformat(),
                    "instruction_count": batch.instruction_total,
                    "gross_amount_minor": batch.total_amount_minor + batch.fee_amount_minor,
                }
                for batch in list_batches(user, str(selected_organization.id)).annotate(instruction_total=Count("instructions"))[:5]
            ],
            "recent_transactions": recent_org_transactions,
            "member_counts": member_counts,
        }

    if organizations:
        dashboard["organizations"] = organizations
    return dashboard


def create_due_notifications(run_date=None):
    run_date = run_date or timezone.localdate()
    reminder_day = max(run_date.day + 3, 1)
    schedules = PaymentSchedule.objects.filter(day_of_month=reminder_day, active=True, payee__active=True).select_related("payee__user")
    created = 0
    user_rollups = {}
    for schedule in schedules:
        user = schedule.payee.user
        if not user:
            continue
        if user.id not in user_rollups:
            user_rollups[user.id] = {
                "user": user,
                "total_amount_minor": 0,
                "schedule_count": 0,
            }
        user_rollups[user.id]["total_amount_minor"] += schedule.amount_minor
        user_rollups[user.id]["schedule_count"] += 1

    for rollup in user_rollups.values():
        events = queue_notifications_for_user(
            rollup["user"],
            "T_MINUS_3",
            {
                "total_amount_minor": rollup["total_amount_minor"],
                "schedule_count": rollup["schedule_count"],
                "due_in_days": 3,
                "due_day": reminder_day,
            },
            scheduled_for=timezone.now(),
        )
        created += len(events)
    return created


def export_transactions_csv_rows(user, organization_id=None):
    queryset = PaymentInstruction.objects.select_related("batch").order_by("-created_at")
    if organization_id:
        organization = get_organization_for_user(user, organization_id)
        queryset = queryset.filter(batch__organization=organization)
    elif can_manage_all_organizations(user):
        queryset = queryset
    else:
        queryset = queryset.filter(batch__user=user)
    for instruction in queryset:
        yield {
            "instruction_id": str(instruction.id),
            "batch_id": str(instruction.batch_id),
            "recipient_name": instruction.recipient_name,
            "recipient_type": instruction.recipient_type,
            "amount_minor": instruction.amount_minor,
            "fee_amount_minor": instruction.fee_amount_minor,
            "gross_amount_minor": instruction.amount_minor + instruction.fee_amount_minor,
            "status": instruction.status,
            "category": instruction.category,
            "scheduled_for": instruction.batch.scheduled_for.isoformat(),
            "created_at": instruction.created_at.isoformat(),
        }
