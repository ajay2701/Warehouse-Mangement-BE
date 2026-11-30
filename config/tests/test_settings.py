"""
Tests for config/settings.py.

Settings are evaluated once, when Django starts, so each test runs a fresh
Python process with a controlled environment and reads back the resulting
settings as JSON.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent

# Variables our settings read. They are removed from the inherited environment
# so the developer's own shell values can't leak into a test.
MANAGED_VARS = [
    "DJANGO_DEBUG",
    "DJANGO_SECRET_KEY",
    "DJANGO_ALLOWED_HOSTS",
    "DJANGO_TIME_ZONE",
    "DATABASE_URL",
    "SQLITE_PATH",
    "CORS_ALLOWED_ORIGINS",
    "DJANGO_ENV_FILE",
    "DJANGO_BEHIND_HTTPS_PROXY",
    "DJANGO_HSTS_SECONDS",
    "DJANGO_NUM_PROXIES",
    "DJANGO_ADMIN_ENABLED",
]

# Tests must not read the developer's real backend/.env file.
NO_ENV_FILE = "/nonexistent/.env"


def clean_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in MANAGED_VARS}
    env["DJANGO_ENV_FILE"] = NO_ENV_FILE
    return env

PRINT_SETTINGS = """
import json, django
django.setup()
from django.conf import settings
db = settings.DATABASES["default"]
print(json.dumps({
    "DEBUG": settings.DEBUG,
    "SECRET_KEY": settings.SECRET_KEY,
    "ALLOWED_HOSTS": settings.ALLOWED_HOSTS,
    "CORS_ALLOWED_ORIGINS": settings.CORS_ALLOWED_ORIGINS,
    "TIME_ZONE": settings.TIME_ZONE,
    "DB_ENGINE": db["ENGINE"],
    "DB_NAME": str(db["NAME"]),
    "DB_HOST": db.get("HOST", ""),
    "PROXY_HEADER": list(getattr(settings, "SECURE_PROXY_SSL_HEADER", None) or []),
    "SSL_REDIRECT": settings.SECURE_SSL_REDIRECT,
    "COOKIES_SECURE": [settings.SESSION_COOKIE_SECURE, settings.CSRF_COOKIE_SECURE],
    "HSTS": settings.SECURE_HSTS_SECONDS,
    "HSTS_SUBDOMAINS": settings.SECURE_HSTS_INCLUDE_SUBDOMAINS,
    "NUM_PROXIES": settings.REST_FRAMEWORK.get("NUM_PROXIES"),
    "ADMIN_ENABLED": getattr(settings, "ADMIN_ENABLED", None),
}))
"""


def run_python(code: str, **env_overrides: str) -> subprocess.CompletedProcess:
    env = clean_env()
    env["DJANGO_SETTINGS_MODULE"] = "config.settings"
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


MIGRATE = """
import django
django.setup()
from django.core.management import call_command
call_command("migrate", verbosity=0, interactive=False)
"""


def run_on_throwaway_db(code: str, **env_overrides: str) -> subprocess.CompletedProcess:
    """
    run_python for code that sends requests, so it touches the database.

    The process gets its own freshly migrated SQLite file, deleted afterwards.
    Without SQLITE_PATH (clean_env removes it) Django would use
    backend/db.sqlite3: the developer's own data, or, on a fresh clone, an
    empty file with no tables.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = {"SQLITE_PATH": str(Path(tmp) / "test.sqlite3"), **env_overrides}
        migrated = run_python(MIGRATE, **env)
        if migrated.returncode != 0:
            raise AssertionError(f"Migrate failed:\n{migrated.stderr}")
        return run_python(code, **env)


def load_settings(**env_overrides: str) -> dict:
    result = run_python(PRINT_SETTINGS, **env_overrides)
    if result.returncode != 0:
        raise AssertionError(f"Settings failed to load:\n{result.stderr}")
    return json.loads(result.stdout)


class DebugAndSecretKeyTests(SimpleTestCase):
    def test_debug_defaults_to_false(self):
        s = load_settings(DJANGO_SECRET_KEY="test-secret")
        self.assertFalse(s["DEBUG"])

    def test_debug_truthy_values(self):
        for value in ["true", "True", "1", "yes", "on"]:
            with self.subTest(value=value):
                self.assertTrue(load_settings(DJANGO_DEBUG=value)["DEBUG"])

    def test_debug_falsy_values(self):
        for value in ["false", "0", "no", "off", "anything-else"]:
            with self.subTest(value=value):
                s = load_settings(DJANGO_DEBUG=value, DJANGO_SECRET_KEY="test-secret")
                self.assertFalse(s["DEBUG"])

    def test_secret_key_read_from_env(self):
        s = load_settings(DJANGO_SECRET_KEY="my-test-secret")
        self.assertEqual(s["SECRET_KEY"], "my-test-secret")

    def test_missing_secret_key_fails_when_debug_off(self):
        result = run_python(PRINT_SETTINGS)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DJANGO_SECRET_KEY must be set", result.stderr)

    def test_missing_secret_key_uses_dev_key_when_debug_on(self):
        s = load_settings(DJANGO_DEBUG="true")
        self.assertTrue(s["SECRET_KEY"].startswith("django-insecure-"))


class DatabaseSelectionTests(SimpleTestCase):
    def test_default_is_sqlite_in_backend_folder(self):
        s = load_settings(DJANGO_DEBUG="true")
        self.assertEqual(s["DB_ENGINE"], "django.db.backends.sqlite3")
        self.assertEqual(s["DB_NAME"], str(BACKEND_DIR / "db.sqlite3"))

    def test_sqlite_path_is_honoured(self):
        s = load_settings(DJANGO_DEBUG="true", SQLITE_PATH="/tmp/some/eval.sqlite3")
        self.assertEqual(s["DB_ENGINE"], "django.db.backends.sqlite3")
        self.assertEqual(s["DB_NAME"], "/tmp/some/eval.sqlite3")

    def test_blank_sqlite_path_falls_back_to_default(self):
        s = load_settings(DJANGO_DEBUG="true", SQLITE_PATH="   ")
        self.assertEqual(s["DB_NAME"], str(BACKEND_DIR / "db.sqlite3"))

    def test_database_url_selects_postgres(self):
        s = load_settings(
            DJANGO_DEBUG="true",
            DATABASE_URL="postgres://user:pass@db.example.com:5432/wms",
        )
        self.assertEqual(s["DB_ENGINE"], "django.db.backends.postgresql")
        self.assertEqual(s["DB_NAME"], "wms")
        self.assertEqual(s["DB_HOST"], "db.example.com")

    def test_database_url_takes_precedence_over_sqlite_path(self):
        s = load_settings(
            DJANGO_DEBUG="true",
            SQLITE_PATH="/tmp/ignored.sqlite3",
            DATABASE_URL="postgres://user:pass@db.example.com:5432/wms",
        )
        self.assertEqual(s["DB_ENGINE"], "django.db.backends.postgresql")

    def test_migrate_creates_database_file_at_sqlite_path(self):
        """End to end: a real command writes the DB exactly where SQLITE_PATH says."""
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "nested" / "eval.sqlite3"
            db_file.parent.mkdir()
            result = subprocess.run(
                [sys.executable, "manage.py", "migrate", "--noinput"],
                cwd=BACKEND_DIR,
                env={
                    **clean_env(),
                    "DJANGO_DEBUG": "true",
                    "SQLITE_PATH": str(db_file),
                },
                capture_output=True,
                text=True,
                timeout=120,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(db_file.exists())
            self.assertGreater(db_file.stat().st_size, 0)


class HostsCorsAndTimeZoneTests(SimpleTestCase):
    def test_allowed_hosts_default(self):
        s = load_settings(DJANGO_DEBUG="true")
        self.assertEqual(s["ALLOWED_HOSTS"], ["127.0.0.1", "localhost"])

    def test_allowed_hosts_parsing_trims_and_drops_empty(self):
        s = load_settings(DJANGO_DEBUG="true", DJANGO_ALLOWED_HOSTS=" api.example.com , ,localhost ")
        self.assertEqual(s["ALLOWED_HOSTS"], ["api.example.com", "localhost"])

    def test_cors_default_allows_local_vite(self):
        s = load_settings(DJANGO_DEBUG="true")
        self.assertIn("http://localhost:5173", s["CORS_ALLOWED_ORIGINS"])

    def test_cors_from_env(self):
        s = load_settings(
            DJANGO_DEBUG="true",
            CORS_ALLOWED_ORIGINS="https://ui.example.com,http://127.0.0.1:4000",
        )
        self.assertEqual(
            s["CORS_ALLOWED_ORIGINS"],
            ["https://ui.example.com", "http://127.0.0.1:4000"],
        )

    def test_time_zone_default_and_override(self):
        self.assertEqual(load_settings(DJANGO_DEBUG="true")["TIME_ZONE"], "UTC")
        s = load_settings(DJANGO_DEBUG="true", DJANGO_TIME_ZONE="Asia/Kolkata")
        self.assertEqual(s["TIME_ZONE"], "Asia/Kolkata")


class DotEnvFileTests(SimpleTestCase):
    """backend/.env is loaded for local convenience, but real env vars always win."""

    def write_env_file(self, tmp: str, content: str) -> str:
        path = Path(tmp) / ".env"
        path.write_text(content)
        return str(path)

    def test_values_are_read_from_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = self.write_env_file(
                tmp,
                "DJANGO_DEBUG=true\nSQLITE_PATH=/tmp/from-dotenv.sqlite3\n",
            )
            s = load_settings(DJANGO_ENV_FILE=env_file)
        self.assertTrue(s["DEBUG"])
        self.assertEqual(s["DB_NAME"], "/tmp/from-dotenv.sqlite3")

    def test_real_environment_variable_beats_env_file(self):
        # The evaluator supplies SQLITE_PATH; a stale .env must never replace it.
        with tempfile.TemporaryDirectory() as tmp:
            env_file = self.write_env_file(
                tmp,
                "DJANGO_DEBUG=true\nSQLITE_PATH=/tmp/from-dotenv.sqlite3\n",
            )
            s = load_settings(DJANGO_ENV_FILE=env_file, SQLITE_PATH="/tmp/from-real-env.sqlite3")
        self.assertEqual(s["DB_NAME"], "/tmp/from-real-env.sqlite3")

    def test_comments_blank_lines_and_quotes_are_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = self.write_env_file(
                tmp,
                "# a comment\n\nDJANGO_DEBUG=true\nDJANGO_ALLOWED_HOSTS=\"a.example.com,b.example.com\"\n",
            )
            s = load_settings(DJANGO_ENV_FILE=env_file)
        self.assertEqual(s["ALLOWED_HOSTS"], ["a.example.com", "b.example.com"])

    def test_missing_env_file_is_not_an_error(self):
        s = load_settings(DJANGO_ENV_FILE="/definitely/not/here/.env", DJANGO_DEBUG="true")
        self.assertTrue(s["DEBUG"])

    def test_default_env_file_location_is_backend_dir(self):
        env = clean_env()
        del env["DJANGO_ENV_FILE"]
        env["DJANGO_DEBUG"] = "true"
        env["DJANGO_SETTINGS_MODULE"] = "config.settings"
        result = subprocess.run(
            [sys.executable, "-c", "import django; django.setup(); from django.conf import settings; print(settings.ENV_FILE)"],
            cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(BACKEND_DIR / ".env"))


# A realistic hosted environment (placeholder values only).
HOSTED = {
    "DJANGO_SECRET_KEY": "x" * 20 + "kq8$Zp2!vR7wL0^mN4@tY6&cB1*hJ3",  # long and varied, like a real one
    "DJANGO_ALLOWED_HOSTS": "api.example.test",
    "DJANGO_BEHIND_HTTPS_PROXY": "true",
}

DRIVE_REQUESTS = """
import json, django
django.setup()
from django.conf import settings
from django.test import Client
c = Client()
out = {"db_name": str(settings.DATABASES["default"]["NAME"])}
for name, path, extra in [
    ("health_http", "/health/", {}),
    ("api_http", "/api/auth/me/", {}),
    ("api_https", "/api/auth/me/", {"HTTP_X_FORWARDED_PROTO": "https"}),
]:
    r = c.get(path, HTTP_HOST="api.example.test", **extra)
    out[name] = [r.status_code, r.headers.get("Location", ""), r.headers.get("Strict-Transport-Security", "")]
print(json.dumps(out))
"""


class HttpsProxyTests(SimpleTestCase):
    def test_off_by_default_so_local_http_keeps_working(self):
        s = load_settings(DJANGO_SECRET_KEY="k")
        self.assertEqual(s["PROXY_HEADER"], [])
        self.assertFalse(s["SSL_REDIRECT"])
        self.assertEqual(s["COOKIES_SECURE"], [False, False])
        self.assertEqual(s["HSTS"], 0)

    def test_on_trusts_the_proxy_header_and_secures_everything(self):
        s = load_settings(**HOSTED)
        self.assertEqual(s["PROXY_HEADER"], ["HTTP_X_FORWARDED_PROTO", "https"])
        self.assertTrue(s["SSL_REDIRECT"])
        self.assertEqual(s["COOKIES_SECURE"], [True, True])
        self.assertEqual(s["HSTS"], 31536000)
        self.assertFalse(s["HSTS_SUBDOMAINS"], "other subdomains of a shared host aren't ours")

    def test_hsts_length_can_be_changed(self):
        self.assertEqual(load_settings(**HOSTED, DJANGO_HSTS_SECONDS="3600")["HSTS"], 3600)

    def test_requests_http_redirects_https_passes_health_exempt(self):
        result = run_on_throwaway_db(DRIVE_REQUESTS, **HOSTED)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        # Plain HTTP to the API: sent to the same URL over HTTPS.
        self.assertEqual(out["api_http"][:2], [301, "https://api.example.test/api/auth/me/"])
        # Over HTTPS (as the proxy reports it): handled normally (401: no token), with HSTS.
        self.assertEqual(out["api_https"][0], 401)
        self.assertEqual(out["api_https"][2], "max-age=31536000")
        # The health check answers over plain HTTP, for the host's own probe.
        self.assertEqual(out["health_http"][0], 200)
        # Regression: the health check's query used to reach backend/db.sqlite3
        # (creating an empty one on a fresh clone).
        self.assertFalse(Path(out["db_name"]).resolve().is_relative_to(BACKEND_DIR.resolve()), out["db_name"])

    def test_django_deploy_check_has_no_warnings(self):
        result = run_python(
            "import django, sys; django.setup(); from django.core.management import call_command; "
            "call_command('check', '--deploy', '--fail-level', 'WARNING')",
            **HOSTED,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)


class ProxyCountTests(SimpleTestCase):
    """
    NUM_PROXIES tells the login throttle how many X-Forwarded-For entries were
    added by proxies we trust. Left unset (None), DRF trusts the whole header,
    which the client controls, so the limit could be dodged per request.
    """

    def test_local_default_is_zero_so_the_header_is_ignored(self):
        self.assertEqual(load_settings(DJANGO_SECRET_KEY="k")["NUM_PROXIES"], 0)

    def test_behind_the_https_proxy_default_is_one(self):
        self.assertEqual(load_settings(**HOSTED)["NUM_PROXIES"], 1)

    def test_can_be_set_for_a_host_with_several_proxies(self):
        self.assertEqual(load_settings(**HOSTED, DJANGO_NUM_PROXIES="2")["NUM_PROXIES"], 2)

    def test_explicit_zero_is_honoured_even_behind_the_proxy(self):
        self.assertEqual(load_settings(**HOSTED, DJANGO_NUM_PROXIES="0")["NUM_PROXIES"], 0)

    def test_blank_means_the_default(self):
        self.assertEqual(load_settings(DJANGO_SECRET_KEY="k", DJANGO_NUM_PROXIES=" ")["NUM_PROXIES"], 0)

    def test_invalid_values_stop_startup(self):
        for value in ["abc", "-1", "1.5", "one"]:
            with self.subTest(value=value):
                result = run_python(PRINT_SETTINGS, DJANGO_SECRET_KEY="k", DJANGO_NUM_PROXIES=value)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DJANGO_NUM_PROXIES must be a whole number", result.stderr)


# Requests to the admin site and the API, in a fresh process (URLs are built
# once at startup, so override_settings can't switch the admin route).
DRIVE_ADMIN_REQUESTS = """
import json, django
django.setup()
from django.conf import settings
from django.test import Client
c = Client(HTTP_HOST="localhost")
print(json.dumps({
    "db_name": str(settings.DATABASES["default"]["NAME"]),
    "admin_login_get": c.get("/admin/login/").status_code,
    "admin_index": c.get("/admin/").status_code,
    "admin_model_page": c.get("/admin/accounts/user/").status_code,
    "admin_login_post": c.post("/admin/login/", {"username": "x", "password": "y"}).status_code,
    "health": c.get("/health/").status_code,
    "api": c.get("/api/auth/me/").status_code,
}))
"""


def admin_requests(**env) -> dict:
    result = run_on_throwaway_db(DRIVE_ADMIN_REQUESTS, **env)
    if result.returncode != 0:
        raise AssertionError(f"Requests failed:\n{result.stderr}")
    return json.loads(result.stdout)


class AdminSiteSwitchTests(SimpleTestCase):
    """
    Django's admin site has its own login with no attempt limit, and its user
    pages skip the API's rules (token revocation, "always one active admin").
    The app never needs it, so it is on for local development only, unless
    DJANGO_ADMIN_ENABLED says otherwise.
    """

    def test_requests_use_a_throwaway_database_not_the_developers(self):
        # Regression: these requests used to run against backend/db.sqlite3,
        # the developer's own data. On a fresh clone that file doesn't exist,
        # so SQLite left an empty one behind and the admin login POST failed
        # with "no such table: accounts_user".
        for env in ({}, {"DJANGO_ADMIN_ENABLED": "true"}):
            with self.subTest(env=env):
                out = admin_requests(DJANGO_SECRET_KEY="k", **env)
                used = Path(out["db_name"]).resolve()
                self.assertNotEqual(used, (BACKEND_DIR / "db.sqlite3").resolve())
                self.assertFalse(used.is_relative_to(BACKEND_DIR.resolve()), used)

    def test_off_by_default_when_debug_is_off(self):
        self.assertIs(load_settings(DJANGO_SECRET_KEY="k")["ADMIN_ENABLED"], False)

    def test_off_by_default_when_hosted(self):
        self.assertIs(load_settings(**HOSTED)["ADMIN_ENABLED"], False)

    def test_on_by_default_for_local_development(self):
        self.assertTrue(load_settings(DJANGO_DEBUG="true")["ADMIN_ENABLED"])

    def test_explicit_value_beats_the_debug_default(self):
        self.assertTrue(load_settings(DJANGO_SECRET_KEY="k", DJANGO_ADMIN_ENABLED="true")["ADMIN_ENABLED"])
        self.assertFalse(load_settings(DJANGO_DEBUG="true", DJANGO_ADMIN_ENABLED="false")["ADMIN_ENABLED"])

    def test_blank_means_the_default(self):
        self.assertFalse(load_settings(DJANGO_SECRET_KEY="k", DJANGO_ADMIN_ENABLED=" ")["ADMIN_ENABLED"])
        self.assertTrue(load_settings(DJANGO_DEBUG="true", DJANGO_ADMIN_ENABLED="")["ADMIN_ENABLED"])

    def test_when_off_every_admin_url_is_not_found_and_the_api_still_works(self):
        out = admin_requests(DJANGO_SECRET_KEY="k")
        for name in ["admin_login_get", "admin_index", "admin_model_page", "admin_login_post"]:
            with self.subTest(url=name):
                self.assertEqual(out[name], 404)
        self.assertEqual(out["health"], 200)
        self.assertEqual(out["api"], 401)  # no token: the API itself is unaffected

    def test_when_on_the_admin_login_page_is_served(self):
        out = admin_requests(DJANGO_SECRET_KEY="k", DJANGO_ADMIN_ENABLED="true")
        self.assertEqual(out["admin_login_get"], 200)
        self.assertEqual(out["admin_index"], 302)  # to the login page
        self.assertEqual(out["health"], 200)
        self.assertEqual(out["api"], 401)
