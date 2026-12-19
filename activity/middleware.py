import logging
import time
import traceback
import uuid

from django.conf import settings
from django.utils import timezone

from . import capture

logger = logging.getLogger(__name__)

DEFAULT_EXCLUDED_PREFIXES = ("/_activity/", "/static/", "/media/", "/favicon.ico")


class ActivityLogMiddleware:
    """Records every request — endpoint, source IP, parameters, body, response and timing — as an ActivityLog.

    Sits first in MIDDLEWARE so it sees the final response (including CSRF/CORS rejections).
    Logging never breaks a request: any failure here is logged and swallowed.
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.enabled = getattr(settings, "ACTIVITY_LOG_ENABLED", True)
        self.excluded = tuple(getattr(settings, "ACTIVITY_LOG_EXCLUDED_PREFIXES", DEFAULT_EXCLUDED_PREFIXES))
        self.skipped_methods = {m.upper() for m in getattr(settings, "ACTIVITY_LOG_SKIPPED_METHODS", ("OPTIONS",))}

    def __call__(self, request):
        if not self.enabled or request.method in self.skipped_methods or request.path.startswith(self.excluded):
            return self.get_response(request)

        started = time.monotonic()
        request.activity_request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        body = capture.read_request_body(request)
        response = self.get_response(request)
        duration_ms = round((time.monotonic() - started) * 1000, 2)

        try:
            self._record(request, response, body, duration_ms)
        except Exception:
            logger.exception("activity.record.failed method=%s path=%s", request.method, request.path)
        response.setdefault("X-Request-ID", request.activity_request_id)
        return response

    def process_exception(self, request, exception):
        request.activity_error = "".join(traceback.format_exception(exception))[-20000:]

    def _record(self, request, response, body, duration_ms):
        from .models import ActivityLog

        if body is None:
            body = capture.multipart_body(request)
        response_text, response_size = capture.response_body(response)
        source_ip, forwarded_for = capture.client_ip(request)
        user_id, user_label = capture.actor(request)
        match = getattr(request, "resolver_match", None)

        ActivityLog.objects.create(
            created_at=timezone.now(),
            request_id=request.activity_request_id[:64],
            method=request.method[:10],
            path=request.path[:500],
            route=((match.view_name if match else "") or "")[:200],
            query_params=capture.querydict(request.GET),
            request_headers=capture.headers(request),
            request_content_type=(request.content_type or "")[:120],
            request_body=body,
            status_code=response.status_code,
            response_content_type=response.get("Content-Type", "")[:120],
            response_size=response_size,
            response_body=response_text,
            duration_ms=duration_ms,
            error=getattr(request, "activity_error", ""),
            source_ip=source_ip[:64],
            forwarded_for=forwarded_for[:500],
            user_agent=request.headers.get("User-Agent", "")[:500],
            user_id=user_id[:64],
            user_label=user_label,
        )
