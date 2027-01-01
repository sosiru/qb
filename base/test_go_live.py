"""Go-live configuration: environment resolution, settings per ENV, private-network filter, demo gating, go_live."""
import json
import os
import subprocess
import sys
import tempfile
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from qb import environment as deployment
from qb.private_network import PrivateNetworkMiddleware, client_ip, ip_allowed, is_exempt

BASE_DIR = Path(settings.BASE_DIR)


class ResolveEnvironmentTests(SimpleTestCase):
    def test_development_is_the_default_and_keeps_local_ports(self):
        env = deployment.resolve({})
        self.assertEqual(env.name, "development")
        self.assertEqual(env["QUICKBILLS_URL"], "http://localhost:4001")
        self.assertEqual(env["RENTWAVE_URL"], "http://localhost:4002")
        self.assertEqual(env["QUICKBILLS_API_URL"], "http://localhost:8100/api/v1")
        self.assertEqual(env["PAYMENT_SERVICE_URL"], "")
        self.assertTrue(env.demo_data_enabled)
        self.assertFalse(env.private_network_only)
        self.assertFalse(env.trust_proxy_headers)

    def test_stage_uses_prefixed_hosts_and_private_network(self):
        env = deployment.resolve({"ENV": "staging"})
        self.assertEqual(env.name, "stage")
        self.assertEqual(env["QUICKBILLS_URL"], "https://stage-quickbills.tanzira.co.ke")
        self.assertEqual(env["QUICKBILLS_API_URL"], "https://stage-quickbills.tanzira.co.ke/api/v1")
        self.assertEqual(env["RENTWAVE_API_URL"], "https://stage-rentwave.tanzira.co.ke/api")
        self.assertEqual(env["PAYMENT_SERVICE_URL"], "https://stage-payment.tanzira.co.ke")
        self.assertEqual(env["NOTIFY_SERVICE_URL"], "https://stage-notify.tanzira.co.ke")
        self.assertEqual(env["STORAGE_URL"], "https://stage-hifadhi.tanzira.co.ke")
        self.assertEqual(env["TANZIRA_SITE_URL"], "https://www.tanzira.co.ke")
        self.assertTrue(env.private_network_only)
        self.assertTrue(env.trust_proxy_headers)
        self.assertTrue(env.demo_data_enabled)

    def test_production_hosts(self):
        env = deployment.resolve({"ENV": "prod"})
        self.assertEqual(env.name, "production")
        self.assertEqual(env["QUICKBILLS_URL"], "https://quickbills.tanzira.co.ke")
        self.assertEqual(env["PAYMENT_SERVICE_URL"], "https://payment.tanzira.co.ke")
        self.assertFalse(env.private_network_only)
        self.assertTrue(env.trust_proxy_headers)

    def test_aliases(self):
        for value, expected in [("dev", "development"), ("LOCAL", "development"), (" Staging ", "stage"),
                                ("prod", "production"), ("production", "production")]:
            self.assertEqual(deployment.normalize_env(value), expected)
        with self.assertRaises(deployment.EnvironmentConfigError):
            deployment.normalize_env("uat")

    def test_domain_and_per_variable_overrides(self):
        env = deployment.resolve({
            "ENV": "production", "DOMAIN": "example.org",
            "QUICKBILLS_URL": "https://app.example.org/", "PAYMENT_SERVICE_URL": "https://pay.internal:9000",
        })
        self.assertEqual(env["QUICKBILLS_URL"], "https://app.example.org")
        self.assertEqual(env["QUICKBILLS_API_URL"], "https://app.example.org/api/v1")  # follows the override
        self.assertEqual(env["RENTWAVE_URL"], "https://rentwave.example.org")
        self.assertEqual(env["PAYMENT_SERVICE_URL"], "https://pay.internal:9000")

    def test_demo_data_is_hard_off_in_production(self):
        env = deployment.resolve({"ENV": "production", "DEMO_DATA_ENABLED": "true"})
        self.assertFalse(env.demo_data_enabled)
        self.assertTrue(env.warnings)
        self.assertFalse(deployment.resolve({"ENV": "stage", "DEMO_DATA_ENABLED": "0"}).demo_data_enabled)

    def test_private_network_switches(self):
        env = deployment.resolve({"ENV": "stage", "PRIVATE_NETWORK_ONLY": "false", "PRIVATE_NETWORK_CIDRS": "10.1.0.0/16, 203.0.113.7/32"})
        self.assertFalse(env.private_network_only)
        self.assertEqual(env.private_network_cidrs, ("10.1.0.0/16", "203.0.113.7/32"))
        with self.assertRaises(deployment.EnvironmentConfigError):
            deployment.resolve({"PRIVATE_NETWORK_CIDRS": "not-a-network"})
        self.assertFalse(deployment.resolve({"ENV": "production", "TRUST_PROXY_HEADERS": "0"}).trust_proxy_headers)


PREFIXES = ("DJANGO_", "ENV", "DOMAIN", "PAYMENT_", "PESAWAY_", "NOTIFY", "CORS_", "CSRF_", "FRONTEND_", "DEMO_", "PRIVATE_",
            "TRUST_", "EXTRA_", "QUICKBILLS_", "RENTWAVE_", "TANZIRA_", "STORAGE_", "SECURE_")


def load_settings(**env):
    """Import qb.settings in a clean interpreter with the given environment and return key values."""
    names = ["ENV", "DEBUG", "ALLOWED_HOSTS", "CSRF_TRUSTED_ORIGINS", "CORS_ALLOWED_ORIGINS", "CORS_ALLOWED_ORIGIN_REGEXES",
             "CORS_ALLOW_ALL_ORIGINS", "FRONTEND_BASE_URL", "PAYMENT_MICROSERVICE_URL", "PAYMENT_MICROSERVICE_SANDBOX",
             "PAYMENT_CALLBACK_URL", "NOTIFY_URL", "DEMO_DATA_ENABLED", "PRIVATE_NETWORK_ONLY", "TRUST_PROXY_HEADERS",
             "SECURE_PROXY_SSL_HEADER", "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE", "SECURE_HSTS_SECONDS", "MIDDLEWARE"]
    code = (
        "import json, warnings; warnings.simplefilter('ignore');"
        "import qb.settings as s;"
        f"print(json.dumps({{n: getattr(s, n, None) for n in {names!r}}}))"
    )
    clean = {k: v for k, v in os.environ.items() if not k.startswith(PREFIXES)}
    clean.update(env)
    out = subprocess.run([sys.executable, "-c", code], cwd=BASE_DIR, env=clean, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout.strip().splitlines()[-1])


class SettingsPerEnvironmentTests(SimpleTestCase):
    def test_development_settings_are_unchanged(self):
        s = load_settings()
        self.assertEqual(s["ENV"], "development")
        self.assertTrue(s["DEBUG"])
        self.assertEqual(s["ALLOWED_HOSTS"], ["*"])
        self.assertIn("http://localhost:4200", s["CORS_ALLOWED_ORIGINS"])
        self.assertIn("http://localhost:4200", s["CSRF_TRUSTED_ORIGINS"])
        self.assertEqual(s["PAYMENT_MICROSERVICE_URL"], "")
        self.assertEqual(s["NOTIFY_URL"], "")
        self.assertFalse(s["SESSION_COOKIE_SECURE"])
        self.assertEqual(s["MIDDLEWARE"][0], "qb.private_network.PrivateNetworkMiddleware")

    def test_production_settings(self):
        s = load_settings(ENV="production", DJANGO_SECRET_KEY="x", DJANGO_DEBUG="1", DEMO_DATA_ENABLED="1",
                          PAYMENT_MICROSERVICE_SANDBOX="1", CORS_ALLOW_ALL_ORIGINS="1")
        self.assertFalse(s["DEBUG"])
        self.assertFalse(s["DEMO_DATA_ENABLED"])
        self.assertFalse(s["PAYMENT_MICROSERVICE_SANDBOX"])
        self.assertFalse(s["CORS_ALLOW_ALL_ORIGINS"])
        self.assertIn("quickbills.tanzira.co.ke", s["ALLOWED_HOSTS"])
        self.assertNotIn("*", s["ALLOWED_HOSTS"])
        self.assertEqual(s["CORS_ALLOWED_ORIGINS"], ["https://quickbills.tanzira.co.ke"])
        self.assertEqual(s["CORS_ALLOWED_ORIGIN_REGEXES"], [])
        self.assertEqual(s["CSRF_TRUSTED_ORIGINS"], ["https://quickbills.tanzira.co.ke"])
        self.assertEqual(s["FRONTEND_BASE_URL"], "https://quickbills.tanzira.co.ke")
        self.assertEqual(s["PAYMENT_MICROSERVICE_URL"], "https://payment.tanzira.co.ke")
        self.assertEqual(s["PAYMENT_CALLBACK_URL"], "https://quickbills.tanzira.co.ke/api/v1/payments/webhook/")
        self.assertEqual(s["NOTIFY_URL"], "https://notify.tanzira.co.ke/api/core/send-notification/")
        self.assertTrue(s["SESSION_COOKIE_SECURE"] and s["CSRF_COOKIE_SECURE"])
        self.assertEqual(s["SECURE_PROXY_SSL_HEADER"], ["HTTP_X_FORWARDED_PROTO", "https"])
        self.assertEqual(s["SECURE_HSTS_SECONDS"], 31536000)
        self.assertFalse(s["PRIVATE_NETWORK_ONLY"])

    def test_stage_settings_and_legacy_names(self):
        s = load_settings(ENV="stage", DJANGO_SECRET_KEY="x", PESAWAY_BASE_URL="https://legacy-pay.example",
                          NOTIFY="https://legacy-notify.example/send/", FRONTEND_BASE_URL="https://legacy-app.example",
                          EXTRA_ALLOWED_HOSTS="qb-api.internal")
        self.assertFalse(s["DEBUG"])
        self.assertTrue(s["PRIVATE_NETWORK_ONLY"])
        self.assertTrue(s["DEMO_DATA_ENABLED"])
        self.assertIn("stage-quickbills.tanzira.co.ke", s["ALLOWED_HOSTS"])
        self.assertIn("qb-api.internal", s["ALLOWED_HOSTS"])
        self.assertEqual(s["PAYMENT_MICROSERVICE_URL"], "https://legacy-pay.example")
        self.assertEqual(s["NOTIFY_URL"], "https://legacy-notify.example/send/")
        self.assertEqual(s["FRONTEND_BASE_URL"], "https://legacy-app.example")
        self.assertIn("https://legacy-app.example", s["CORS_ALLOWED_ORIGINS"])
        self.assertIn("https://stage-quickbills.tanzira.co.ke", s["CORS_ALLOWED_ORIGINS"])
        self.assertEqual(s["SECURE_HSTS_SECONDS"], 0)

    def test_explicit_lists_still_win(self):
        s = load_settings(ENV="production", DJANGO_SECRET_KEY="x", DJANGO_ALLOWED_HOSTS="a.example,b.example",
                          CORS_ALLOWED_ORIGINS="https://a.example", CSRF_TRUSTED_ORIGINS="https://a.example")
        self.assertEqual(s["ALLOWED_HOSTS"], ["a.example", "b.example"])
        self.assertEqual(s["CORS_ALLOWED_ORIGINS"], ["https://a.example"])
        self.assertEqual(s["CSRF_TRUSTED_ORIGINS"], ["https://a.example"])

    def test_production_requires_a_secret_key(self):
        with self.assertRaises(AssertionError) as ctx:
            load_settings(ENV="production")
        self.assertIn("DJANGO_SECRET_KEY", str(ctx.exception))


@override_settings(PRIVATE_NETWORK_ONLY=True, ENV="stage", TRUST_PROXY_HEADERS=True,
                   PRIVATE_NETWORK_CIDRS=list(deployment.DEFAULT_PRIVATE_NETWORK_CIDRS))
class PrivateNetworkMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = PrivateNetworkMiddleware(lambda request: HttpResponse("ok"))

    def call(self, path="/api/v1/me/", **meta):
        return self.middleware(self.factory.get(path, **meta))

    def test_private_addresses_pass(self):
        for ip in ["10.2.3.4", "192.168.1.10", "172.20.0.5", "127.0.0.1", "100.96.0.12", "::1"]:
            self.assertEqual(self.call(REMOTE_ADDR=ip).status_code, 200, ip)

    def test_public_address_is_blocked_with_plain_text(self):
        response = self.call(REMOTE_ADDR="203.0.113.9")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(response["Content-Type"].startswith("text/plain"))
        self.assertEqual(response.content.decode(), "This staging environment is only available on the private network.")

    def test_health_checks_are_exempt(self):
        for path in ["/api/v1/health/", "/health/", "/healthz", "/api/health"]:
            self.assertEqual(self.call(path, REMOTE_ADDR="203.0.113.9").status_code, 200, path)

    def test_cloudflare_header_is_trusted_first(self):
        # Cloudflare connects from a public edge IP but reports a private (WARP/VPN) client.
        self.assertEqual(self.call(REMOTE_ADDR="10.0.0.1", HTTP_CF_CONNECTING_IP="203.0.113.9").status_code, 403)
        self.assertEqual(self.call(REMOTE_ADDR="198.51.100.1", HTTP_CF_CONNECTING_IP="100.96.0.4").status_code, 200)
        self.assertEqual(self.call(REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="203.0.113.9, 10.0.0.1").status_code, 403)

    @override_settings(TRUST_PROXY_HEADERS=False)
    def test_headers_ignored_when_not_trusted(self):
        self.assertEqual(self.call(REMOTE_ADDR="203.0.113.9", HTTP_CF_CONNECTING_IP="10.0.0.5").status_code, 403)
        self.assertEqual(self.call(REMOTE_ADDR="10.0.0.1", HTTP_CF_CONNECTING_IP="203.0.113.9").status_code, 200)

    @override_settings(PRIVATE_NETWORK_ONLY=False)
    def test_disabled_lets_everything_through(self):
        self.assertEqual(self.call(REMOTE_ADDR="203.0.113.9").status_code, 200)

    def test_helpers(self):
        self.assertEqual(client_ip({"REMOTE_ADDR": "1.2.3.4", "HTTP_X_FORWARDED_FOR": "5.6.7.8"}, False), "1.2.3.4")
        self.assertFalse(ip_allowed("garbage", ["10.0.0.0/8"]))
        self.assertTrue(ip_allowed("::ffff:10.1.2.3", ["10.0.0.0/8"]))
        self.assertTrue(is_exempt("/api/v1/health/"))
        self.assertFalse(is_exempt("/api/v1/healthy/"))



@override_settings(PRIVATE_NETWORK_ONLY=True, ENV="stage", TRUST_PROXY_HEADERS=True,
                   PRIVATE_NETWORK_CIDRS=list(deployment.DEFAULT_PRIVATE_NETWORK_CIDRS))
class PrivateNetworkFullStackTests(TestCase):
    def test_health_reaches_the_view_and_other_paths_are_refused(self):
        health = self.client.get("/api/v1/health/", REMOTE_ADDR="203.0.113.9")
        self.assertNotEqual(health.status_code, 403)  # the view answers (it may itself require auth)
        blocked = self.client.get("/api/v1/auth/login/", REMOTE_ADDR="203.0.113.9")
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(self.client.get("/api/v1/health/", REMOTE_ADDR="10.0.0.4").status_code, health.status_code)
        self.assertEqual(self.client.get("/healthz", REMOTE_ADDR="203.0.113.9").status_code, 200)


class DemoGateTests(TestCase):
    @override_settings(ENV="production", DEMO_DATA_ENABLED=True)
    def test_demo_commands_refuse_in_production(self):
        for command in ["seed_demo_data", "load_demo_fixtures", "export_demo_fixtures"]:
            with self.assertRaises(CommandError, msg=command) as ctx:
                call_command(command, stdout=StringIO())
            self.assertIn("demo data", str(ctx.exception))

    @override_settings(ENV="stage", DEMO_DATA_ENABLED=False)
    def test_demo_commands_refuse_when_disabled(self):
        with self.assertRaises(CommandError):
            call_command("seed_demo_data", stdout=StringIO())

    @override_settings(ENV="production", DEBUG=True)
    def test_dev_otp_and_simulation_never_in_production(self):
        from base.services import should_simulate_payment_collection, should_simulate_wallet_topup

        self.assertFalse(deployment.dev_otp_allowed())
        self.assertFalse(should_simulate_wallet_topup({"simulate": True}))
        self.assertFalse(should_simulate_payment_collection("STK", {"simulate_collection": True}))

    @override_settings(ENV="development", DEBUG=True)
    def test_dev_otp_still_works_locally(self):
        self.assertTrue(deployment.dev_otp_allowed())


class GoLiveCommandTests(TestCase):
    def counts(self):
        from django.apps import apps

        return {m._meta.label: m.objects.count() for m in apps.get_models() if m._meta.app_label in {"base", "ledger", "notifications", "eusers"}}

    def run_go_live(self, *args, **env):
        out = StringIO()
        with patch.dict(os.environ, env):
            call_command("go_live", *args, stdout=out)
        return out.getvalue()

    def test_idempotent_and_creates_no_demo_rows(self):
        from base.models import Organization, Payee, PaymentBatch
        from eusers.models import User

        self.run_go_live()
        first = self.counts()
        self.run_go_live()
        self.assertEqual(first, self.counts())
        self.assertGreater(first["base.ExpenseCategory"], 0)
        self.assertGreater(first["notifications.NotificationTemplate"], 0)
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(Organization.objects.count(), 0)
        self.assertEqual(Payee.objects.count(), 0)
        self.assertEqual(PaymentBatch.objects.count(), 0)

    def test_superadmin_from_env_once(self):
        from eusers.models import User

        env = {"SUPERADMIN_PHONE": "0712345678", "SUPERADMIN_PASSWORD": "S3cure-pass!word", "SUPERADMIN_EMAIL": "ops@tanzira.co.ke"}
        output = self.run_go_live(**env) + self.run_go_live(**env)
        user = User.objects.get()
        self.assertEqual(user.account_type, User.AccountType.SUPERADMIN)
        self.assertTrue(user.is_superuser and user.check_password("S3cure-pass!word"))
        self.assertNotIn("S3cure-pass!word", output)

    def test_check_writes_nothing(self):
        from base.models import ExpenseCategory

        before = ExpenseCategory.objects.count()
        ExpenseCategory.objects.all().delete()
        self.run_go_live("--check")
        self.assertEqual(ExpenseCategory.objects.count(), 0)
        self.assertGreaterEqual(before, 0)

    @override_settings(ENV="production")
    def test_with_demo_refused_in_production_and_check_reports_missing(self):
        with self.assertRaises(CommandError):
            self.run_go_live("--with-demo")
        # Simulate invalid production configuration regardless of the test database.
        with patch.dict(settings.DATABASES["default"], ENGINE="django.db.backends.sqlite3"):
            with self.assertRaises(CommandError) as ctx:
                self.run_go_live("--check")
        self.assertIn("DB_ENGINE", str(ctx.exception))


class HostedBrowserTests(SimpleTestCase):
    def test_production_login_preflight(self):
        origin = "https://quickbills.tanzira.co.ke"
        host = "api-quickbills.tanzira.co.ke"
        conf = load_settings(ENV="production", DJANGO_SECRET_KEY="test", QUICKBILLS_URL=origin,
                             QUICKBILLS_API_URL=f"https://{host}/api/v1")
        headers = {"authorization", "content-type", "idempotency-key", "x-idempotency-key", "x-view-as",
                   "x-request-id", "cache-control", "pragma"}
        with self.settings(ALLOWED_HOSTS=conf["ALLOWED_HOSTS"], CORS_ALLOWED_ORIGINS=conf["CORS_ALLOWED_ORIGINS"],
                           CORS_ALLOWED_ORIGIN_REGEXES=[], CORS_ALLOW_ALL_ORIGINS=False):
            def preflight(site):
                return self.client.options("/api/v1/auth/login/", secure=True, HTTP_HOST=host,
                                           HTTP_ORIGIN=site, HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                                           HTTP_ACCESS_CONTROL_REQUEST_HEADERS=", ".join(headers))

            response = preflight(origin)
            self.assertEqual(response["Access-Control-Allow-Origin"], origin)
            self.assertTrue(headers <= set(response["Access-Control-Allow-Headers"].lower().split(", ")))
            self.assertNotIn("Access-Control-Allow-Origin", preflight("https://unrelated.example"))

    @override_settings(ACTIVITY_LOG_ENABLED=False, CORS_ALLOW_ALL_ORIGINS=False, CORS_ALLOWED_ORIGIN_REGEXES=[])
    def test_browser_can_read_api_errors_from_configured_origins_only(self):
        origin = "https://quickbills.tanzira.co.ke"
        extra = "https://extra.example"
        conf = load_settings(ENV="production", DJANGO_SECRET_KEY="test", QUICKBILLS_URL=origin,
                             EXTRA_CORS_ALLOWED_ORIGINS=extra)
        with self.settings(CORS_ALLOWED_ORIGINS=conf["CORS_ALLOWED_ORIGINS"]):
            for site in (origin, extra):
                response = self.client.get("/api/v1/missing-route/", HTTP_ORIGIN=site)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response["Access-Control-Allow-Origin"], site)
                exposed = set(response["Access-Control-Expose-Headers"].lower().split(", "))
                self.assertTrue({"content-disposition", "x-request-id", "retry-after"} <= exposed)
            denied = self.client.get("/api/v1/missing-route/", HTTP_ORIGIN="https://unrelated.example")
            self.assertNotIn("Access-Control-Allow-Origin", denied)
