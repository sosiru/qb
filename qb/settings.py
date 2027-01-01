import os
import warnings
from pathlib import Path
from urllib.parse import urlsplit

from corsheaders.defaults import default_headers, default_methods
from django.core.exceptions import ImproperlyConfigured

from qb import environment as deployment


BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path):
    if not path.exists():
        return

    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key.startswith("export "):
            key = key[7:].strip()
        os.environ.setdefault(key, value)


_load_dotenv(BASE_DIR / ".env")


def _env_bool(name, default=False):
    return os.environ.get(name, "1" if default else "0").lower() in {"1", "true", "yes", "on"}


def _env_list(name, default_values):
    raw_value = os.environ.get(name)
    if raw_value is None:
        return list(default_values)
    return [value.strip() for value in raw_value.split(",") if value.strip()]


def _origin_from_url(url):
    parsed = urlsplit(url or "")
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


# --------------------------------------------------------------------------- deployment environment
# ENV / DOMAIN / service URLs / demo + private-network switches: see qb/environment.py and docs/go-live.md.
_deployment = deployment.resolve()
deployment.emit_warnings(_deployment)

ENV = _deployment.name
DOMAIN = _deployment.domain
IS_PRODUCTION = _deployment.is_production
TANZIRA_SITE_URL = _deployment["TANZIRA_SITE_URL"]
RENTWAVE_URL = _deployment["RENTWAVE_URL"]
QUICKBILLS_URL = _deployment["QUICKBILLS_URL"]
RENTWAVE_API_URL = _deployment["RENTWAVE_API_URL"]
QUICKBILLS_API_URL = _deployment["QUICKBILLS_API_URL"]
EMAIL_LOGO_URL = deployment.origin(QUICKBILLS_API_URL) + "/static/notifications/quickbills-logo-email.png"
PAYMENT_SERVICE_URL = _deployment["PAYMENT_SERVICE_URL"]
NOTIFY_SERVICE_URL = _deployment["NOTIFY_SERVICE_URL"]
STORAGE_URL = _deployment["STORAGE_URL"]
DEMO_DATA_ENABLED = _deployment.demo_data_enabled
PRIVATE_NETWORK_ONLY = _deployment.private_network_only
PRIVATE_NETWORK_CIDRS = list(_deployment.private_network_cidrs)
PRIVATE_NETWORK_EXEMPT_PATHS = list(deployment.HEALTH_CHECK_PATHS)
TRUST_PROXY_HEADERS = _deployment.trust_proxy_headers

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or ("dev-only-secret-key" if ENV == deployment.DEVELOPMENT else "")
if not SECRET_KEY:
    raise ImproperlyConfigured(f"DJANGO_SECRET_KEY must be set when ENV={ENV}.")
JWT_SESSION_SECRET = os.environ.get("JWT_SESSION_SECRET", SECRET_KEY)
ACCESS_TOKEN_IDLE_TIMEOUT_SECONDS = int(os.environ.get("ACCESS_TOKEN_IDLE_TIMEOUT_SECONDS", "300"))
ACCESS_TOKEN_ABSOLUTE_TIMEOUT_SECONDS = int(os.environ.get("ACCESS_TOKEN_ABSOLUTE_TIMEOUT_SECONDS", str(30 * 24 * 60 * 60)))
if ENV == deployment.DEVELOPMENT:
    DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
else:
    # DEBUG is never on in stage/production, whatever DJANGO_DEBUG says.
    if _env_bool("DJANGO_DEBUG", False):
        warnings.warn(f"DJANGO_DEBUG is ignored when ENV={ENV}: DEBUG is always off there.", RuntimeWarning)
    DEBUG = False
# The QuickBills app (links in emails/SMS). Legacy FRONTEND_BASE_URL wins when set.
FRONTEND_BASE_URL = deployment.first_env(os.environ, "FRONTEND_BASE_URL") or QUICKBILLS_URL
if ENV == deployment.DEVELOPMENT:
    _default_hosts = ["*"]
else:
    _default_hosts = deployment.unique(
        [deployment.hostname(QUICKBILLS_URL), deployment.hostname(QUICKBILLS_API_URL), "localhost", "127.0.0.1"]
        + _env_list("EXTRA_ALLOWED_HOSTS", [])
    )
CSRF_ALLOWED_HOSTS = _env_list("CSRF_ALLOWED_HOSTS", _default_hosts)
ALLOWED_HOSTS = _env_list("DJANGO_ALLOWED_HOSTS", CSRF_ALLOWED_HOSTS)
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "daphne",
    "django.contrib.staticfiles",
    "corsheaders",
    "channels",
    "base.apps.BaseConfig",
    "eusers",
    "api",
    "notifications",
    "audit.apps.AuditConfig",
    "reports",
    "ledger.apps.LedgerConfig",
    "activity.apps.ActivityConfig",
    "corporate.apps.CorporateConfig",
]

MIDDLEWARE = [
    # First: refused private-network requests never reach the activity log or the database (see qb/private_network.py).
    "qb.private_network.PrivateNetworkMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "activity.middleware.ActivityLogMiddleware",
    'whitenoise.middleware.WhiteNoiseMiddleware',
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "qb.middleware.RequestLogMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Browsers call this API from the QuickBills app only (the Tanzira site reads /_activity/ server-side).
if ENV == deployment.DEVELOPMENT:
    DEFAULT_CORS_ALLOWED_ORIGINS = [
        "http://localhost:4200",
        "http://127.0.0.1:4200",
        "https://qb-ui.lipasync.com",
        "https://qb.lipasync.com",
    ]
    DEFAULT_CORS_ALLOWED_ORIGIN_REGEXES = [
        r"^https://[-a-zA-Z0-9]+\.ngrok-free\.dev$",
        r"^https://[-a-zA-Z0-9]+\.lipasync\.com$",
    ]
else:
    DEFAULT_CORS_ALLOWED_ORIGINS = [_origin_from_url(QUICKBILLS_URL)] + _env_list("EXTRA_CORS_ALLOWED_ORIGINS", [])
    DEFAULT_CORS_ALLOWED_ORIGIN_REGEXES = []
for _origin in (_origin_from_url(FRONTEND_BASE_URL), _origin_from_url(QUICKBILLS_URL)):
    if _origin and _origin not in DEFAULT_CORS_ALLOWED_ORIGINS:
        DEFAULT_CORS_ALLOWED_ORIGINS.append(_origin)

CORS_ALLOW_ALL_ORIGINS = _env_bool("CORS_ALLOW_ALL_ORIGINS", False)
if CORS_ALLOW_ALL_ORIGINS and ENV != deployment.DEVELOPMENT:
    warnings.warn("CORS_ALLOW_ALL_ORIGINS is ignored outside development; list origins in CORS_ALLOWED_ORIGINS.", RuntimeWarning)
    CORS_ALLOW_ALL_ORIGINS = False
CORS_ALLOWED_ORIGINS = _env_list(
    "CORS_ALLOWED_ORIGINS",
    DEFAULT_CORS_ALLOWED_ORIGINS,
)
CORS_ALLOWED_ORIGIN_REGEXES = _env_list(
    "CORS_ALLOWED_ORIGIN_REGEXES",
    DEFAULT_CORS_ALLOWED_ORIGIN_REGEXES,
)
CORS_ALLOW_CREDENTIALS = _env_bool("CORS_ALLOW_CREDENTIALS", True)
CORS_ALLOW_METHODS = list(default_methods)
CORS_ALLOW_HEADERS = list(default_headers) + [
    "cache-control",
    "pragma",
    "x-request-id",
    "idempotency-key",
    "x-idempotency-key",
    "x-view-as",
    "x-api-key",
    "x-view-as",
    "ngrok-skip-browser-warning",
]
CORS_PREFLIGHT_MAX_AGE = int(os.environ.get("CORS_PREFLIGHT_MAX_AGE", "86400"))
CORS_EXPOSE_HEADERS = [
    "content-disposition",
    "x-request-id",
    "retry-after",
]

if ENV == deployment.DEVELOPMENT:
    DEFAULT_CSRF_TRUSTED_ORIGINS = [
        "http://localhost:4200",
        "http://127.0.0.1:4200",
        "https://*.ngrok-free.dev",
        "https://utilities.rentwaveafrica.co.ke",
        "https://stage-utilities.rentwaveafrica.co.ke",
        "https://api.rentwaveafrica.co.ke",
        "https://stage-api.rentwaveafrica.co.ke",
        "https://rentwaveafrica.co.ke",
        "https://www.rentwaveafrica.co.ke",
        "https://stage.rentwaveafrica.co.ke",
        "https://qb.lipasync.com",
        "https://qb-ui.lipasync.com",
        "https://*.lipasync.com",
    ]
else:
    DEFAULT_CSRF_TRUSTED_ORIGINS = deployment.unique(
        [_origin_from_url(QUICKBILLS_URL), _origin_from_url(QUICKBILLS_API_URL), _origin_from_url(FRONTEND_BASE_URL)]
        + _env_list("EXTRA_CSRF_TRUSTED_ORIGINS", [])
    )
CSRF_TRUSTED_ORIGINS = _env_list("CSRF_TRUSTED_ORIGINS", DEFAULT_CSRF_TRUSTED_ORIGINS)
ROOT_URLCONF = "qb.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "qb.wsgi.application"
ASGI_APPLICATION = "qb.asgi.application"

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels.layers.InMemoryChannelLayer",
    },
}

# System-wide activity log (activity app): every request with source IP, parameters and response.
# The Tanzira activity console reads it through /_activity/ using ACTIVITY_LOG_API_TOKEN.
ACTIVITY_LOG_ENABLED = _env_bool("ACTIVITY_LOG_ENABLED", True)
ACTIVITY_LOG_SERVICE = "quickbills"
ACTIVITY_LOG_API_TOKEN = os.environ.get("ACTIVITY_LOG_API_TOKEN", "")
ACTIVITY_LOG_MAX_BODY = int(os.environ.get("ACTIVITY_LOG_MAX_BODY", 64 * 1024))
ACTIVITY_LOG_RETENTION_DAYS = int(os.environ.get("ACTIVITY_LOG_RETENTION_DAYS", 90))
ACTIVITY_LOG_TRUST_FORWARDED = _env_bool("ACTIVITY_LOG_TRUST_FORWARDED", True)
ACTIVITY_LOG_EXCLUDED_PREFIXES = ("/_activity/", "/static/", "/media/", "/favicon.ico", "/healthz")

# Persistent connections for PostgreSQL: reuse a connection for up to CONN_MAX_AGE seconds instead of reconnecting
# on every request (production runs gunicorn WSGI gthread workers, where this is safe); health checks drop dead ones.
# SQLite (local dev/tests) keeps Django's default of closing after each request.
_DB_ENGINE = os.environ.get("DB_ENGINE", "django.db.backends.sqlite3")
CONN_MAX_AGE = int(os.environ.get("DB_CONN_MAX_AGE", "60")) if "sqlite" not in _DB_ENGINE else 0
CONN_HEALTH_CHECKS = "sqlite" not in _DB_ENGINE

DATABASES = {
    "default": {
        "ENGINE": _DB_ENGINE,
        "CONN_MAX_AGE": CONN_MAX_AGE,
        "CONN_HEALTH_CHECKS": CONN_HEALTH_CHECKS,
        "NAME": os.environ.get("DB_NAME", str(BASE_DIR / "route_platform.sqlite3")),
        "USER": os.environ.get("DB_USER", ""),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "HOST": os.environ.get("DB_HOST", ""),
        "PORT": os.environ.get("DB_PORT", ""),
    }
}

# Cache: Redis when REDIS_URL is set (shared by every gunicorn worker), else per-process memory.
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
CACHES = {
    "default": (
        {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": REDIS_URL, "TIMEOUT": 300}
        if REDIS_URL
        else {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    )
}

# Compression: Cloudflare compresses every response at the edge (gzip/brotli), and WhiteNoise serves pre-compressed,
# content-hashed static files with a 1-year immutable Cache-Control. So no GZipMiddleware here (it would spend origin
# CPU on bodies Cloudflare recompresses anyway, and compressing API responses with secrets invites BREACH).

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("APP_TIME_ZONE", "Africa/Nairobi")
USE_I18N = True
USE_TZ = True

# STATIC_URL = "static/"
# STATIC_ROOT = BASE_DIR / "staticfiles"
STATIC_URL = 'static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
AUTH_USER_MODEL = "eusers.User"

# HTTPS/cookie hardening in stage/production; SECURE_PROXY_SSL_HEADER whenever proxy headers are trusted.
globals().update(deployment.security_settings(_deployment))

BACKGROUND_COMMANDS_ENABLED = os.environ.get("BACKGROUND_COMMANDS_ENABLED", "1") == "1"

# Payment microservice: legacy PAYMENT_MICROSERVICE_URL / PESAWAY_BASE_URL win, else PAYMENT_SERVICE_URL
# (empty in development, which keeps local top-ups simulated). A bare host gets the gateway's /api/v1/core
# path appended at call time (ledger.services.gateway_base_url).
PAYMENT_MICROSERVICE_URL = deployment.first_env(os.environ, "PAYMENT_MICROSERVICE_URL", "PESAWAY_BASE_URL") or PAYMENT_SERVICE_URL
PAYMENT_MICROSERVICE_API_KEY = os.environ.get("PAYMENT_MICROSERVICE_API_KEY") or os.environ.get("PESAWAY_API_KEY", "")
PAYMENT_MICROSERVICE_SANDBOX = _env_bool("PAYMENT_MICROSERVICE_SANDBOX", False)
if IS_PRODUCTION and PAYMENT_MICROSERVICE_SANDBOX:
    warnings.warn("PAYMENT_MICROSERVICE_SANDBOX is ignored in production: payments are never simulated there.", RuntimeWarning)
    PAYMENT_MICROSERVICE_SANDBOX = False
PAYMENT_MICROSERVICE_TIMEOUT_SECONDS = float(os.environ.get("PAYMENT_MICROSERVICE_TIMEOUT_SECONDS", "8"))
PAYMENT_MICROSERVICE_INLINE_DISPATCH = _env_bool("PAYMENT_MICROSERVICE_INLINE_DISPATCH", False)
PAYMENT_CALLBACK_URL = (
    deployment.first_env(os.environ, "PAYMENT_CALLBACK_URL") or f"{QUICKBILLS_API_URL}/payments/webhook/"
).strip()
PESAWAY_WEBHOOK_SECRET = (
    os.environ.get("PESAWAY_WEBHOOK_SECRET")
    or os.environ.get("PAYMENT_WEBHOOK_SECRET", "")
).strip()
PESAWAY_SYSTEM_SLUG = os.environ.get("PESAWAY_SYSTEM_SLUG") or os.environ.get("SYSTEM_SLUG", "qb")
PESAWAY_COLLECTION_EVENT_SLUG = os.environ.get("PESAWAY_COLLECTION_EVENT_SLUG", "load-wallet")
PESAWAY_B2C_EVENT_SLUG = os.environ.get("PESAWAY_B2C_EVENT_SLUG", "b2c")
PESAWAY_B2B_EVENT_SLUG = os.environ.get("PESAWAY_B2B_EVENT_SLUG", "b2b")
PESAWAY_BANK_EVENT_SLUG = os.environ.get("PESAWAY_BANK_EVENT_SLUG", "bank-transfer")
# Bank payouts via the bank's M-PESA paybill + account number as reference. OFF: the gateway's B2B paybill
# payload has no account-reference field yet, so bank payouts use the bank-transfer event instead.
PESAWAY_BANK_VIA_PAYBILL = _env_bool("PESAWAY_BANK_VIA_PAYBILL", False)

# Notifications service send endpoint: legacy NOTIFY (full URL) or NOTIFY_URL win, else derived from NOTIFY_SERVICE_URL.
NOTIFY_URL = deployment.first_env(os.environ, "NOTIFY", "NOTIFY_URL") or (
    f"{NOTIFY_SERVICE_URL}/api/core/send-notification/" if NOTIFY_SERVICE_URL else ""
)
NOTIFY_API_KEY = os.environ.get("NOTIFY_API_KEY") or os.environ.get("X-API-KEY", "")
NOTIFY_SYSTEM = os.environ.get("NOTIFY_SYSTEM", "quickbills")
# Secret ?token= on the (unsigned) delivery-status webhook: {QUICKBILLS_API_URL}/notifications/webhook/?token=…
NOTIFY_WEBHOOK_TOKEN = os.environ.get("NOTIFY_WEBHOOK_TOKEN", "").strip()
NOTIFY_TIMEOUT_SECONDS = float(os.environ.get("NOTIFY_TIMEOUT_SECONDS", "8"))
NOTIFY_LOW_WALLET_THRESHOLD_MINOR = int(os.environ.get("NOTIFY_LOW_WALLET_THRESHOLD_MINOR", "0"))
NOTIFY_SMS_TEMPLATE = os.environ.get("NOTIFY_SMS_TEMPLATE", "sms_default")
NOTIFY_EMAIL_TEMPLATE = os.environ.get("NOTIFY_EMAIL_TEMPLATE", "email_default")
NOTIFY_LOGIN_SUCCESS_SMS_ENABLED = _env_bool("NOTIFY_LOGIN_SUCCESS_SMS_ENABLED", False)

EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
if ENV != deployment.DEVELOPMENT:
    EMAIL_BACKEND = "notifications.email.NotifyBackend"
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "mvpmtech@gmail.com")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", f"Tanzira Notifications <{EMAIL_HOST_USER}>")
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "30"))

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO")
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "structured": {
            "format": "%(asctime)s %(levelname)s %(name)s %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "structured",
        },
        "null": {
            "class": "logging.NullHandler",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": LOG_LEVEL,
    },
    "loggers": {
        "django.server": {
            "handlers": ["console"],
            "level": LOG_LEVEL,
            "propagate": False,
        },
        "daphne.server": {
            "handlers": ["null"],
            "propagate": False,
        },
    },
}

CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "memory://")
CELERY_TIMEZONE = "Africa/Nairobi"
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_DEFAULT_QUEUE = "quickbills.email"
