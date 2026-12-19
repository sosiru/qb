import os
from pathlib import Path
from urllib.parse import urlsplit

from corsheaders.defaults import default_headers, default_methods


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


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-secret-key")
JWT_SESSION_SECRET = os.environ.get("JWT_SESSION_SECRET", SECRET_KEY)
ACCESS_TOKEN_IDLE_TIMEOUT_SECONDS = int(os.environ.get("ACCESS_TOKEN_IDLE_TIMEOUT_SECONDS", "300"))
ACCESS_TOKEN_ABSOLUTE_TIMEOUT_SECONDS = int(os.environ.get("ACCESS_TOKEN_ABSOLUTE_TIMEOUT_SECONDS", str(30 * 24 * 60 * 60)))
DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
FRONTEND_BASE_URL = os.environ.get("FRONTEND_BASE_URL", "http://localhost:4200")
CSRF_ALLOWED_HOSTS = _env_list(
    "CSRF_ALLOWED_HOSTS",
    [
        "*",
    ],
)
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
]

MIDDLEWARE = [
    "activity.middleware.ActivityLogMiddleware",
    "corsheaders.middleware.CorsMiddleware",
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

DEFAULT_CORS_ALLOWED_ORIGINS = [
    "http://localhost:4200",
    "http://127.0.0.1:4200",
    "https://qb-ui.lipasync.com",
    "https://qb.lipasync.com",
]
frontend_origin = _origin_from_url(FRONTEND_BASE_URL)
if frontend_origin and frontend_origin not in DEFAULT_CORS_ALLOWED_ORIGINS:
    DEFAULT_CORS_ALLOWED_ORIGINS.append(frontend_origin)

CORS_ALLOW_ALL_ORIGINS = _env_bool("CORS_ALLOW_ALL_ORIGINS", False)
CORS_ALLOWED_ORIGINS = _env_list(
    "CORS_ALLOWED_ORIGINS",
    DEFAULT_CORS_ALLOWED_ORIGINS,
)
CORS_ALLOWED_ORIGIN_REGEXES = _env_list(
    "CORS_ALLOWED_ORIGIN_REGEXES",
    [
        r"^https://[-a-zA-Z0-9]+\.ngrok-free\.dev$",
        r"^https://[-a-zA-Z0-9]+\.lipasync\.com$",
    ],
)
CORS_ALLOW_CREDENTIALS = _env_bool("CORS_ALLOW_CREDENTIALS", True)
CORS_ALLOW_METHODS = list(default_methods)
CORS_ALLOW_HEADERS = list(default_headers) + [
    "idempotency-key",
    "x-idempotency-key",
    "x-api-key",
    "ngrok-skip-browser-warning",
]
CORS_PREFLIGHT_MAX_AGE = int(os.environ.get("CORS_PREFLIGHT_MAX_AGE", "86400"))
CORS_EXPOSE_HEADERS = [
    "content-disposition",
]

CSRF_TRUSTED_ORIGINS = _env_list(
    "CSRF_TRUSTED_ORIGINS",
    [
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
    ],
)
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

DATABASES = {
    "default": {
        "ENGINE": os.environ.get("DB_ENGINE", "django.db.backends.sqlite3"),
        "NAME": os.environ.get("DB_NAME", str(BASE_DIR / "route_platform.sqlite3")),
        "USER": os.environ.get("DB_USER", ""),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "HOST": os.environ.get("DB_HOST", ""),
        "PORT": os.environ.get("DB_PORT", ""),
    }
}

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

# SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# SESSION_COOKIE_SECURE = not DEBUG
# CSRF_COOKIE_SECURE = not DEBUG

BACKGROUND_COMMANDS_ENABLED = os.environ.get("BACKGROUND_COMMANDS_ENABLED", "1") == "1"

PAYMENT_MICROSERVICE_URL = os.environ.get("PAYMENT_MICROSERVICE_URL") or os.environ.get("PESAWAY_BASE_URL", "")
PAYMENT_MICROSERVICE_API_KEY = os.environ.get("PAYMENT_MICROSERVICE_API_KEY") or os.environ.get("PESAWAY_API_KEY", "")
PAYMENT_MICROSERVICE_SANDBOX = _env_bool("PAYMENT_MICROSERVICE_SANDBOX", False)
PAYMENT_MICROSERVICE_TIMEOUT_SECONDS = float(os.environ.get("PAYMENT_MICROSERVICE_TIMEOUT_SECONDS", "8"))
PAYMENT_MICROSERVICE_INLINE_DISPATCH = _env_bool("PAYMENT_MICROSERVICE_INLINE_DISPATCH", False)
PAYMENT_CALLBACK_URL = os.environ.get(
    "PAYMENT_CALLBACK_URL",
    "https://qb.lipasync.com/api/v1/payments/webhook/",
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

NOTIFY_URL = os.environ.get("NOTIFY", "")
NOTIFY_API_KEY = os.environ.get("NOTIFY_API_KEY") or os.environ.get("X-API-KEY", "")
NOTIFY_SYSTEM = os.environ.get("NOTIFY_SYSTEM", "quickbills")
NOTIFY_TIMEOUT_SECONDS = float(os.environ.get("NOTIFY_TIMEOUT_SECONDS", "8"))
NOTIFY_LOW_WALLET_THRESHOLD_MINOR = int(os.environ.get("NOTIFY_LOW_WALLET_THRESHOLD_MINOR", "0"))
NOTIFY_SMS_TEMPLATE = os.environ.get("NOTIFY_SMS_TEMPLATE", "sms_default")
NOTIFY_EMAIL_TEMPLATE = os.environ.get("NOTIFY_EMAIL_TEMPLATE", "email_default")
NOTIFY_LOGIN_SUCCESS_SMS_ENABLED = _env_bool("NOTIFY_LOGIN_SUCCESS_SMS_ENABLED", False)

EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp.gmail.com")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "mvpmtech@gmail.com")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", f"QuickBills <{EMAIL_HOST_USER}>")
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
