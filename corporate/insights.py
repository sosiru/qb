"""GET /dashboard/insights/ — chart-ready aggregates for the personal or organisation dashboard."""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate, TruncMonth
from django.utils import timezone

from base.models import OrganizationMembership, Payee, PaymentBatch, PaymentInstruction, PaymentSchedule
from base.services import ensure_user_wallets, get_organization_for_user, instruction_receipt_number
from ledger.models import Account, Transaction as LedgerTransaction

from .models import Department
from .services import (
    add_months,
    budget_figures,
    category_label,
    department_spend_map,
    minor,
    month_start,
    org_audit_queryset,
    serialize_audit_log,
)

ZERO = Decimal("0")
IN_FLIGHT_BATCH = [PaymentBatch.Status.APPROVED, PaymentBatch.Status.PROCESSING]


def _status_bucket(status, batch_status):
    if status == PaymentInstruction.Status.PENDING:
        return "PROCESSING" if batch_status in IN_FLIGHT_BATCH else "PENDING"
    return status


def _month_keys(first_month, months):
    return [add_months(first_month, i) for i in range(months)]


def _schedule_occurrences(schedule, start, end):
    """Due dates of a schedule within [start, end]."""
    occurrence = schedule.next_due_date
    interval = max(schedule.interval_months or 1, 1)
    step = 0
    while occurrence <= end and step < 60:
        if occurrence >= start:
            yield occurrence
        step += 1
        nxt = add_months(schedule.next_due_date.replace(day=1), interval * step)
        occurrence = nxt.replace(day=min(schedule.day_of_month, (add_months(nxt, 1) - timedelta(days=1)).day))


def build_insights(user, organization_id=None, months=6):
    months = min(max(int(months or 6), 1), 24)
    today = timezone.localdate()
    this_month = month_start(today)
    last_month = add_months(this_month, -1)
    first_month = add_months(this_month, -(months - 1))
    organization = get_organization_for_user(user, organization_id) if organization_id else None

    if organization:
        accounts = Account.objects.filter(organization=organization)
        instructions = PaymentInstruction.objects.filter(batch__organization=organization)
        schedules = PaymentSchedule.objects.filter(payee__organization=organization, active=True, payee__active=True)
    else:
        ensure_user_wallets(user)
        accounts = Account.objects.filter(user=user)
        instructions = PaymentInstruction.objects.filter(batch__user=user)
        schedules = PaymentSchedule.objects.filter(payee__user=user, active=True, payee__active=True)
    instructions = instructions.order_by()
    succeeded = instructions.filter(status=PaymentInstruction.Status.SUCCEEDED)
    pay_ins = LedgerTransaction.objects.filter(
        account__in=accounts, direction=LedgerTransaction.Direction.PAY_IN, status=LedgerTransaction.Status.COMPLETED
    ).order_by()

    def total(queryset, field="amount_minor"):
        return queryset.aggregate(t=Sum(field))["t"] or ZERO

    def in_month(queryset, start):
        return queryset.filter(created_at__date__gte=start, created_at__date__lt=add_months(start, 1))

    wallet = accounts.filter(account_kind=Account.AccountKind.PRIMARY).first()
    vault = accounts.filter(account_kind=Account.AccountKind.VAULT).first()
    upcoming_qs = schedules.select_related("payee").filter(next_due_date__gte=today, next_due_date__lte=today + timedelta(days=30))
    upcoming = list(upcoming_qs.order_by("next_due_date", "payee__label"))

    kpis = {
        "wallet_balance_minor": minor(wallet.available_balance_minor if wallet else 0),
        "vault_balance_minor": minor(vault.available_balance_minor if vault else 0),
        "pay_in_this_month_minor": minor(total(in_month(pay_ins, this_month))),
        "pay_out_this_month_minor": minor(total(in_month(succeeded, this_month))),
        "pay_out_last_month_minor": minor(total(in_month(succeeded, last_month))),
        "fees_this_month_minor": minor(total(in_month(succeeded, this_month), "fee_amount_minor")),
        "upcoming_30d_minor": minor(sum((s.amount_minor for s in upcoming), ZERO)),
        "upcoming_30d_count": len(upcoming),
    }

    # Monthly pay-in / pay-out / fees, zero-filled.
    window_succeeded = succeeded.filter(created_at__date__gte=first_month)
    out_by_month = {
        r["m"].strftime("%Y-%m"): r
        for r in window_succeeded.annotate(m=TruncMonth("created_at")).values("m").annotate(out=Sum("amount_minor"), fees=Sum("fee_amount_minor"))
    }
    in_by_month = {
        r["m"].strftime("%Y-%m"): r["t"]
        for r in pay_ins.filter(created_at__date__gte=first_month).annotate(m=TruncMonth("created_at")).values("m").annotate(t=Sum("amount_minor"))
    }
    counts_by_month = {}
    for r in instructions.filter(created_at__date__gte=first_month).annotate(m=TruncMonth("created_at")).values("m").annotate(
        n=Count("id"), ok=Count("id", filter=Q(status=PaymentInstruction.Status.SUCCEEDED))
    ):
        counts_by_month[r["m"].strftime("%Y-%m")] = (r["n"], r["ok"])
    month_list = _month_keys(first_month, months)
    monthly = []
    for m in month_list:
        key = m.strftime("%Y-%m")
        row = out_by_month.get(key) or {}
        monthly.append({
            "month": key,
            "label": m.strftime("%b"),
            "pay_in_minor": minor(in_by_month.get(key) or 0),
            "pay_out_minor": minor(row.get("out") or 0),
            "fees_minor": minor(row.get("fees") or 0),
            "count": counts_by_month.get(key, (0, 0))[0],
            "succeeded_count": counts_by_month.get(key, (0, 0))[1],
            "success_rate": (
                round(counts_by_month[key][1] / counts_by_month[key][0] * 100, 1) if counts_by_month.get(key, (0, 0))[0] else None
            ),
        })

    # Daily sparkline, last 30 days.
    day_start = today - timedelta(days=29)
    out_by_day = {
        r["d"]: r["t"]
        for r in succeeded.filter(created_at__date__gte=day_start).annotate(d=TruncDate("created_at")).values("d").annotate(t=Sum("amount_minor"))
    }
    in_by_day = {
        r["d"]: r["t"]
        for r in pay_ins.filter(created_at__date__gte=day_start).annotate(d=TruncDate("created_at")).values("d").annotate(t=Sum("amount_minor"))
    }
    daily = []
    for i in range(30):
        d = day_start + timedelta(days=i)
        daily.append({"date": d.isoformat(), "pay_in_minor": minor(in_by_day.get(d) or 0), "pay_out_minor": minor(out_by_day.get(d) or 0)})

    by_category = [
        {"category": r["category"] or "general", "label": category_label(r["category"]), "amount_minor": minor(r["t"]), "count": r["n"]}
        for r in window_succeeded.values("category").annotate(t=Sum("amount_minor"), n=Count("id")).order_by("-t")
    ]

    upcoming_payload = [
        {
            "schedule_id": str(s.id),
            "payee_id": str(s.payee_id),
            "payee_label": s.payee.label,
            "category": s.payee.expense_category,
            "category_label": category_label(s.payee.expense_category),
            "amount_minor": minor(s.amount_minor),
            "next_due_date": s.next_due_date.isoformat(),
            "requires_approval": s.requires_approval,
        }
        for s in upcoming
    ]

    recent_items = []
    for instruction in instructions.select_related("batch").order_by("-created_at")[:8]:
        recent_items.append({
            "id": str(instruction.id),
            "reference": instruction_receipt_number(instruction),
            "recipient": instruction.recipient_name,
            "direction": "PAY_OUT",
            "status": _status_bucket(instruction.status, instruction.batch.status),
            "amount_minor": minor(instruction.amount_minor),
            "fee_minor": minor(instruction.fee_amount_minor),
            "created_at": instruction.created_at.isoformat(),
            "_sort": instruction.created_at,
        })
    for entry in pay_ins.select_related("transaction_type").order_by("-created_at")[:8]:
        recent_items.append({
            "id": str(entry.id),
            "reference": entry.transaction_receipt or entry.internal_reference,
            "recipient": entry.description or "Wallet top-up",
            "direction": "PAY_IN",
            "status": "SUCCEEDED",
            "amount_minor": minor(entry.amount_minor),
            "fee_minor": 0,
            "created_at": entry.created_at.isoformat(),
            "_sort": entry.created_at,
        })
    recent_items.sort(key=lambda item: item["_sort"], reverse=True)
    recent = [{k: v for k, v in item.items() if k != "_sort"} for item in recent_items[:8]]

    payload = {
        "kind": "CORPORATE" if organization else "INDIVIDUAL",
        "currency": "KES",
        "organization_id": str(organization.id) if organization else None,
        "months": months,
        "generated_at": timezone.now().isoformat(),
        "kpis": kpis,
        "monthly": monthly,
        "daily": daily,
        "by_category": by_category,
        "upcoming": upcoming_payload,
        "recent": recent,
    }
    if organization:
        payload.update(_corporate_insights(organization, instructions, schedules, month_list, first_month, today, kpis))
    return payload


def _corporate_insights(organization, instructions, schedules, month_list, first_month, today, kpis):
    pending = PaymentBatch.objects.filter(organization=organization, status=PaymentBatch.Status.PENDING_APPROVAL)
    pending_totals = pending.aggregate(base=Sum("total_amount_minor"), fees=Sum("fee_amount_minor"), n=Count("id"))
    kpis.update({
        "pending_approval_count": pending_totals["n"] or 0,
        "pending_approval_minor": minor((pending_totals["base"] or 0) + (pending_totals["fees"] or 0)),
        "failed_30d_count": instructions.filter(status=PaymentInstruction.Status.FAILED, created_at__date__gte=today - timedelta(days=30)).count(),
        "active_payees": Payee.objects.filter(organization=organization, active=True).count(),
        "members": OrganizationMembership.objects.filter(organization=organization, is_active=True).count(),
    })

    window = instructions.filter(created_at__date__gte=first_month)
    by_status = {}
    by_month_status = {}
    for r in window.annotate(m=TruncMonth("created_at")).values("m", "status", "batch__status").annotate(n=Count("id"), t=Sum("amount_minor")):
        bucket = _status_bucket(r["status"], r["batch__status"])
        acc = by_status.setdefault(bucket, {"count": 0, "amount": ZERO})
        acc["count"] += r["n"]
        acc["amount"] += r["t"] or 0
        month = by_month_status.setdefault(r["m"].strftime("%Y-%m"), {})
        month[bucket] = month.get(bucket, ZERO) + (r["t"] or 0)
    order = ["SUCCEEDED", "PROCESSING", "PENDING", "FAILED"]
    payouts_by_status = [
        {"status": s, "count": by_status.get(s, {}).get("count", 0), "amount_minor": minor(by_status.get(s, {}).get("amount", 0))}
        for s in order
    ]
    monthly_by_status = []
    for m in month_list:
        values = by_month_status.get(m.strftime("%Y-%m"), {})
        monthly_by_status.append({
            "month": m.strftime("%Y-%m"),
            "label": m.strftime("%b"),
            "succeeded_minor": minor(values.get("SUCCEEDED", 0)),
            "processing_minor": minor(values.get("PROCESSING", 0) + values.get("PENDING", 0)),
            "failed_minor": minor(values.get("FAILED", 0)),
        })

    succeeded_window = window.filter(status=PaymentInstruction.Status.SUCCEEDED)
    by_payee = [
        {"payee_id": str(r["payee_id"]) if r["payee_id"] else None, "label": r["recipient_name"], "amount_minor": minor(r["t"]), "count": r["n"]}
        for r in succeeded_window.values("payee_id", "recipient_name").annotate(t=Sum("amount_minor"), n=Count("id")).order_by("-t")[:8]
    ]

    departments = list(Department.objects.filter(organization=organization, active=True).order_by("name"))
    spend = department_spend_map(organization)
    by_department = []
    for d in departments:
        spent = spend.get(d.id, ZERO)
        pct, status = budget_figures(d, spent)
        by_department.append({
            "department_id": str(d.id),
            "name": d.name,
            "amount_minor": minor(spent),
            "budget_minor": minor(d.monthly_budget_minor),
            "utilisation_pct": pct,
            "budget_status": status,
        })
    dept_month = {}
    for r in (
        succeeded_window.filter(payee__department_link__department__organization=organization)
        .annotate(m=TruncMonth("created_at"))
        .values("m", "payee__department_link__department__name")
        .annotate(t=Sum("amount_minor"))
    ):
        dept_month.setdefault(r["m"].strftime("%Y-%m"), {})[r["payee__department_link__department__name"]] = r["t"] or 0
    names = [d.name for d in departments]
    monthly_by_department = [
        {
            "month": m.strftime("%Y-%m"),
            "label": m.strftime("%b"),
            "values": {name: minor(dept_month.get(m.strftime("%Y-%m"), {}).get(name, 0)) for name in names},
        }
        for m in month_list
    ]

    batches = (
        PaymentBatch.objects.filter(organization=organization)
        .exclude(status=PaymentBatch.Status.DRAFT)
        .annotate(
            n=Count("instructions"),
            ok=Count("instructions", filter=Q(instructions__status=PaymentInstruction.Status.SUCCEEDED)),
            bad=Count("instructions", filter=Q(instructions__status=PaymentInstruction.Status.FAILED)),
            waiting=Count("instructions", filter=Q(instructions__status=PaymentInstruction.Status.PENDING)),
        )
        .order_by("-created_at")[:10]
    )
    batch_performance = []
    for b in batches:
        started = b.submitted_at or b.created_at
        completion = int((b.processed_at - started).total_seconds()) if b.processed_at and started else None
        batch_performance.append({
            "batch_id": str(b.id),
            "name": b.description or b.source_file_name or "Payment batch",
            "status": b.status,
            "created_at": b.created_at.isoformat(),
            "instruction_count": b.n,
            "succeeded": b.ok,
            "failed": b.bad,
            "pending": b.waiting,
            "gross_amount_minor": minor(b.total_amount_minor + b.fee_amount_minor),
            "completion_seconds": completion,
        })

    team_activity = [
        {k: v for k, v in serialize_audit_log(entry).items() if k in {"actor_name", "action", "description", "created_at"}}
        for entry in org_audit_queryset(organization).order_by("-created_at")[:10]
    ]

    week_zero = today - timedelta(days=today.weekday())
    weeks = [week_zero + timedelta(weeks=i) for i in range(8)]
    horizon_end = weeks[-1] + timedelta(days=6)
    buckets = {w: ZERO for w in weeks}
    for schedule in schedules:
        for due in _schedule_occurrences(schedule, today, horizon_end):
            buckets[due - timedelta(days=due.weekday())] += schedule.amount_minor
    forecast = [{"week_start": w.isoformat(), "label": f"{w.day} {w:%b}", "amount_minor": minor(buckets[w])} for w in weeks]

    return {
        "payouts_by_status": payouts_by_status,
        "monthly_by_status": monthly_by_status,
        "by_payee": by_payee,
        "by_department": by_department,
        "monthly_by_department": monthly_by_department,
        "batch_performance": batch_performance,
        "team_activity": team_activity,
        "forecast": forecast,
    }
