"""
Deployment environment for the Tanzira backends (the shared go-live contract; see docs/go-live.md).

Everything that depends on *where* the app runs is resolved here from environment variables, once,
by `resolve()` — a pure function of a mapping, so it is easy to test:

    ENV        development | stage | production   (aliases: dev/local, staging, prod; unset = development)
    DOMAIN     tanzira.co.ke                         host prefix is "stage-" on stage, "" otherwise

    Service URLs (each can be overridden by its own variable; development keeps the ./dev.sh ports):
      TANZIRA_SITE_URL    https://www.{DOMAIN}
      RENTWAVE_URL        https://{prefix}rentwave.{DOMAIN}
      QUICKBILLS_URL      https://{prefix}quickbills.{DOMAIN}
      HIFADHI_URL         https://{prefix}hifadhi.{DOMAIN}
      RENTWAVE_API_URL    https://{prefix}api-rentwave.{DOMAIN}/api        (APIs live on their own api-* hosts)
      QUICKBILLS_API_URL  https://{prefix}api-quickbills.{DOMAIN}/api/v1
      HIFADHI_API_URL     https://{prefix}api-hifadhi.{DOMAIN}
      PAYMENT_SERVICE_URL https://{prefix}payment.{DOMAIN}
      NOTIFY_SERVICE_URL  https://{prefix}notify.{DOMAIN}
      STORAGE_URL         {HIFADHI_API_URL}

    Resulting map (DOMAIN=tanzira.co.ke):
      production  rentwave / api-rentwave, quickbills / api-quickbills, hifadhi / api-hifadhi, payment, notify, www
      stage       stage-rentwave / stage-api-rentwave, stage-quickbills / stage-api-quickbills,
                  stage-hifadhi / stage-api-hifadhi, stage-payment, stage-notify, www (the Tanzira site has no stage host)

    DEMO_DATA_ENABLED     default on in development/stage; ALWAYS off in production (a "true" is ignored with a warning)
    PRIVATE_NETWORK_ONLY  default on in stage only; PRIVATE_NETWORK_CIDRS lists the allowed networks
    TRUST_PROXY_HEADERS   default on in stage/production (CF-Connecting-IP / X-Forwarded-For / X-Forwarded-Proto)

This module must not import Django at module level: settings.py imports it.
The same file (modulo indentation) lives in mvpm/mvpm/environment.py — keep them in step.
"""
import functools
import ipaddress
import os
import warnings
from dataclasses import dataclass, field
from urllib.parse import urlsplit

DEVELOPMENT = "development"
STAGE = "stage"
PRODUCTION = "production"

ENV_ALIASES = {
    "development": DEVELOPMENT, "dev": DEVELOPMENT, "local": DEVELOPMENT,
    "stage": STAGE, "staging": STAGE,
    "production": PRODUCTION, "prod": PRODUCTION,
}

DEFAULT_DOMAIN = "tanzira.co.ke"
DEFAULT_PRIVATE_NETWORK_CIDRS = (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "::1/128", "fc00::/7",
)
# Paths the cluster probes; never blocked by the private-network filter. Matched with and without a trailing slash.
HEALTH_CHECK_PATHS = ("/health", "/healthz", "/api/health", "/api/v1/health")

# Local ./dev.sh ports. Outbound services stay empty in development so nothing leaves the laptop by default.
LOCAL_URLS = {
    "TANZIRA_SITE_URL": "http://localhost:4000",
    "RENTWAVE_URL": "http://localhost:4002",
    "QUICKBILLS_URL": "http://localhost:4001",
    "HIFADHI_URL": "http://localhost:5000",
    "RENTWAVE_API_URL": "http://localhost:8000/api",
    "QUICKBILLS_API_URL": "http://localhost:8100/api/v1",
    "HIFADHI_API_URL": "",
    "PAYMENT_SERVICE_URL": "",
    "NOTIFY_SERVICE_URL": "",
    "STORAGE_URL": "",
}
URL_KEYS = tuple(LOCAL_URLS)

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


class EnvironmentConfigError(ValueError):
    """A deployment variable has a value we refuse to guess about."""


def normalize_env(value):
    key = (value or "").strip().lower()
    if not key:
        return DEVELOPMENT
    if key not in ENV_ALIASES:
        raise EnvironmentConfigError(
            f"Unknown ENV={value!r}. Use development, stage or production (aliases: dev, local, staging, prod)."
        )
    return ENV_ALIASES[key]


def parse_bool(value, default=False):
    text = (value or "").strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return default


def parse_list(value):
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def clean_url(value):
    return (value or "").strip().rstrip("/")


def origin(url):
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def hostname(url):
    return urlsplit(url or "").hostname or ""


def unique(values):
    seen, out = set(), []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def first_env(environ, *names):
    """Value of the first variable in `names` that is set and non-empty (legacy names go after new ones)."""
    for name in names:
        value = (environ.get(name) or "").strip()
        if value:
            return value
    return ""


@dataclass(frozen=True)
class Environment:
    name: str
    domain: str
    urls: dict
    demo_data_enabled: bool
    private_network_only: bool
    private_network_cidrs: tuple
    trust_proxy_headers: bool
    warnings: tuple = field(default_factory=tuple)

    @property
    def is_development(self):
        return self.name == DEVELOPMENT

    @property
    def is_stage(self):
        return self.name == STAGE

    @property
    def is_production(self):
        return self.name == PRODUCTION

    @property
    def host_prefix(self):
        return "stage-" if self.is_stage else ""

    def __getitem__(self, key):
        return self.urls[key]


def resolve(environ=None):
    environ = os.environ if environ is None else environ
    get = lambda name: (environ.get(name) or "").strip()  # noqa: E731
    name = normalize_env(get("ENV"))
    domain = get("DOMAIN").lower().strip(".") or DEFAULT_DOMAIN
    prefix = "stage-" if name == STAGE else ""
    notes = []

    urls = {}
    def pick(key, derived):
        urls[key] = clean_url(get(key)) or derived

    if name == DEVELOPMENT:
        for key, value in LOCAL_URLS.items():
            pick(key, value)
    else:
        pick("TANZIRA_SITE_URL", f"https://www.{domain}")
        pick("RENTWAVE_URL", f"https://{prefix}rentwave.{domain}")
        pick("QUICKBILLS_URL", f"https://{prefix}quickbills.{domain}")
        pick("HIFADHI_URL", f"https://{prefix}hifadhi.{domain}")
        # Each API has its own Cloudflare host (api-*), separate from the website/app host.
        pick("RENTWAVE_API_URL", f"https://{prefix}api-rentwave.{domain}/api")
        pick("QUICKBILLS_API_URL", f"https://{prefix}api-quickbills.{domain}/api/v1")
        pick("HIFADHI_API_URL", f"https://{prefix}api-hifadhi.{domain}")
        pick("PAYMENT_SERVICE_URL", f"https://{prefix}payment.{domain}")
        pick("NOTIFY_SERVICE_URL", f"https://{prefix}notify.{domain}")
        pick("STORAGE_URL", urls["HIFADHI_API_URL"])

    demo = parse_bool(get("DEMO_DATA_ENABLED"), default=name != PRODUCTION)
    if name == PRODUCTION and demo:
        notes.append("DEMO_DATA_ENABLED is ignored in production: demo data is always disabled there.")
        demo = False

    cidrs = parse_list(get("PRIVATE_NETWORK_CIDRS")) or list(DEFAULT_PRIVATE_NETWORK_CIDRS)
    for cidr in cidrs:
        try:
            ipaddress.ip_network(cidr, strict=False)
        except ValueError as exc:
            raise EnvironmentConfigError(f"PRIVATE_NETWORK_CIDRS has an invalid network {cidr!r}: {exc}") from exc

    return Environment(
        name=name,
        domain=domain,
        urls=urls,
        demo_data_enabled=demo,
        private_network_only=parse_bool(get("PRIVATE_NETWORK_ONLY"), default=name == STAGE),
        private_network_cidrs=tuple(cidrs),
        trust_proxy_headers=parse_bool(get("TRUST_PROXY_HEADERS"), default=name != DEVELOPMENT),
        warnings=tuple(notes),
    )


def canonical_urls(name, domain=DEFAULT_DOMAIN):
    """The official host map for an environment: what resolve() derives when no URL variable overrides it."""
    return dict(resolve({"ENV": name, "DOMAIN": domain}).urls)


def url_overrides(environment):
    """(key, value, canonical) for every service URL that differs from the official map (go_live --check reports them)."""
    if environment.is_development:
        return []
    canonical = canonical_urls(environment.name, environment.domain)
    return [(key, environment.urls[key], canonical[key]) for key in URL_KEYS if environment.urls[key] != canonical[key]]


def security_settings(environment, environ=None):
    """HTTPS / cookie hardening for stage and production (development keeps Django's defaults)."""
    environ = os.environ if environ is None else environ
    values = {
        "SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https") if environment.trust_proxy_headers else None,
        # Cloudflare keeps the original Host, so X-Forwarded-Host is only needed behind a proxy that rewrites it.
        "USE_X_FORWARDED_HOST": environment.trust_proxy_headers and parse_bool(environ.get("USE_X_FORWARDED_HOST"), default=False),
    }
    if environment.is_development:
        return values
    hsts_default = "31536000" if environment.is_production else "0"
    values.update({
        "SESSION_COOKIE_SECURE": True,
        "CSRF_COOKIE_SECURE": True,
        # Cloudflare already redirects http→https at the edge; in-cluster callers and probes use plain http.
        "SECURE_SSL_REDIRECT": parse_bool(environ.get("SECURE_SSL_REDIRECT"), default=False),
        "SECURE_REDIRECT_EXEMPT": [rf"^{path.lstrip('/')}/?$" for path in HEALTH_CHECK_PATHS],
        "SECURE_HSTS_SECONDS": int((environ.get("SECURE_HSTS_SECONDS") or hsts_default).strip()),
        "SECURE_HSTS_INCLUDE_SUBDOMAINS": parse_bool(environ.get("SECURE_HSTS_INCLUDE_SUBDOMAINS"), default=False),
        "SECURE_HSTS_PRELOAD": parse_bool(environ.get("SECURE_HSTS_PRELOAD"), default=False),
        "SECURE_CONTENT_TYPE_NOSNIFF": True,
        "SECURE_REFERRER_POLICY": "same-origin",
        "X_FRAME_OPTIONS": "DENY",
    })
    return values


def emit_warnings(environment):
    for note in environment.warnings:
        warnings.warn(note, RuntimeWarning, stacklevel=2)


# --------------------------------------------------------------------------- demo data gate (needs Django)

def demo_data_allowed():
    """True only when DEMO_DATA_ENABLED is on and we are not in production (checked at call time)."""
    from django.conf import settings

    return bool(getattr(settings, "DEMO_DATA_ENABLED", False)) and getattr(settings, "ENV", DEVELOPMENT) != PRODUCTION


def require_demo_data(what="This command"):
    from django.conf import settings
    from django.core.management.base import CommandError

    if not demo_data_allowed():
        raise CommandError(
            f"{what} writes demo data, which is disabled here "
            f"(ENV={getattr(settings, 'ENV', DEVELOPMENT)}, DEMO_DATA_ENABLED={getattr(settings, 'DEMO_DATA_ENABLED', False)}). "
            "Demo data can never be loaded in production; on development or stage set DEMO_DATA_ENABLED=true."
        )


def demo_data_command(command_class):
    """Class decorator for management commands that write demo data: they refuse unless demo data is allowed."""
    handle = command_class.handle
    command_name = command_class.__module__.rsplit(".", 1)[-1]

    @functools.wraps(handle)
    def guarded_handle(self, *args, **options):
        require_demo_data(f"`manage.py {command_name}`")
        return handle(self, *args, **options)

    command_class.handle = guarded_handle
    return command_class


def dev_otp_allowed():
    """Echo one-time codes in API responses/logs (`dev_otp`) only in DEBUG and never in production."""
    from django.conf import settings

    return bool(settings.DEBUG) and getattr(settings, "ENV", DEVELOPMENT) != PRODUCTION


FIXED_OTP_CODE = "00000"


def fixed_otp_code():
    """Every login/reset code is FIXED_OTP_CODE on localhost (development) and stage, so testers never wait for an SMS.

    Production always generates random codes; this can never be switched on there.
    """
    from django.conf import settings

    return FIXED_OTP_CODE if getattr(settings, "ENV", DEVELOPMENT) in (DEVELOPMENT, STAGE) else None


def simulated_payments_allowed():
    """Client-requested payment simulation (`simulate`, `simulate_collection`) is never honoured in production."""
    from django.conf import settings

    return getattr(settings, "ENV", DEVELOPMENT) != PRODUCTION
