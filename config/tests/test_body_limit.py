"""
Tests for the request body size limit (config/middleware.py).

DRF reads the request stream itself and never touches `request.body`, which is
where Django checks DATA_UPLOAD_MAX_MEMORY_SIZE. So without our own check, any
endpoint (even login, without a token) would read and parse a body of any size.
"""

import json

from django.conf import settings
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APITestCase

from accounts.models import Role, User

LOGIN = "/api/auth/login/"
PASSWORD = "correct-horse-battery-1"


def json_body(size: int) -> str:
    """A login body of exactly `size` bytes (padded with an extra, ignored field)."""
    base = {"username": "tech", "password": "wrong", "pad": ""}
    padding = size - len(json.dumps(base))
    assert padding >= 0, "size too small for the login fields"
    body = json.dumps({**base, "pad": "a" * padding})
    assert len(body.encode()) == size
    return body


class BodyLimitTests(APITestCase):
    def setUp(self):
        cache.clear()
        User.objects.create_user(username="tech", password=PASSWORD, role=Role.TECHNICIAN)

    def post_raw(self, path, body, **extra):
        return self.client.generic("POST", path, body, content_type="application/json", **extra)

    # --- The finding as reported, with the project's real limit ------------

    def test_limit_is_64_kib(self):
        self.assertEqual(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, 64 * 1024)

    def test_huge_login_body_is_refused_with_413_in_the_shared_shape(self):
        response = self.post_raw(LOGIN, json_body(20 * 1024 * 1024))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json(), {
            "detail": "The request body is too large (at most 64 KB).",
            "code": "too_large",
            "field": None,
            "errors": {},
        })

    def test_refused_before_authentication(self):
        # An endpoint that needs a token: the size check answers first, so an
        # anonymous client can't make the server read a huge body.
        response = self.post_raw("/api/pallets/", json_body(70 * 1024))
        self.assertEqual(response.status_code, 413)

    def test_refused_requests_do_not_use_up_login_attempts(self):
        for _ in range(25):
            self.assertEqual(self.post_raw(LOGIN, json_body(70 * 1024)).status_code, 413)
        response = self.client.post(LOGIN, {"username": "tech", "password": PASSWORD}, format="json")
        self.assertEqual(response.status_code, 200)

    # --- Boundary ------------------------------------------------------------

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1000)
    def test_exactly_the_limit_is_accepted(self):
        response = self.post_raw(LOGIN, json_body(1000))
        self.assertEqual(response.status_code, 401)  # handled normally: wrong password

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1000)
    def test_one_byte_over_the_limit_is_refused(self):
        response = self.post_raw(LOGIN, json_body(1001))
        self.assertEqual(response.status_code, 413)
        # Not "1 KB" (1024 bytes): the stated limit must never exceed the real one.
        self.assertEqual(response.json()["detail"], "The request body is too large (at most 1000 bytes).")

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=None)
    def test_no_limit_when_django_setting_is_none(self):
        # Django's documented meaning of None: no limit. Kept consistent.
        self.assertEqual(self.post_raw(LOGIN, json_body(70 * 1024)).status_code, 401)

    # --- Odd or lying Content-Length -----------------------------------------

    def test_declared_length_over_limit_is_refused_even_if_the_body_is_small(self):
        response = self.post_raw(LOGIN, json_body(100), CONTENT_LENGTH=str(10 * 1024 * 1024))
        self.assertEqual(response.status_code, 413)

    def test_invalid_or_negative_content_length_is_not_a_crash(self):
        # Django then reads no body at all, so the request is simply empty (400).
        for value in ["abc", "-1", "", "1e9"]:
            with self.subTest(content_length=value):
                response = self.post_raw(LOGIN, json_body(100), CONTENT_LENGTH=value)
                self.assertEqual(response.status_code, 400)

    # --- Normal use is untouched ---------------------------------------------

    def test_normal_login_still_works(self):
        response = self.client.post(LOGIN, {"username": "tech", "password": PASSWORD}, format="json")
        self.assertEqual(response.status_code, 200)

    def test_get_requests_are_unaffected(self):
        self.assertEqual(self.client.get("/health/").status_code, 200)

    # --- The UI can read the error -------------------------------------------

    @override_settings(CORS_ALLOWED_ORIGINS=["http://ui.example.test"])
    def test_413_carries_cors_headers_for_the_ui(self):
        response = self.post_raw(LOGIN, json_body(70 * 1024), HTTP_ORIGIN="http://ui.example.test")
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.headers.get("Access-Control-Allow-Origin"), "http://ui.example.test")
