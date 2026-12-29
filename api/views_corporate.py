"""Corporate controls API: departments, approval policies, audit trail, reconciliation, report centre."""
from django.http import Http404, HttpResponse, JsonResponse

from base.services import DomainError, build_approval_queue
from corporate import services as corp
from reports.models import ReportExport
from reports.services import record_transaction_export

from .auth import api_view, get_request_data, json_error, require_auth
from .views import _handle_domain_error as _base_domain_error, _serialize_batch, require_idempotency


def _handle_domain_error(exc):
    if isinstance(exc, corp.NotFoundError):
        return json_error(str(exc), status=404)
    return _base_domain_error(exc)


def _not_allowed():
    return json_error("Method not allowed.", status=405)


def _data(request):
    try:
        return get_request_data(request), None
    except ValueError as exc:
        return None, json_error(str(exc), status=400)


# ----------------------------------------------------------------------------- departments


@api_view
@require_auth
def departments_view(request, organization_id):
    try:
        if request.method == "GET":
            organization, departments = corp.list_departments(request.api_user, organization_id, request.GET)
            items = corp.serialize_departments(organization, departments)
            budget = sum(item["monthly_budget_minor"] for item in items if item["active"])
            spent = sum(item["spent_this_month_minor"] for item in items if item["active"])
            return JsonResponse({
                "departments": items,
                "totals": {
                    "monthly_budget_minor": budget,
                    "spent_this_month_minor": spent,
                    "utilisation_pct": round(spent / budget * 100, 1) if budget else 0.0,
                    "over_budget_count": sum(1 for item in items if item["budget_status"] == "OVER"),
                    "warning_count": sum(1 for item in items if item["budget_status"] == "WARNING"),
                },
            })
        if request.method == "POST":
            data, error = _data(request)
            if error:
                return error
            department = corp.create_department(request.api_user, organization_id, data)
            return JsonResponse({"department": corp.serialize_department(department)}, status=201)
        return _not_allowed()
    except DomainError as exc:
        return _handle_domain_error(exc)


@api_view
@require_auth
def department_detail_view(request, organization_id, department_id):
    try:
        if request.method == "GET":
            department = corp.get_department(request.api_user, organization_id, department_id)
            return JsonResponse({"department": corp.serialize_department(department)})
        if request.method == "PATCH":
            data, error = _data(request)
            if error:
                return error
            department = corp.update_department(request.api_user, organization_id, department_id, data)
            return JsonResponse({"department": corp.serialize_department(department)})
        if request.method == "DELETE":
            corp.delete_department(request.api_user, organization_id, department_id)
            return JsonResponse({"status": "deleted"})
        return _not_allowed()
    except DomainError as exc:
        return _handle_domain_error(exc)


# ----------------------------------------------------------------------------- approval policies


@api_view
@require_auth
def approval_policies_view(request, organization_id):
    try:
        if request.method == "GET":
            policies = corp.list_policies(request.api_user, organization_id)
            return JsonResponse({"policies": [corp.serialize_policy(p) for p in policies], "default_required_approvals": 1})
        if request.method == "POST":
            data, error = _data(request)
            if error:
                return error
            policy = corp.create_policy(request.api_user, organization_id, data)
            return JsonResponse({"policy": corp.serialize_policy(policy)}, status=201)
        return _not_allowed()
    except DomainError as exc:
        return _handle_domain_error(exc)


@api_view
@require_auth
def approval_policy_detail_view(request, organization_id, policy_id):
    try:
        if request.method == "GET":
            return JsonResponse({"policy": corp.serialize_policy(corp.get_policy(request.api_user, organization_id, policy_id))})
        if request.method == "PATCH":
            data, error = _data(request)
            if error:
                return error
            policy = corp.update_policy(request.api_user, organization_id, policy_id, data)
            return JsonResponse({"policy": corp.serialize_policy(policy)})
        if request.method == "DELETE":
            corp.delete_policy(request.api_user, organization_id, policy_id)
            return JsonResponse({"status": "deleted"})
        return _not_allowed()
    except DomainError as exc:
        return _handle_domain_error(exc)


@api_view
@require_auth
@require_idempotency
def corporate_batch_approve_view(request, batch_id):
    """Replaces the original approve endpoint: records the approval and releases the batch once policy is met."""
    if request.method != "POST":
        return _not_allowed()
    try:
        batch = corp.approve_batch_with_policy(request.api_user, batch_id)
    except Http404:
        return json_error("Batch not found.", status=404)
    except DomainError as exc:
        return _handle_domain_error(exc)
    batch.refresh_from_db()
    state = corp.approval_state(batch)
    return JsonResponse({"batch": {**_serialize_batch(batch), **state}, **state})


@api_view
@require_auth
def approvals_view(request):
    if request.method != "GET":
        return _not_allowed()
    try:
        queue = build_approval_queue(request.api_user, request.GET.get("organization_id"))
    except DomainError as exc:
        return _handle_domain_error(exc)
    return JsonResponse({"approvals": corp.decorate_approval_queue(queue)})


# ----------------------------------------------------------------------------- audit trail


@api_view
@require_auth
def organization_audit_logs_view(request, organization_id):
    if request.method != "GET":
        return _not_allowed()
    try:
        return JsonResponse(corp.org_audit_logs(request.api_user, organization_id, request.GET))
    except DomainError as exc:
        return _handle_domain_error(exc)


# ----------------------------------------------------------------------------- reconciliation


@api_view
@require_auth
def reconciliation_exceptions_view(request):
    if request.method != "GET":
        return _not_allowed()
    try:
        items, counts = corp.list_reconciliation_exceptions(
            request.api_user, request.GET.get("organization_id") or None, request.GET.get("status")
        )
    except DomainError as exc:
        return _handle_domain_error(exc)
    return JsonResponse({"exceptions": [corp.serialize_exception(item) for item in items], "counts": counts})


@api_view
@require_auth
def reconciliation_exception_resolve_view(request, exception_id):
    if request.method != "POST":
        return _not_allowed()
    data, error = _data(request)
    if error:
        return error
    try:
        item = corp.resolve_reconciliation_exception(request.api_user, exception_id, data)
    except DomainError as exc:
        return _handle_domain_error(exc)
    return JsonResponse({"exception": corp.serialize_exception(item)})


# ----------------------------------------------------------------------------- report centre


def _summary_params(request):
    return {key: request.GET.get(key) for key in ("group_by", "direction", "date_from", "date_to", "status")}


@api_view
@require_auth
def report_summary_view(request):
    if request.method != "GET":
        return _not_allowed()
    try:
        summary = corp.build_report_summary(request.api_user, request.GET.get("organization_id") or None, _summary_params(request))
    except DomainError as exc:
        return _handle_domain_error(exc)
    return JsonResponse(summary)


@api_view
@require_auth
def report_summary_csv_view(request):
    if request.method != "GET":
        return _not_allowed()
    organization_id = request.GET.get("organization_id") or None
    try:
        organization = corp.get_organization_for_user(request.api_user, organization_id) if organization_id else None
        summary = corp.build_report_summary(request.api_user, organization_id, _summary_params(request))
    except DomainError as exc:
        return _handle_domain_error(exc)
    file_name = f"quickbills-{summary['direction'].replace('_', '-')}-by-{summary['group_by']}-{summary['date_from']}-to-{summary['date_to']}.csv"
    record_transaction_export(
        request.api_user,
        organization=organization,
        file_name=file_name,
        file_format=ReportExport.FileFormat.CSV,
        filters={k: v for k, v in {**_summary_params(request), "organization_id": organization_id, "report": "summary"}.items() if v},
    )
    response = HttpResponse(corp.summary_csv(summary), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{file_name}"'
    return response


@api_view
@require_auth
def scheduled_reports_view(request):
    try:
        if request.method == "GET":
            queryset, _ = corp.scheduled_reports_queryset(request.api_user, request.GET.get("organization_id") or None)
            return JsonResponse({
                "schedules": [corp.serialize_scheduled_report(r) for r in queryset],
                "report_types": [{"value": v, "label": l} for v, l in corp.ScheduledReport.ReportType.choices],
            })
        if request.method == "POST":
            data, error = _data(request)
            if error:
                return error
            organization_id = data.get("organization_id") or request.GET.get("organization_id") or None
            report = corp.create_scheduled_report(request.api_user, organization_id, data)
            return JsonResponse({"schedule": corp.serialize_scheduled_report(report)}, status=201)
        return _not_allowed()
    except DomainError as exc:
        return _handle_domain_error(exc)


@api_view
@require_auth
def scheduled_report_detail_view(request, report_id):
    try:
        if request.method == "GET":
            return JsonResponse({"schedule": corp.serialize_scheduled_report(corp.get_scheduled_report(request.api_user, report_id))})
        if request.method == "PATCH":
            data, error = _data(request)
            if error:
                return error
            report = corp.update_scheduled_report(request.api_user, report_id, data)
            return JsonResponse({"schedule": corp.serialize_scheduled_report(report)})
        if request.method == "DELETE":
            corp.delete_scheduled_report(request.api_user, report_id)
            return JsonResponse({"status": "deleted"})
        return _not_allowed()
    except DomainError as exc:
        return _handle_domain_error(exc)
