"""
The login rate limit's counters must be shared by every server process.

DRF keeps throttle counters in Django's cache. The default cache lives in each
process's own memory, so with N gunicorn workers the real limit was N times
the setting, and a restart reset it. The database cache is shared by all
processes and survives restarts.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.test import SimpleTestCase, TestCase

from config.tests.test_settings import BACKEND_DIR, clean_env

CACHE_TABLE = "django_cache"


class CacheSettingsTests(TestCase):
    def test_default_cache_is_the_shared_database_cache(self):
        cache = settings.CACHES["default"]
        self.assertEqual(cache["BACKEND"], "django.core.cache.backends.db.DatabaseCache")
        self.assertEqual(cache["LOCATION"], CACHE_TABLE)

    def test_enough_entries_that_new_clients_dont_push_out_others_counters(self):
        # Django's default (300) would let ~300 new IPs evict a client's counter.
        self.assertGreaterEqual(settings.CACHES["default"]["OPTIONS"]["MAX_ENTRIES"], 10_000)

    def test_migrate_creates_the_cache_table(self):
        # The test database is built by running migrations, as on a real server.
        self.assertIn(CACHE_TABLE, connection.introspection.table_names())


# One "server process": log in with a wrong password `n` times from one client
# address and print the status codes. Each run is a separate Python process,
# like a separate gunicorn worker, or the same server after a restart.
ATTEMPTS = """
import json, sys, django
django.setup()
from django.test import Client
from accounts.models import User
if not User.objects.filter(username="tech").exists():
    User.objects.create_user("tech", password="Correct-Horse-91", role="technician")
c = Client(HTTP_HOST="localhost", REMOTE_ADDR="198.51.100.7")
codes = [c.post("/api/auth/login/", {"username": "tech", "password": "wrong"},
                content_type="application/json").status_code for _ in range(int(sys.argv[1]))]
print(json.dumps(codes))
"""


class SharedAcrossProcessesTests(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env = {
            **clean_env(),
            "DJANGO_SETTINGS_MODULE": "config.settings",
            "DJANGO_SECRET_KEY": "k",
            "SQLITE_PATH": str(Path(tmp.name) / "db.sqlite3"),
            "LOGIN_THROTTLE_RATE": "5/min",
        }
        self.run_cmd([sys.executable, "manage.py", "migrate", "--noinput", "-v0"])

    def run_cmd(self, args) -> str:
        result = subprocess.run(args, cwd=BACKEND_DIR, env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def attempts(self, n: int) -> list[int]:
        return json.loads(self.run_cmd([sys.executable, "-c", ATTEMPTS, str(n)]).strip().splitlines()[-1])

    def test_a_second_process_continues_the_same_count(self):
        # Also what a restart looks like: a new process, same database.
        self.assertEqual(self.attempts(3), [401, 401, 401])
        self.assertEqual(self.attempts(4), [401, 401, 429, 429])

    def test_a_used_up_limit_stays_used_up_in_a_new_process(self):
        self.assertEqual(self.attempts(6), [401] * 5 + [429])
        self.assertEqual(self.attempts(2), [429, 429])
