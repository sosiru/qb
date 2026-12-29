"""Chart aggregates for the Wallets screen (/wallets/insights/) and Transactions screen
(/reports/transactions/insights/)."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone

from base.models import PaymentInstruction, Payee
from base.services import (
    _apply_instruction_status_filter,
    _apply_ledger_status_filter,
    _instruction_queryset_for_user,
    ensure_user_wallets,
    get_organization_for_user,
)
from ledger.models import Account, Transaction as LedgerTransaction

from .services import ValidationError, add_months, category_label, minor, month_start, parse_date

ZERO = Decimal("0")
PAY_IN = LedgerTransaction.Direction.PAY_IN
PAY_OUT = LedgerTransaction.Direction.PAY_OUT
COMPLETED = LedgerTransaction.Status.COMPLETED

RAIL_LABELS = {"MOBILE": "M-PESA", "PAYBILL": "Paybill", "TILL": "Till", "BANK": "Bank", "MPESA": "M-PESA", "WALLET": "Wallet", "TRANSFER": "Transfer"}


def _scope_accounts(user, organization_id):
    if organization_id:
        organization = get_organization_for_user(user, organization_id)
        return Account.objects.filter(organization=organization), organization
    ensure_user_wallets(user)
    return Account.objects.filter(user=user), None


def _is_transfer(metadata):
    return bool((metadata or {}).get("transfer_side"))


def _pay_in_source(payment_method, transaction_type, transfer_side, purpose):
    if transfer_side:
        return "VAULT_TRANSFER", "Vault transfer"
    name = f"{payment_method or ''} {transaction_type or ''}".lower()
    if "refund" in name or "revers" in name:
        return "REFUND", "Refunds & reversals"
    if purpose == "batch_collection":
        return "STK_COLLECTION", "M-PESA STK (payment collection)"
    if "bank" in name:
        return "BANK_DEPOSIT", "Bank deposit"
    return "MPESA_TOPUP", "M-PESA top-up"


def build_wallet_insights(user, organization_id=None, days=90, months=12):
    days = min(max(int(days or 90), 7), 366)
    months = min(max(int(months or 12), 1), 24)
    accounts, _ = _scope_accounts(user, organization_id)
    accounts = list(accounts)
    primary = next((a for a in accounts if a.account_kind == Account.AccountKind.PRIMARY), None)
    vault = next((a for a in accounts if a.account_kind == Account.AccountKind.VAULT), None)
    today = timezone.localdate()
    start = today - timedelta(days=days - 1)

    completed = LedgerTransaction.objects.filter(account__in=accounts, status=COMPLETED).order_by()

    # End-of-day posted balances, walked back from today's balance using completed movements per day.
    def series_for(account):
        if not account:
            return {}
        net_by_day = {}
        for r in completed.filter(account=account, created_at__date__gt=start - timedelta(days=1)).annotate(d=TruncDate("created_at")).values("d", "direction").annotate(t=Sum("amount_minor")):
            sign = 1 if r["direction"] == PAY_IN else -1 if r["direction"] == PAY_OUT else 0
            net_by_day[r["d"]] = net_by_day.get(r["d"], ZERO) + sign * (r["t"] or 0)
        balance = account.current_balance_minor or ZERO
        result = {}
        for i in range(days):
            day = today - timedelta(days=i)
            result[day] = balance
            balance -= net_by_day.get(day, ZERO)
        return result

    primary_series, vault_series = series_for(primary), series_for(vault)
    balance_series = [
        {"date": (start + timedelta(days=i)).isoformat(),
         "primary_minor": minor(primary_series.get(start + timedelta(days=i), 0)),
         "vault_minor": minor(vault_series.get(start + timedelta(days=i), 0))}
        for i in range(days)
    ]

    first_month = add_months(month_start(today), -(months - 1))
    external = completed.filter(created_at__date__gte=first_month).exclude(metadata__has_key="transfer_side")
    flows = {}
    for r in external.annotate(m=TruncMonth("created_at")).values("m", "direction").annotate(t=Sum("amount_minor")):
        flows.setdefault(r["m"].strftime("%Y-%m"), {})[r["direction"]] = r["t"] or 0
    if organization_id:
        instructions = PaymentInstruction.objects.filter(batch__organization_id=organization_id)
    else:
        instructions = PaymentInstruction.objects.filter(batch__user=user)
    fees = {
        r["m"].strftime("%Y-%m"): r["t"] or 0
        for r in instructions.filter(status=PaymentInstruction.Status.SUCCEEDED, created_at__date__gte=first_month).order_by()
        .annotate(m=TruncMonth("created_at")).values("m").annotate(t=Sum("fee_amount_minor"))
    }
    monthly = []
    for i in range(months):
        m = add_months(first_month, i)
        key = m.strftime("%Y-%m")
        monthly.append({"month": key, "label": m.strftime("%b"), "inflow_minor": minor(flows.get(key, {}).get(PAY_IN, 0)),
                        "outflow_minor": minor(flows.get(key, {}).get(PAY_OUT, 0)), "fees_minor": minor(fees.get(key, 0))})

    sources = {}
    for r in (completed.filter(direction=PAY_IN, created_at__date__gte=first_month)
              .values("payment_method__name", "transaction_type__name", "metadata__transfer_side", "metadata__purpose")
              .annotate(t=Sum("amount_minor"), n=Count("id"))):
        key, label = _pay_in_source(r["payment_method__name"], r["transaction_type__name"], r["metadata__transfer_side"], r["metadata__purpose"])
        acc = sources.setdefault(key, {"source": key, "label": label, "amount": ZERO, "count": 0})
        acc["amount"] += r["t"] or 0
        acc["count"] += r["n"]
    topup_sources = sorted(
        ({"source": s["source"], "label": s["label"], "amount_minor": minor(s["amount"]), "count": s["count"]} for s in sources.values()),
        key=lambda s: s["amount_minor"], reverse=True,
    )
    return {
        "currency": "KES",
        "organization_id": str(organization_id) if organization_id else None,
        "available_minor": minor(primary.available_balance_minor if primary else 0),
        "reserved_minor": minor(primary.reserved_balance_minor if primary else 0),
        "uncleared_minor": minor(primary.uncleared_balance_minor if primary else 0),
        "vault_minor": minor(vault.available_balance_minor if vault else 0),
        "balance_series": balance_series,
        "monthly": monthly,
        "topup_sources": topup_sources,
    }


def build_transaction_insights(user, organization_id=None, filters=None):
    """Same filters and scoping as base.services.build_transaction_summary, aggregated for charts."""
    filters = filters or {}
    kind = str(filters.get("transaction_kind") or filters.get("kind") or "pay_out").lower()
    today = timezone.localdate()
    date_from = parse_date(filters.get("date_from"), "date_from") or today - timedelta(days=30)
    date_to = parse_date(filters.get("date_to"), "date_to") or today
    if date_to < date_from:
        raise ValidationError("date_to must be on or after date_from.")
    bucket = str(filters.get("bucket") or "").lower() or ("day" if (date_to - date_from).days <= 45 else "week")
    if bucket not in {"day", "week"}:
        raise ValidationError("bucket must be day or week.")

    rows = []  # (date, status_bucket, amount, fee, rail, category)
    if kind in {"pay_in", "pay-ins", "payins", "statement"}:
        accounts, _ = _scope_accounts(user, organization_id)
        queryset = LedgerTransaction.objects.filter(account__in=accounts, created_at__date__gte=date_from, created_at__date__lte=date_to)
        if filters.get("status"):
            queryset = _apply_ledger_status_filter(queryset, filters["status"])
        if kind == "statement":
            queryset = queryset.filter(status=COMPLETED)
        else:
            queryset = queryset.filter(direction=PAY_IN)
        for r in (queryset.order_by().annotate(d=TruncDate("created_at"))
                  .values("d", "status", "payment_method__name", "transaction_type__name", "transaction_type__simple_name", "direction")
                  .annotate(n=Count("id"), t=Sum("amount_minor"))):
            status = "SUCCEEDED" if r["status"] == COMPLETED else r["status"]
            method = (r["payment_method__name"] or "").lower()
            rail = "MPESA" if "pay in" in method else "WALLET"
            rows.append((r["d"], status, r["n"], r["t"] or 0, ZERO, rail, r["transaction_type__name"], r["transaction_type__simple_name"]))
        kind = "statement" if kind == "statement" else "pay_in"
    else:
        queryset = _instruction_queryset_for_user(user, organization_id)
        if filters.get("status"):
            queryset = _apply_instruction_status_filter(queryset, filters["status"])
        if filters.get("category"):
            queryset = queryset.filter(category=str(filters["category"]).strip())
        if filters.get("recipient_type") in Payee.PayeeType.values:
            queryset = queryset.filter(recipient_type=filters["recipient_type"])
        if filters.get("q"):
            term = str(filters["q"]).strip()
            queryset = queryset.filter(Q(recipient_name__icontains=term) | Q(external_reference__icontains=term) | Q(microservice_request_id__icontains=term))
        queryset = queryset.filter(created_at__date__gte=date_from, created_at__date__lte=date_to).order_by()
        for r in (queryset.annotate(d=TruncDate("created_at")).values("d", "status", "batch__status", "recipient_type", "category")
                  .annotate(n=Count("id"), t=Sum("amount_minor"), f=Sum("fee_amount_minor"))):
            status = r["status"]
            if status == PaymentInstruction.Status.PENDING:
                status = "PROCESSING" if r["batch__status"] == "PROCESSING" else "PENDING"
            rows.append((r["d"], status, r["n"], r["t"] or 0, r["f"] or 0, r["recipient_type"], r["category"], None))
        kind = "pay_out"

    def period_of(day):
        return day - timedelta(days=day.weekday()) if bucket == "week" else day

    periods = []
    cursor = period_of(date_from)
    while cursor <= date_to:
        periods.append(cursor)
        cursor += timedelta(days=7 if bucket == "week" else 1)
    series_map = {p: {"count": 0, "amount": ZERO, "fees": ZERO, "ok": 0, "bad": 0} for p in periods}
    by_status, by_rail, by_category = {}, {}, {}
    for day, status, n, amount, fee, rail, category, category_name in rows:
        s = series_map.setdefault(period_of(day), {"count": 0, "amount": ZERO, "fees": ZERO, "ok": 0, "bad": 0})
        s["count"] += n
        s["amount"] += amount
        s["fees"] += fee
        s["ok"] += n if status == "SUCCEEDED" else 0
        s["bad"] += n if status == "FAILED" else 0
        for bucket_map, key, label in ((by_status, status, status.title()), (by_rail, rail, RAIL_LABELS.get(rail, str(rail).title())),
                                       (by_category, category or "general", category_name or category_label(category))):
            acc = bucket_map.setdefault(key, {"label": label, "count": 0, "amount": ZERO})
            acc["count"] += n
            acc["amount"] += amount
    series = [
        {"period": p.isoformat(), "label": f"{p.day} {p:%b}", "count": series_map[p]["count"], "amount_minor": minor(series_map[p]["amount"]),
         "fees_minor": minor(series_map[p]["fees"]), "succeeded_count": series_map[p]["ok"], "failed_count": series_map[p]["bad"]}
        for p in periods
    ]
    total_count = sum(v["count"] for v in series_map.values())
    succeeded = sum(v["ok"] for v in series_map.values())

    def listing(source, key_name):
        return sorted(({key_name: k, "label": v["label"], "count": v["count"], "amount_minor": minor(v["amount"])} for k, v in source.items()),
                      key=lambda item: item["amount_minor"], reverse=True)

    return {
        "transaction_kind": kind,
        "bucket": bucket,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "currency": "KES",
        "series": series,
        "by_status": [{"status": item["status"], "count": item["count"], "amount_minor": item["amount_minor"]} for item in listing(by_status, "status")],
        "by_rail": listing(by_rail, "rail"),
        "by_category": listing(by_category, "category"),
        "totals": {
            "count": total_count,
            "amount_minor": minor(sum((v["amount"] for v in series_map.values()), ZERO)),
            "fees_minor": minor(sum((v["fees"] for v in series_map.values()), ZERO)),
            "success_rate": round(succeeded / total_count * 100, 1) if total_count else None,
        },
    }
