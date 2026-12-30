"""QuickBills wallet statement: figures, file name, verification token and PDF.

Balance rules (M-PESA style):
  * One statement covers exactly one wallet (the user's primary wallet, or the organisation's wallet).
  * A transaction belongs to the period by its completion time (processed_at, else created_at), in
    Africa/Nairobi local dates, inclusive of both ends.
  * Only COMPLETED ledger transactions move the balance: pay-ins add, pay-outs subtract.
    PROCESSING (shown as "Pending"), FAILED and CANCELLED transactions are listed for reference with no
    amount in Paid In / Withdrawn and no effect on the running balance.
  * Opening balance = sum of every completed movement on the wallet before the period start.
    Closing balance = opening + paid in - withdrawn, and equals the running balance on the last row.
  * A pay-out whose metadata carries a fee is split into the payment row and a "Transaction fee" row.
"""
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.db.models.functions import Coalesce
from django.utils import timezone

from base.services import ValidationError, _parse_date, ensure_organization_wallet, ensure_user_wallets, ledger_description
from ledger.models import Transaction as LedgerTransaction

from .statement_pdf import ASSETS, Brand, Column, StatementDocument, render_statement

ZERO = Decimal("0")
HUNDRED = Decimal("100")
VERIFY_SALT = "quickbills.statement.verify.v1"
PRODUCT = "QuickBills"
QUICKBILLS_BRAND = Brand(navy="#011a67", blue="#116cf4", accent="#fb7601", sky="#f3f7fe", sky_line="#dbe7fd")
LOGO_PATH = ASSETS / "brand" / "quickbills-logo.png"

STATUS_LABELS = {
    LedgerTransaction.Status.COMPLETED: "Completed",
    LedgerTransaction.Status.PROCESSING: "Pending",
    LedgerTransaction.Status.FAILED: "Failed",
    LedgerTransaction.Status.CANCELLED: "Cancelled",
}
CATEGORY_ORDER = [
    "M-PESA top-ups",
    "M-PESA collections",
    "Bank deposits",
    "Refunds & reversals",
    "Transfers from vault",
    "Bill payments",
    "Withdrawals to M-PESA",
    "Transfers to vault",
    "Transaction fees",
    "Other",
]


# ---------------------------------------------------------------------------- naming


def safe_slug(value, fallback="Customer", max_length=48):
    """ASCII, hyphen-separated, filename-safe: "Wanjiru Kamau-Njoroge & Co." -> "Wanjiru-Kamau-Njoroge-Co"."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")
    text = text[:max_length].rstrip("-")
    return text or fallback


def statement_period_slug(date_from, date_to):
    return f"{date_from:%d%b%Y}-{date_to:%d%b%Y}"


def statement_file_name(customer_name, date_from, date_to):
    """QuickBills_Statement_<Customer>_<01Dec2026>-<29Dec2026>.pdf"""
    return f"QuickBills_Statement_{safe_slug(customer_name)}_{statement_period_slug(date_from, date_to)}.pdf"


def new_statement_reference(now=None):
    now = now or timezone.localtime()
    return f"QBS-{now:%y%m%d}-{secrets.token_hex(3).upper()}"


def kes(minor):
    """Ledger minor units (cents) -> plain KES figure as M-PESA prints it: 12,000.00 / -1,250.50."""
    value = (Decimal(minor or 0) / HUNDRED).quantize(Decimal("0.01"))
    return f"{value:,.2f}"


def mask_account(number):
    number = str(number or "")
    return f"•••• {number[-4:]}" if len(number) > 4 else number


# ---------------------------------------------------------------------------- figures


@dataclass
class StatementRow:
    receipt: str
    completed_at: datetime
    details: str
    status: str
    paid_in: Decimal = ZERO
    withdrawn: Decimal = ZERO
    balance: Decimal = ZERO
    applied: bool = True
    category: str = ""


@dataclass
class WalletStatement:
    account: object
    customer_name: str
    date_from: object
    date_to: object
    opening_minor: Decimal = ZERO
    paid_in_minor: Decimal = ZERO
    withdrawn_minor: Decimal = ZERO
    rows: list = field(default_factory=list)
    categories: dict = field(default_factory=dict)  # label -> [paid_in, paid_out]

    @property
    def closing_minor(self):
        return self.opening_minor + self.paid_in_minor - self.withdrawn_minor


def _signed(direction, amount):
    if direction == LedgerTransaction.Direction.PAY_IN:
        return amount
    if direction == LedgerTransaction.Direction.PAY_OUT:
        return -amount
    return ZERO


def _category(tx):
    metadata = tx.metadata or {}
    if metadata.get("transfer_side"):
        return "Transfers from vault" if tx.direction == LedgerTransaction.Direction.PAY_IN else "Transfers to vault"
    names = f"{tx.payment_method.name if tx.payment_method_id else ''} {tx.transaction_type.name}".lower()
    if tx.direction == LedgerTransaction.Direction.PAY_IN:
        if "refund" in names or "revers" in names:
            return "Refunds & reversals"
        if metadata.get("purpose") == "batch_collection":
            return "M-PESA collections"
        if "bank" in names:
            return "Bank deposits"
        return "M-PESA top-ups"
    if tx.direction == LedgerTransaction.Direction.PAY_OUT:
        if metadata.get("destination_type") == "MPESA" or (metadata.get("entry_type") in {"WITHDRAWAL", "DISBURSEMENT"} and not metadata.get("batch_id")):
            return "Withdrawals to M-PESA"
        return "Bill payments"
    return "Other"


def _fee_minor(tx):
    if tx.direction != LedgerTransaction.Direction.PAY_OUT:
        return ZERO
    try:
        fee = Decimal(str((tx.metadata or {}).get("fee_amount_minor") or 0))
    except Exception:  # noqa: BLE001 - malformed metadata means no fee split
        return ZERO
    return fee if ZERO < fee < tx.amount_minor else ZERO


def resolve_period(filters):
    filters = filters or {}
    today = timezone.localdate()
    date_to = _parse_date(filters["date_to"]) if filters.get("date_to") else today
    date_from = _parse_date(filters["date_from"]) if filters.get("date_from") else date_to - timedelta(days=30)
    if date_from > date_to:
        raise ValidationError("The statement start date must be on or before the end date.")
    return date_from, date_to


def statement_account(user, organization=None):
    if organization is not None:
        return ensure_organization_wallet(organization)
    primary, _vault = ensure_user_wallets(user)
    return primary


def build_wallet_statement(account, customer_name, date_from, date_to):
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(date_from, time.min), tz)
    end = timezone.make_aware(datetime.combine(date_to + timedelta(days=1), time.min), tz)
    base = (
        LedgerTransaction.objects.filter(account=account)
        .select_related("transaction_type", "payment_method")
        .annotate(completed_on=Coalesce("processed_at", "created_at"))
    )
    statement = WalletStatement(account=account, customer_name=customer_name, date_from=date_from, date_to=date_to)
    for direction, amount in base.filter(completed_on__lt=start, status=LedgerTransaction.Status.COMPLETED).values_list("direction", "amount_minor"):
        statement.opening_minor += _signed(direction, amount)

    balance = statement.opening_minor
    for tx in base.filter(completed_on__gte=start, completed_on__lt=end).order_by("completed_on", "created_at", "id"):
        applied = tx.status == LedgerTransaction.Status.COMPLETED
        status = STATUS_LABELS.get(tx.status, str(tx.status).title())
        receipt = tx.transaction_receipt or tx.internal_reference
        details = tx.description or ledger_description((tx.metadata or {}).get("entry_type"), tx.metadata)
        category = _category(tx)
        when = timezone.localtime(tx.completed_on)
        if not applied:
            statement.rows.append(StatementRow(receipt, when, f"{details} (not applied: KES {kes(tx.amount_minor)})", status,
                                               balance=balance, applied=False, category=category))
            continue
        fee = _fee_minor(tx)
        principal = tx.amount_minor - fee
        if tx.direction == LedgerTransaction.Direction.PAY_IN:
            balance += principal
            statement.paid_in_minor += principal
            statement.categories.setdefault(category, [ZERO, ZERO])[0] += principal
            statement.rows.append(StatementRow(receipt, when, details, status, paid_in=principal, balance=balance, category=category))
        elif tx.direction == LedgerTransaction.Direction.PAY_OUT:
            balance -= principal
            statement.withdrawn_minor += principal
            statement.categories.setdefault(category, [ZERO, ZERO])[1] += principal
            statement.rows.append(StatementRow(receipt, when, details, status, withdrawn=principal, balance=balance, category=category))
            if fee:
                balance -= fee
                statement.withdrawn_minor += fee
                statement.categories.setdefault("Transaction fees", [ZERO, ZERO])[1] += fee
                statement.rows.append(StatementRow(receipt, when, f"Transaction fee: {details}", status, withdrawn=fee,
                                                   balance=balance, category="Transaction fees"))
        else:
            statement.rows.append(StatementRow(receipt, when, details, status, balance=balance, applied=False, category=category))
    return statement


# ---------------------------------------------------------------------------- verification


def verification_token(statement, reference, generated_at):
    return signing.dumps(
        {
            "r": reference,
            "n": statement.customer_name,
            "w": mask_account(statement.account.account_number),
            "f": statement.date_from.isoformat(),
            "t": statement.date_to.isoformat(),
            "o": kes(statement.opening_minor),
            "i": kes(statement.paid_in_minor),
            "d": kes(statement.withdrawn_minor),
            "c": kes(statement.closing_minor),
            "k": len(statement.rows),
            "g": generated_at.strftime("%Y-%m-%dT%H:%M"),
        },
        salt=VERIFY_SALT,
        compress=True,
    )


def read_verification_token(token):
    """The signed statement facts, or None when the token is missing, altered or not ours."""
    try:
        return signing.loads(token or "", salt=VERIFY_SALT)
    except signing.BadSignature:
        return None


def verification_url(token):
    base = str(getattr(settings, "QUICKBILLS_API_URL", "") or "").rstrip("/")
    return f"{base}/statements/verify/?t={token}"


# ---------------------------------------------------------------------------- PDF


def _date(value):
    return f"{value:%d %b %Y}"


def statement_document(statement, *, user, organization, reference, generated_at, verify_url):
    customer_name = statement.customer_name
    period = f"{_date(statement.date_from)} – {_date(statement.date_to)}"
    account = statement.account
    wallet_label = f"{organization.name} wallet" if organization is not None else f"{account.account_kind.title()} wallet"
    customer = [
        ("Customer name", customer_name),
        ("Mobile number", getattr(user, "phone_number", "") or "-"),
        ("Email address", getattr(user, "email", "") or "-"),
        ("Wallet number", account.account_number),
        ("Wallet", wallet_label),
        ("Statement period", period),
        ("Request date", f"{generated_at:%d %b %Y, %H:%M}"),
        ("Statement ref", reference),
    ]
    figures = [
        ("Opening balance (KES)", kes(statement.opening_minor), False),
        ("Total paid in (KES)", kes(statement.paid_in_minor), False),
        ("Total withdrawn (KES)", kes(statement.withdrawn_minor), False),
        ("Closing balance (KES)", kes(statement.closing_minor), True),
    ]
    summary_rows = [
        (label, kes(statement.categories[label][0]), kes(statement.categories[label][1]))
        for label in CATEGORY_ORDER
        if label in statement.categories
    ]
    rows, muted = [], set()
    for index, row in enumerate(statement.rows):
        rows.append([
            row.receipt,
            f"{row.completed_at:%d-%m-%Y %H:%M:%S}",
            row.details,
            row.status,
            kes(row.paid_in) if row.paid_in else "",
            kes(row.withdrawn) if row.withdrawn else "",
            kes(row.balance),
        ])
        if not row.applied:
            muted.add(index)
    host = str(getattr(settings, "QUICKBILLS_URL", "") or "").split("://")[-1].rstrip("/")
    support_email = getattr(settings, "STATEMENT_SUPPORT_EMAIL", "hello@tanzira.co.ke")
    support_phone = getattr(settings, "STATEMENT_SUPPORT_PHONE", "+254 710 956 633")
    verify_text = ""
    if verify_url:
        verify_text = (
            "<b>Verify this statement.</b> Scan the code, or open the link, to confirm QuickBills issued it. "
            "The check shows the customer, masked wallet number, period and totals signed at issue; it never shows transactions. "
            f"Reference <b>{reference}</b> · <a href=\"{verify_url}\" color=\"#116cf4\">open verification page</a>"
        )
    return StatementDocument(
        title="QuickBills Wallet Statement",
        product=PRODUCT,
        brand=QUICKBILLS_BRAND,
        logo_path=LOGO_PATH,
        customer=customer,
        figures=figures,
        summary_rows=summary_rows,
        summary_total=("Total", kes(statement.paid_in_minor), kes(statement.withdrawn_minor)),
        columns=[
            Column("Receipt No.", 13),
            Column("Completion Time", 16.5),
            Column("Details", 26.5),
            Column("Transaction Status", 10),
            Column("Paid In (KES)", 11, "RIGHT"),
            Column("Withdrawn (KES)", 11, "RIGHT"),
            Column("Balance (KES)", 12, "RIGHT"),
        ],
        rows=rows,
        muted_rows=muted,
        notes=[
            "Amounts are in Kenya shillings (KES). Only completed transactions change the balance; pending, failed and "
            "cancelled transactions are listed for reference and are not included in Paid In, Withdrawn or the totals.",
        ],
        reference=reference,
        period_label=period,
        disclaimer="Generated from the QuickBills ledger. Report any transaction you do not recognise within 14 days.",
        support_line=f"Support: {support_email} · {support_phone}" + (f" · {host}" if host else ""),
        verify_url=verify_url,
        verify_text=verify_text,
        author=PRODUCT,
        subject=f"QuickBills wallet statement for {customer_name}, {period}",
        keywords=f"QuickBills, statement, {reference}",
    )


def generate_wallet_statement(user, organization=None, filters=None, now=None):
    """Returns (pdf_bytes, file_name, statement, reference)."""
    date_from, date_to = resolve_period(filters)
    customer_name = organization.name if organization is not None else (user.full_name or user.phone_number)
    account = statement_account(user, organization)
    statement = build_wallet_statement(account, customer_name, date_from, date_to)
    generated_at = timezone.localtime(now) if now else timezone.localtime()
    reference = new_statement_reference(generated_at)
    verify_url = verification_url(verification_token(statement, reference, generated_at))
    document = statement_document(statement, user=user, organization=organization, reference=reference,
                                  generated_at=generated_at, verify_url=verify_url)
    return render_statement(document), statement_file_name(customer_name, date_from, date_to), statement, reference
