"""Tests for the public readiness endpoint GET /health/."""

from unittest import mock

from django.db import OperationalError
from django.test import Client, TestCase
from django.urls import reverse


class HealthEndpointTests(TestCase):
    url = "/health/"

    def test_url_is_exactly_health_with_trailing_slash(self):
        # evaluation.json's ready_path depends on this exact path.
        self.assertEqual(reverse("health"), "/health/")

    def test_returns_200_without_authentication(self):
        response = self.client.get(self.url)  # no login, no token
        self.assertEqual(response.status_code, 200)

    def test_body_reports_ok(self):
        response = self.client.get(self.url)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(response.json(), {"status": "ok", "database": "ok"})

    def test_head_is_allowed(self):
        # Some uptime checkers use HEAD.
        response = self.client.head(self.url)
        self.assertEqual(response.status_code, 200)

    def test_write_methods_are_rejected(self):
        # The default test client skips CSRF checks, so the view's own rule (405) is visible.
        for method in ["post", "put", "patch", "delete"]:
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url)
                self.assertEqual(response.status_code, 405)

    def test_post_from_real_client_is_blocked_by_csrf_first(self):
        # A real server enforces CSRF before the view runs, so a plain POST gets 403.
        # Verified manually with curl against runserver.
        client = Client(enforce_csrf_checks=True)
        response = client.post(self.url)
        self.assertEqual(response.status_code, 403)

    def test_response_is_not_cacheable(self):
        response = self.client.get(self.url)
        self.assertIn("no-cache", response["Cache-Control"])

    def test_returns_503_when_database_is_unreachable(self):
        with mock.patch(
            "config.views.connection.cursor",
            side_effect=OperationalError("database is down"),
        ):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "error", "database": "unavailable"})

    def test_error_response_does_not_leak_exception_details(self):
        with mock.patch(
            "config.views.connection.cursor",
            side_effect=OperationalError("password authentication failed for user x"),
        ):
            response = self.client.get(self.url)
        self.assertNotIn("password", response.content.decode())

    def test_path_without_trailing_slash_redirects(self):
        # Django's APPEND_SLASH behaviour: /health -> /health/
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/health/")
