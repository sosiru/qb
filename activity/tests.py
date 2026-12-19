import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import HttpResponse, JsonResponse
from django.test import TestCase, override_settings
from django.urls import include, path

from .capture import MASK
from .models import ActivityLog


def echo(request):
    return JsonResponse({"ok": True, "token": "jwt-value", "user": {"phone_number": "254700000001"}})


def boom(request):
    raise RuntimeError("kaboom")


def pdf(request):
    return HttpResponse(b"%PDF-1.4 binary", content_type="application/pdf")


urlpatterns = [
    path("api/echo/", echo, name="echo"),
    path("api/boom/", boom),
    path("api/pdf/", pdf),
    path("_activity/", include("activity.urls")),
]

TOKEN = "test-activity-token"


@override_settings(ROOT_URLCONF=__name__, ACTIVITY_LOG_API_TOKEN=TOKEN)
class ActivityLogMiddlewareTests(TestCase):
    def test_records_endpoint_ip_params_body_and_response_with_secrets_masked(self):
        self.client.post(
            "/api/echo/?page=2&access_token=abc",
            data=json.dumps({"phone_number": "0700000001", "password": "hunter2", "otp": "12345", "amount": 1500}),
            content_type="application/json",
            HTTP_X_FORWARDED_FOR="41.90.1.2, 10.0.0.1",
            HTTP_AUTHORIZATION="Bearer secret-jwt",
            HTTP_USER_AGENT="pytest",
        )
        log = ActivityLog.objects.get()
        self.assertEqual((log.method, log.path, log.route, log.status_code), ("POST", "/api/echo/", "echo", 200))
        self.assertEqual(log.source_ip, "41.90.1.2")
        self.assertEqual(log.forwarded_for, "41.90.1.2, 10.0.0.1")
        self.assertEqual(log.query_params, {"page": "2", "access_token": MASK})
        body = json.loads(log.request_body)
        self.assertEqual(body["phone_number"], "0700000001")
        self.assertEqual(body["amount"], 1500)
        self.assertEqual((body["password"], body["otp"]), (MASK, MASK))
        self.assertEqual(log.request_headers["Authorization"], f"Bearer {MASK}")
        response = json.loads(log.response_body)
        self.assertEqual(response["token"], MASK)
        self.assertEqual(response["user"]["phone_number"], "254700000001")
        self.assertEqual(log.user_agent, "pytest")
        self.assertGreaterEqual(log.duration_ms, 0)

    def test_records_get_requests_and_returns_request_id_header(self):
        response = self.client.get("/api/echo/?q=rent", HTTP_X_REQUEST_ID="req-123")
        self.assertEqual(response["X-Request-ID"], "req-123")
        log = ActivityLog.objects.get()
        self.assertEqual((log.method, log.request_id, log.query_params), ("GET", "req-123", {"q": "rent"}))

    def test_unhandled_exception_is_recorded_with_traceback(self):
        self.client.raise_request_exception = False
        self.client.get("/api/boom/")
        log = ActivityLog.objects.get()
        self.assertEqual(log.status_code, 500)
        self.assertIn("RuntimeError: kaboom", log.error)

    def test_multipart_uploads_are_summarised_not_stored(self):
        upload = SimpleUploadedFile("batch.csv", b"name,amount\nA,100\n", content_type="text/csv")
        self.client.post("/api/echo/", {"description": "March payroll", "pin": "1234", "file": upload})
        body = json.loads(ActivityLog.objects.get().request_body)
        self.assertEqual(body["fields"], {"description": "March payroll", "pin": MASK})
        self.assertEqual(body["files"]["file"][0]["name"], "batch.csv")

    def test_binary_responses_are_described_not_stored(self):
        self.client.get("/api/pdf/")
        self.assertEqual(ActivityLog.objects.get().response_body, "<application/pdf · 15 bytes>")

    def test_preflight_and_activity_api_calls_are_not_logged(self):
        self.client.options("/api/echo/")
        self.client.get("/_activity/logs/", HTTP_AUTHORIZATION=f"Bearer {TOKEN}")
        self.assertFalse(ActivityLog.objects.exists())

    @override_settings(ACTIVITY_LOG_MAX_BODY=10)
    def test_large_bodies_are_truncated(self):
        self.client.post("/api/echo/", data="x" * 50, content_type="text/plain")
        self.assertIn("[truncated, 40 more characters]", ActivityLog.objects.get().request_body)


@override_settings(ROOT_URLCONF=__name__, ACTIVITY_LOG_API_TOKEN=TOKEN)
class ActivityLogApiTests(TestCase):
    def setUp(self):
        self.client.get("/api/echo/?n=1", REMOTE_ADDR="10.1.1.1")
        self.client.post("/api/echo/", data="{}", content_type="application/json", REMOTE_ADDR="10.2.2.2")
        self.client.raise_request_exception = False
        self.client.get("/api/boom/", REMOTE_ADDR="10.2.2.2")
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}

    def test_requires_a_valid_token(self):
        self.assertEqual(self.client.get("/_activity/logs/").status_code, 401)
        self.assertEqual(self.client.get("/_activity/logs/", HTTP_AUTHORIZATION="Bearer wrong").status_code, 401)
        with self.settings(ACTIVITY_LOG_API_TOKEN=""):
            self.assertEqual(self.client.get("/_activity/logs/", **self.auth).status_code, 503)

    def test_lists_newest_first_with_filters_and_pagination(self):
        data = self.client.get("/_activity/logs/?limit=2", **self.auth).json()
        self.assertEqual([r["path"] for r in data["results"]], ["/api/boom/", "/api/echo/"])
        self.assertTrue(data["has_more"])
        self.assertNotIn("request_body", data["results"][0])

        older = self.client.get(f"/_activity/logs/?before={data['results'][-1]['created_at']}", **self.auth).json()
        self.assertEqual([r["method"] for r in older["results"]], ["GET"])

        self.assertEqual(len(self.client.get("/_activity/logs/?status=5xx", **self.auth).json()["results"]), 1)
        self.assertEqual(len(self.client.get("/_activity/logs/?ip=10.2.2.2", **self.auth).json()["results"]), 2)
        self.assertEqual(len(self.client.get("/_activity/logs/?method=post", **self.auth).json()["results"]), 1)

    def test_detail_includes_bodies(self):
        log_id = ActivityLog.objects.get(method="POST").pk
        data = self.client.get(f"/_activity/logs/{log_id}/", **self.auth).json()
        self.assertEqual(data["request_body"], "{}")
        self.assertIn('"ok": true', data["response_body"])

    def test_stats_summarise_the_window(self):
        data = self.client.get("/_activity/stats/?hours=24", **self.auth).json()
        self.assertEqual(data["totals"]["total"], 3)
        self.assertEqual(data["totals"]["server_errors"], 1)
        self.assertEqual(data["totals"]["unique_ips"], 2)
        self.assertEqual(sum(h["requests"] for h in data["hourly"]), 3)
        self.assertEqual(data["top_ips"][0], {"source_ip": "10.2.2.2", "requests": 2})
