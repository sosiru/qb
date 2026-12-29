from django.http import JsonResponse

from base.services import DomainError
from corporate.insights import build_insights
from corporate.ledger_insights import build_transaction_insights, build_wallet_insights

from .auth import api_view, json_error, require_auth
from .views import _handle_domain_error


@api_view
@require_auth
def dashboard_insights_view(request):
    if request.method != "GET":
        return json_error("Method not allowed.", status=405)
    try:
        months = int(request.GET.get("months") or 6)
    except ValueError:
        return json_error("months must be a whole number.", status=400)
    try:
        return JsonResponse(build_insights(request.api_user, request.GET.get("organization_id") or None, months))
    except DomainError as exc:
        return _handle_domain_error(exc)


@api_view
@require_auth
def wallet_insights_view(request):
    if request.method != "GET":
        return json_error("Method not allowed.", status=405)
    try:
        days = int(request.GET.get("days") or 90)
        months = int(request.GET.get("months") or 12)
    except ValueError:
        return json_error("days and months must be whole numbers.", status=400)
    try:
        return JsonResponse(build_wallet_insights(request.api_user, request.GET.get("organization_id") or None, days, months))
    except DomainError as exc:
        return _handle_domain_error(exc)


@api_view
@require_auth
def transaction_insights_view(request):
    if request.method != "GET":
        return json_error("Method not allowed.", status=405)
    filters = {key: request.GET.get(key) for key in ("transaction_kind", "kind", "status", "category", "recipient_type", "q", "date_from", "date_to", "bucket")}
    try:
        return JsonResponse(build_transaction_insights(request.api_user, request.GET.get("organization_id") or None, filters))
    except DomainError as exc:
        return _handle_domain_error(exc)
