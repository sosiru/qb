"""
Read-only API over ActivityLog, for the Tanzira activity console.

Every call needs the shared token from ACTIVITY_LOG_API_TOKEN, sent as
`Authorization: Bearer <token>` (or `X-Activity-Token`). Without a configured token
the API is disabled and answers 503.

    GET /_activity/logs/?limit=50&before=<iso>&q=&method=&status=4xx&ip=&user=&since=<iso>
    GET /_activity/logs/<id>/
    GET /_activity/stats/?hours=24
"""
import hmac
from datetime import timedelta, timezone as dt_timezone
from functools import wraps

from django.conf import settings
from django.db.models import Avg, Count, Q
from django.db.models.functions import TruncHour
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET

from .models import ActivityLog

SUMMARY_FIELDS = (
    "id", "created_at", "request_id", "method", "path", "route", "query_params", "status_code",
    "duration_ms", "response_size", "source_ip", "user_id", "user_label", "user_agent",
)
SERVICE = lambda: getattr(settings, "ACTIVITY_LOG_SERVICE", "")  # noqa: E731


def token_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        expected = getattr(settings, "ACTIVITY_LOG_API_TOKEN", "")
        if not expected:
            return JsonResponse({"message": "The activity log API is disabled: ACTIVITY_LOG_API_TOKEN is not set."}, status=503)
        auth = request.headers.get("Authorization", "")
        given = auth[7:] if auth.lower().startswith("bearer ") else request.headers.get("X-Activity-Token", "")
        if not given or not hmac.compare_digest(given.encode(), expected.encode()):
            return JsonResponse({"message": "Invalid or missing activity log token."}, status=401)
        return view(request, *args, **kwargs)
    return wrapper


def _serialize(log, fields):
    data = {f: getattr(log, f) for f in fields}
    data["id"] = str(log.id)
    data["created_at"] = log.created_at.isoformat()
    data["service"] = SERVICE()
    data["has_error"] = bool(log.error) or (log.status_code or 0) >= 500
    return data


def _when(value):
    if not value:
        return None
    parsed = parse_datetime(value.replace(" ", "+"))
    if parsed and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, dt_timezone.utc)
    return parsed


def _filtered(request):
    qs = ActivityLog.objects.all()
    p = request.GET
    if p.get("method"):
        qs = qs.filter(method__in=[m.strip().upper() for m in p["method"].split(",") if m.strip()])
    status = (p.get("status") or "").lower()
    if status in {"2xx", "3xx", "4xx", "5xx"}:
        base = int(status[0]) * 100
        qs = qs.filter(status_code__gte=base, status_code__lt=base + 100)
    elif status.isdigit():
        qs = qs.filter(status_code=int(status))
    elif status == "errors":
        qs = qs.filter(Q(status_code__gte=400) | ~Q(error=""))
    if p.get("ip"):
        qs = qs.filter(source_ip=p["ip"].strip())
    if p.get("user"):
        qs = qs.filter(Q(user_id=p["user"].strip()) | Q(user_label__icontains=p["user"].strip()))
    if p.get("q"):
        term = p["q"].strip()
        qs = qs.filter(
            Q(path__icontains=term) | Q(route__icontains=term) | Q(source_ip__icontains=term)
            | Q(user_label__icontains=term) | Q(request_id=term) | Q(request_body__icontains=term)
        )
    if _when(p.get("since")):
        qs = qs.filter(created_at__gte=_when(p["since"]))
    if _when(p.get("before")):
        qs = qs.filter(created_at__lt=_when(p["before"]))
    return qs


@require_GET
@token_required
def logs(request):
    try:
        limit = max(1, min(int(request.GET.get("limit", 50)), 200))
    except ValueError:
        limit = 50
    rows = list(_filtered(request).only(*SUMMARY_FIELDS, "error").order_by("-created_at")[: limit + 1])
    return JsonResponse({
        "service": SERVICE(),
        "results": [_serialize(r, SUMMARY_FIELDS) for r in rows[:limit]],
        "has_more": len(rows) > limit,
    })


@require_GET
@token_required
def log_detail(request, log_id):
    log = ActivityLog.objects.filter(pk=log_id).first()
    if not log:
        return JsonResponse({"message": "Activity record not found."}, status=404)
    fields = [f.name for f in ActivityLog._meta.fields]
    return JsonResponse(_serialize(log, fields), json_dumps_params={"default": str})


@require_GET
@token_required
def stats(request):
    try:
        hours = max(1, min(int(request.GET.get("hours", 24)), 24 * 30))
    except ValueError:
        hours = 24
    since = timezone.now() - timedelta(hours=hours)
    qs = ActivityLog.objects.filter(created_at__gte=since)
    totals = qs.aggregate(
        total=Count("id"),
        server_errors=Count("id", filter=Q(status_code__gte=500)),
        client_errors=Count("id", filter=Q(status_code__gte=400, status_code__lt=500)),
        unique_ips=Count("source_ip", distinct=True),
        unique_users=Count("user_id", distinct=True, filter=~Q(user_id="")),
        avg_ms=Avg("duration_ms"),
    )
    total = totals["total"]
    totals["p95_ms"] = (
        qs.order_by("duration_ms").values_list("duration_ms", flat=True)[min(total - 1, int(total * 0.95))] if total else None
    )
    hourly = [
        {"hour": row["hour"].isoformat(), "requests": row["requests"], "errors": row["errors"]}
        for row in qs.annotate(hour=TruncHour("created_at", tzinfo=dt_timezone.utc)).values("hour")
        .annotate(requests=Count("id"), errors=Count("id", filter=Q(status_code__gte=400))).order_by("hour")
    ]
    endpoints = list(
        qs.values("method", "path").annotate(requests=Count("id"), errors=Count("id", filter=Q(status_code__gte=400)), avg_ms=Avg("duration_ms"))
        .order_by("-requests")[:8]
    )
    ips = list(qs.exclude(source_ip="").values("source_ip").annotate(requests=Count("id")).order_by("-requests")[:8])
    return JsonResponse(
        {"service": SERVICE(), "hours": hours, "totals": totals, "hourly": hourly, "top_endpoints": endpoints, "top_ips": ips},
        json_dumps_params={"default": str},
    )
