"""Platform super admin console: organisation/user switchers, read-only view-as, platform audit log,
and the dev-only demo account list."""
import uuid

from django.db.models import Count, Q, Sum
from django.http import Http404, JsonResponse
from django.utils import timezone

from audit.models import AuditLog
from base.models import Organization, OrganizationMembership
from base.services import DomainError
from corporate.services import active_organizations, audit_log_page, minor, paginate
from eusers.models import User
from ledger.models import Account

from .auth import api_view, get_request_data, is_platform_admin, json_error, require_auth, view_as_exempt, view_as_forbidden


def _admin_guard(request):
    if not is_platform_admin(request.api_user):
        return json_error("Platform admin access is required.", status=403, extra={"code": "ADMIN_REQUIRED"})
    return None


def _client_meta(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    return {
        "ip_address": forwarded.split(",", 1)[0].strip() if forwarded else request.META.get("REMOTE_ADDR", ""),
        "user_agent": request.META.get("HTTP_USER_AGENT", "")[:255],
    }


@api_view
@require_auth
@view_as_forbidden
def admin_organizations_view(request):
    if request.method != "GET":
        return json_error("Method not allowed.", status=405)
    denied = _admin_guard(request)
    if denied:
        return denied
    queryset = active_organizations()
    term = str(request.GET.get("q") or "").strip()
    if term:
        queryset = queryset.filter(Q(name__icontains=term) | Q(registration_number__icontains=term))
    queryset = queryset.annotate(
        member_count=Count("memberships", filter=Q(memberships__is_active=True), distinct=True)
    ).order_by("name")
    try:
        rows, count, page, page_size = paginate(queryset, request.GET)
    except DomainError as exc:
        return json_error(str(exc), status=400)
    balances = dict(
        Account.objects.filter(organization__in=[o.id for o in rows], account_kind=Account.AccountKind.PRIMARY)
        .values("organization_id").annotate(t=Sum("available_balance_minor")).values_list("organization_id", "t")
    )
    return JsonResponse({
        "results": [
            {
                "id": str(org.id),
                "name": org.name,
                "registration_number": org.registration_number,
                "kyc_status": org.kyc_status,
                "member_count": org.member_count,
                "wallet_balance_minor": minor(balances.get(org.id) or 0),
                "created_at": org.created_at.isoformat(),
            }
            for org in rows
        ],
        "count": count,
        "page": page,
        "page_size": page_size,
    })


@api_view
@require_auth
@view_as_forbidden
def admin_users_view(request):
    if request.method != "GET":
        return json_error("Method not allowed.", status=405)
    denied = _admin_guard(request)
    if denied:
        return denied
    queryset = User.objects.all()
    term = str(request.GET.get("q") or "").strip()
    if term:
        queryset = queryset.filter(Q(full_name__icontains=term) | Q(phone_number__icontains=term) | Q(email__icontains=term))
    account_type = str(request.GET.get("account_type") or "").strip().upper()
    if account_type in User.AccountType.values:
        queryset = queryset.filter(account_type=account_type)
    queryset = queryset.order_by("full_name", "phone_number")
    try:
        rows, count, page, page_size = paginate(queryset, request.GET)
    except DomainError as exc:
        return json_error(str(exc), status=400)
    return JsonResponse({
        "results": [
            {
                "id": str(u.id),
                "full_name": u.full_name,
                "phone_number": u.phone_number,
                "email": u.email,
                "account_type": u.account_type,
                "is_active": u.is_active,
                "is_platform_admin": is_platform_admin(u),
            }
            for u in rows
        ],
        "count": count,
        "page": page,
        "page_size": page_size,
    })


def _resolve_view_as_target(data):
    kind = str(data.get("kind") or "").strip().upper()
    target_id = str(data.get("id") or "").strip()
    try:
        uuid.UUID(target_id)
    except ValueError:
        raise ValueError("id must be a valid UUID.")
    if kind == "ORGANIZATION":
        org = Organization.objects.filter(id=target_id).first()
        if not org:
            raise LookupError("Organisation not found.")
        return kind, org, org.name, "organization"
    if kind == "USER":
        user = User.objects.filter(id=target_id).first()
        if not user:
            raise LookupError("User not found.")
        return kind, user, user.full_name or user.phone_number, "user"
    raise ValueError('kind must be "ORGANIZATION" or "USER".')


@api_view
@require_auth
@view_as_forbidden
def admin_view_as_view(request):
    if request.method != "POST":
        return json_error("Method not allowed.", status=405)
    denied = _admin_guard(request)
    if denied:
        return denied
    try:
        data = get_request_data(request)
        kind, target, label, target_type = _resolve_view_as_target(data)
    except ValueError as exc:
        return json_error(str(exc), status=400)
    except LookupError as exc:
        return json_error(str(exc), status=404)
    if kind == "USER":
        if not target.is_active:
            return json_error("This account is deactivated.", status=400)
        if target.id != request.api_user.id and is_platform_admin(target):
            return json_error("You cannot view as another platform admin.", status=403, extra={"code": "VIEW_AS_FORBIDDEN"})
    started_at = timezone.now()
    metadata = {"kind": kind, "label": label, "read_only": True, **_client_meta(request)}
    if kind == "ORGANIZATION":
        metadata.update({"organization_id": str(target.id), "organization_name": target.name})
    else:
        metadata.update({"user_id": str(target.id), "phone_number": target.phone_number})
    AuditLog.objects.create(
        actor=request.api_user,
        action="VIEW_AS_START",
        target_type=target_type,
        target_id=target.id,
        description=f"Started read-only view as {kind.lower()} {label}.",
        metadata=metadata,
    )
    payload = {"kind": kind, "id": str(target.id), "label": label, "read_only": True, "started_at": started_at.isoformat()}
    if kind == "ORGANIZATION":
        payload["header"] = f"org:{target.id}"
        payload["organization_id"] = str(target.id)
    else:
        payload["header"] = f"user:{target.id}"
        payload["account_type"] = target.account_type
    return JsonResponse({"view_as": payload})


@api_view
@require_auth
@view_as_exempt
def admin_view_as_exit_view(request):
    if request.method != "POST":
        return json_error("Method not allowed.", status=405)
    denied = _admin_guard(request)
    if denied:
        return denied
    try:
        data = get_request_data(request)
        kind, target, label, target_type = _resolve_view_as_target(data)
    except ValueError as exc:
        return json_error(str(exc), status=400)
    except LookupError as exc:
        return json_error(str(exc), status=404)
    metadata = {"kind": kind, "label": label, **_client_meta(request)}
    if kind == "ORGANIZATION":
        metadata.update({"organization_id": str(target.id), "organization_name": target.name})
    else:
        metadata.update({"user_id": str(target.id)})
    AuditLog.objects.create(
        actor=request.api_user,
        action="VIEW_AS_EXIT",
        target_type=target_type,
        target_id=target.id,
        description=f"Ended read-only view as {kind.lower()} {label}.",
        metadata=metadata,
    )
    return JsonResponse({"ok": True})


@api_view
@require_auth
@view_as_forbidden
def admin_audit_logs_view(request):
    if request.method != "GET":
        return json_error("Method not allowed.", status=405)
    denied = _admin_guard(request)
    if denied:
        return denied
    queryset = AuditLog.objects.select_related("actor").exclude(action="http.request")
    if request.GET.get("organization_id"):
        from corporate.services import org_audit_queryset

        org = Organization.objects.filter(id=request.GET["organization_id"]).first()
        if not org:
            return json_error("Organisation not found.", status=404)
        queryset = org_audit_queryset(org)
    if request.GET.get("actor_id"):
        queryset = queryset.filter(actor_id=request.GET["actor_id"])
    try:
        return JsonResponse(audit_log_page(queryset, request.GET))
    except DomainError as exc:
        return json_error(str(exc), status=400)


# ----------------------------------------------------------------------------- dev-only demo accounts

DEMO_PASSWORD = "Demo@2026"
DEMO_PASSWORD_OVERRIDES = {"254710956633": "2755"}
DEMO_PHONE_PREFIXES = ("2547000000", "2547110000", "2547220000", "2547330000", "2547440000")
DEMO_EXTRA_PHONES = {"254710956633"}
ROLE_ORDER = {"SUPERADMIN": 0, "ADMIN": 1, "MAKER": 2, "CHECKER": 3, "VIEWER": 4, "INDIVIDUAL": 5, "SERVICE_PROVIDER": 6}


@api_view
def demo_accounts_view(request):
    """Seeded demo logins for the local/stage sign-in helper. 404 unless demo data is allowed (never in production)."""
    from qb.environment import demo_data_allowed

    if not demo_data_allowed():
        raise Http404("Not found.")
    if request.method != "GET":
        return json_error("Method not allowed.", status=405)
    phone_filter = Q(phone_number__in=DEMO_EXTRA_PHONES)
    for prefix in DEMO_PHONE_PREFIXES:
        phone_filter |= Q(phone_number__startswith=prefix)
    users = User.objects.filter(phone_filter, is_active=True).order_by("phone_number")
    memberships = {}
    for m in OrganizationMembership.objects.select_related("organization").filter(user__in=users, is_active=True).order_by("organization__name"):
        memberships.setdefault(m.user_id, []).append(m)
    accounts = []
    for user in users:
        password = DEMO_PASSWORD_OVERRIDES.get(user.phone_number, DEMO_PASSWORD)
        base = {"phone_number": user.phone_number, "password": password, "full_name": user.full_name, "account_type": user.account_type}
        if is_platform_admin(user):
            accounts.append({**base, "group": "Platform", "label": "Super admin", "role": "SUPERADMIN", "organization": None})
        elif user.account_type == User.AccountType.SERVICE_PROVIDER:
            accounts.append({**base, "group": "Partners", "label": "Service provider", "role": "SERVICE_PROVIDER", "organization": None})
        elif user.account_type == User.AccountType.INDIVIDUAL:
            accounts.append({**base, "group": "Individuals", "label": "Individual", "role": "INDIVIDUAL", "organization": None})
        for m in memberships.get(user.id, []):
            accounts.append({**base, "group": m.organization.name, "label": f"Corporate {m.role.lower()}", "role": m.role,
                             "organization": m.organization.name, "organization_id": str(m.organization_id)})
    group_rank = lambda g: {"Platform": 0, "Individuals": 8, "Partners": 9}.get(g, 1)  # noqa: E731
    accounts.sort(key=lambda a: (group_rank(a["group"]), a["group"], ROLE_ORDER.get(a["role"], 9), a["phone_number"]))
    return JsonResponse({"accounts": accounts, "otp": "00000"})
