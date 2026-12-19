import uuid

from django.db import models
from django.utils import timezone


class ActivityLog(models.Model):
    """One HTTP request handled by this service: who called which endpoint, with what, and what came back.

    Written by activity.middleware.ActivityLogMiddleware for every request. Secrets in
    headers and bodies are masked before they are stored (see activity.capture).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    request_id = models.CharField(max_length=64, blank=True, db_index=True)

    method = models.CharField(max_length=10, db_index=True)
    path = models.CharField(max_length=500, db_index=True)
    route = models.CharField(max_length=200, blank=True, help_text="URL pattern name that handled the request.")
    query_params = models.JSONField(default=dict, blank=True)
    request_headers = models.JSONField(default=dict, blank=True)
    request_content_type = models.CharField(max_length=120, blank=True)
    request_body = models.TextField(blank=True)

    status_code = models.PositiveSmallIntegerField(null=True, db_index=True)
    response_content_type = models.CharField(max_length=120, blank=True)
    response_size = models.PositiveIntegerField(null=True)
    response_body = models.TextField(blank=True)
    duration_ms = models.FloatField(default=0)
    error = models.TextField(blank=True, help_text="Traceback of an unhandled exception, if any.")

    source_ip = models.CharField(max_length=64, blank=True, db_index=True)
    forwarded_for = models.CharField(max_length=500, blank=True)
    user_agent = models.CharField(max_length=500, blank=True)
    user_id = models.CharField(max_length=64, blank=True, db_index=True)
    user_label = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["-created_at", "status_code"], name="activity_recent_status_idx")]

    def __str__(self):
        return f"{self.method} {self.path} → {self.status_code}"
