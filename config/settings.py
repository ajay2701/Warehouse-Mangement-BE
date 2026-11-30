"""
Django settings for the warehouse API.

Every value that differs between local evaluation and hosted deployment is read
from an environment variable. Nothing secret is hardcoded. See .env.example.
"""

import os
import sys
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Load backend/.env for local development, if the file exists.
#   - override=False: real environment variables always win, so evaluator- or
#     host-supplied values (SQLITE_PATH, EVAL_*, DATABASE_URL...) are never replaced.
#   - DJANGO_ENV_FILE can point to a different file (tests use this to ignore
#     the developer's own .env).
ENV_FILE = Path(os.environ.get("DJANGO_ENV_FILE", BASE_DIR / ".env"))
if ENV_FILE.is_file():
    load_dotenv(ENV_FILE, override=False)


# ---------------------------------------------------------------------------
# Helpers for reading environment variables
# ---------------------------------------------------------------------------

def env_bool(name: str, default: bool = False) -> bool:
    """'true', '1', 'yes', 'on' (any case) mean True. Unset means `default`."""
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    """Comma-separated list. Whitespace is trimmed and empty items are dropped."""
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# Core security
# ---------------------------------------------------------------------------

# Off unless explicitly enabled, so a forgotten variable never exposes debug pages.
DEBUG = env_bool("DJANGO_DEBUG", default=False)

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        # Development only. Never used when DEBUG is off.
        SECRET_KEY = "django-insecure-local-development-key-not-for-production"
    else:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY must be set when DJANGO_DEBUG is not true."
        )

# Django's built-in admin site (/admin/). The app never needs it: its login has
# no attempt limit (the API's login does), and its user pages skip the API's
# rules (tokens revoked on deactivation, "always one active admin"). So it is on
# for local development only, unless DJANGO_ADMIN_ENABLED says otherwise.
# Off means /admin/ is not routed at all (404); see config/urls.py.
ADMIN_ENABLED = env_bool("DJANGO_ADMIN_ENABLED", default=DEBUG)

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", default="127.0.0.1,localhost")

# Hosted behind an HTTPS proxy (the host ends TLS and forwards plain HTTP).
# Opt-in, not tied to DEBUG: a local run over plain http://127.0.0.1 must keep
# working with DEBUG off, and X-Forwarded-Proto may only be trusted when a real
# proxy sets it (otherwise any client could claim "https").
BEHIND_HTTPS_PROXY = env_bool("DJANGO_BEHIND_HTTPS_PROXY", default=False)
if BEHIND_HTTPS_PROXY:
    # The proxy says whether the browser used HTTPS; request.is_secure() follows it.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    # Plain HTTP is redirected to HTTPS, except the health check, which a host
    # may call over plain HTTP from inside its own network.
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [r"^health/$"]
    # Cookies only exist for the Django admin site (the API uses tokens).
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    # Browsers remember to use HTTPS only for this host. Not for subdomains:
    # on a shared hosting domain the other subdomains belong to other people.
    SECURE_HSTS_SECONDS = int(os.environ.get("DJANGO_HSTS_SECONDS", "31536000"))
    # So `check --deploy` doesn't flag that choice (and preload, which needs
    # subdomains too). Every other deployment check stays on.
    SILENCED_SYSTEM_CHECKS = ["security.W005", "security.W021"]

# How many proxies in front of us append to X-Forwarded-For. The login throttle
# uses it to find the real client: the entry the last trusted proxy added. Any
# entries before it were sent by the client and can be anything.
#   0 (local default): ignore the header, use the connection's own address.
#   1 (default behind the HTTPS proxy): use the header's last entry.
# Left unset, DRF would trust the whole header, so an attacker could send a new
# value with every request and never hit the limit.
_num_proxies = os.environ.get("DJANGO_NUM_PROXIES", "").strip()
if not _num_proxies:
    NUM_PROXIES = 1 if BEHIND_HTTPS_PROXY else 0
elif _num_proxies.isdigit():
    NUM_PROXIES = int(_num_proxies)
else:
    raise ImproperlyConfigured(
        f"DJANGO_NUM_PROXIES must be a whole number of 0 or more, not {_num_proxies!r}."
    )


# ---------------------------------------------------------------------------
# Applications and middleware
# ---------------------------------------------------------------------------

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party
    "corsheaders",
    "rest_framework",
    "rest_framework.authtoken",
    # Our apps
    "accounts",
    "warehouse",
]

# Our own user model (with `role`). This must be set before the first migration.
AUTH_USER_MODEL = "accounts.User"


# ---------------------------------------------------------------------------
# Django REST Framework
#   - Token auth only (header: "Authorization: Token <key>"). No session auth,
#     so there is no CSRF to handle in the API.
#   - Secure by default: every endpoint requires login unless it opts out.
# ---------------------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["accounts.authentication.ExpiringTokenAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_THROTTLE_RATES": {
        # Brute-force protection for the login endpoint, per client IP.
        "login": os.environ.get("LOGIN_THROTTLE_RATE", "20/min"),
    },
    # Which X-Forwarded-For entry identifies the client (see NUM_PROXIES above).
    "NUM_PROXIES": NUM_PROXIES,
}

# The cache holds the login rate limit's counters (DRF throttling). Django's
# default keeps them in each process's own memory, so with several gunicorn
# workers the real limit would be several times the setting, and a restart
# would reset it. The database cache is shared by every process and survives
# restarts. Its table is created by a migration (accounts/migrations), so
# `migrate` is all a fresh database needs.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "django_cache",
        # One entry per client address. Django's default (300) would let a
        # burst of new addresses push out other clients' counters.
        "OPTIONS": {"MAX_ENTRIES": 10_000},
    }
}

# Tokens older than this are rejected and deleted; the user must log in again.
TOKEN_TTL_HOURS = int(os.environ.get("TOKEN_TTL_HOURS", "12"))

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Serves static files (e.g. the admin site's CSS) in production.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # Must come before CommonMiddleware so CORS headers are added to every response.
    "corsheaders.middleware.CorsMiddleware",
    # Refuses oversized bodies (413) before anything reads them. After CORS, so
    # the UI can read the error; before everything else, so it costs nothing.
    "config.middleware.BodySizeLimitMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

# Largest request body accepted (bytes). The biggest real request (loading a
# pallet) is under 2 KB, so 64 KB is generous. Django's own form check uses the
# same number; config/middleware.py applies it to the API too.
DATA_UPLOAD_MAX_MEMORY_SIZE = 64 * 1024

ROOT_URLCONF = "config.urls"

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

WSGI_APPLICATION = "config.wsgi.application"


# ---------------------------------------------------------------------------
# Database
#   1. DATABASE_URL set   -> that database (hosted Postgres)
#   2. otherwise          -> SQLite at SQLITE_PATH (default: backend/db.sqlite3)
# ---------------------------------------------------------------------------

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()

if DATABASE_URL:
    DATABASES = {
        "default": dj_database_url.parse(DATABASE_URL, conn_max_age=600),
    }
else:
    SQLITE_PATH = os.environ.get("SQLITE_PATH", "").strip() or str(BASE_DIR / "db.sqlite3")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": SQLITE_PATH,
        }
    }


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

# The default hasher (PBKDF2, ~1M iterations) is deliberately slow to resist
# cracking. Under `manage.py test` only, use a fast one so the suite stays quick.
# Real servers never run with argv[1] == "test".
TESTING = len(sys.argv) > 1 and sys.argv[1] == "test"
if TESTING:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# ---------------------------------------------------------------------------
# CORS: which browser origins (the UI) may call this API
# ---------------------------------------------------------------------------

CORS_ALLOWED_ORIGINS = env_list(
    "CORS_ALLOWED_ORIGINS",
    default="http://127.0.0.1:5173,http://localhost:5173",
)


# ---------------------------------------------------------------------------
# Internationalization and time
#   Datetimes are stored in UTC (USE_TZ). TIME_ZONE decides where "end of day"
#   falls for the dashboard's daily values.
# ---------------------------------------------------------------------------

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "UTC")
USE_I18N = True
USE_TZ = True


# ---------------------------------------------------------------------------
# Static files
# ---------------------------------------------------------------------------

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
