"""Tests for /api/auth/login/, /api/auth/logout/ and /api/auth/me/."""

from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.db.models import F
from django.test import override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User

LOGIN = "/api/auth/login/"
LOGOUT = "/api/auth/logout/"
ME = "/api/auth/me/"
PASSWORD = "correct-horse-battery-1"


class AuthTestBase(APITestCase):
    def setUp(self):
        cache.clear()  # throttle counters live in the cache; isolate each test
        self.tech = User.objects.create_user(username="tech", password=PASSWORD, role=Role.TECHNICIAN)

    def login(self, username="tech", password=PASSWORD, client=None):
        return (client or self.client).post(LOGIN, {"username": username, "password": password}, format="json")

    def auth_client(self, token_key):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {token_key}")
        return client

    def age_token(self, user, hours):
        Token.objects.filter(user=user).update(created=timezone.now() - timedelta(hours=hours))


class LoginSuccessTests(AuthTestBase):
    def test_returns_token_expiry_and_user(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["token"], Token.objects.get(user=self.tech).key)
        self.assertEqual(body["user"]["username"], "tech")
        self.assertEqual(body["user"]["role"], "technician")
        self.assertEqual(
            body["user"]["capabilities"],
            {"operate_stock": True, "view_dashboard": False, "manage_users": False},
        )
        self.assertNotIn("password", body["user"])

    def test_expires_at_is_ttl_after_creation(self):
        body = self.login().json()
        token = Token.objects.get(user=self.tech)
        expires = parse_datetime(body["expires_at"])
        self.assertEqual(expires, token.created + timedelta(hours=12))

    def test_updates_last_login(self):
        self.assertIsNone(self.tech.last_login)
        self.login()
        self.tech.refresh_from_db()
        self.assertIsNotNone(self.tech.last_login)

    def test_logging_in_twice_reuses_valid_token(self):
        first = self.login().json()["token"]
        second = self.login().json()["token"]
        self.assertEqual(first, second)
        self.assertEqual(Token.objects.filter(user=self.tech).count(), 1)

    def test_expired_token_is_replaced_on_login(self):
        old = self.login().json()["token"]
        self.age_token(self.tech, hours=13)
        new = self.login().json()["token"]
        self.assertNotEqual(old, new)
        self.assertFalse(Token.objects.filter(key=old).exists())

    def test_login_ignores_a_garbage_authorization_header(self):
        client = self.auth_client("not-a-real-token")
        response = self.login(client=client)
        self.assertEqual(response.status_code, 200)

    def test_password_whitespace_is_significant(self):
        response = self.login(password=f" {PASSWORD} ")
        self.assertEqual(response.status_code, 401)


class LoginRenewsSessionTests(AuthTestBase):
    """
    A successful login gives a full TOKEN_TTL_HOURS from that login. The token
    is shared by the user's devices, so it is renewed in place (same key) and
    the other devices keep working. Only proving the password again renews it.
    """

    NEAR_EXPIRY = timedelta(hours=11, minutes=55)

    def token(self):
        return Token.objects.get(user=self.tech)

    def age(self, delta):
        """Make the token exactly `delta` old."""
        Token.objects.filter(user=self.tech).update(created=timezone.now() - delta)

    def time_passes(self, delta):
        """Move the token's clock on by `delta` from wherever it is now."""
        Token.objects.filter(user=self.tech).update(created=F("created") - delta)

    def test_relogin_near_expiry_gets_a_full_session(self):
        first = self.login().json()
        self.age(self.NEAR_EXPIRY)
        before = timezone.now()
        second = self.login().json()
        self.assertEqual(second["token"], first["token"])  # same key: other devices unaffected
        expires = parse_datetime(second["expires_at"])
        self.assertGreaterEqual(expires, before + timedelta(hours=12))
        self.assertEqual(expires, self.token().created + timedelta(hours=12))  # what we say = what we store

    def test_other_devices_keep_working_and_get_the_longer_session(self):
        laptop = self.auth_client(self.login().json()["token"])
        self.age(self.NEAR_EXPIRY)
        self.login()  # on a phone
        self.time_passes(timedelta(hours=1))  # an hour after the phone login
        self.assertEqual(laptop.get(ME).status_code, 200)  # would have expired 55 min ago without renewal

    def test_the_session_still_ends_ttl_after_the_latest_login(self):
        token = self.login().json()["token"]
        self.age(self.NEAR_EXPIRY)
        self.login()
        self.time_passes(timedelta(hours=12, minutes=1))
        self.assertEqual(self.auth_client(token).get(ME).status_code, 401)

    def test_wrong_password_does_not_renew(self):
        self.login()
        self.age(self.NEAR_EXPIRY)
        created = self.token().created
        self.assertEqual(self.login(password="wrong-password").status_code, 401)
        self.assertEqual(self.token().created, created)

    def test_deactivated_user_login_does_not_renew(self):
        self.login()
        self.age(self.NEAR_EXPIRY)
        created = self.token().created
        User.objects.filter(pk=self.tech.pk).update(is_active=False)  # flag only; token row kept
        self.assertEqual(self.login().status_code, 401)
        self.assertEqual(self.token().created, created)

    def test_logout_elsewhere_during_the_login_still_logs_in(self):
        # Race: this login has read the token, then another device logs out
        # (deletes it) before the renewal is saved. Must be a normal login, not a 500.
        old = self.login().json()["token"]
        real_get_or_create = Token.objects.get_or_create
        calls = []

        def get_then_logout_elsewhere(**kwargs):
            token, created = real_get_or_create(**kwargs)
            if not calls:  # the other device logs out once, right after our first read
                Token.objects.filter(pk=token.pk).delete()
            calls.append(token.key)
            return token, created

        with mock.patch.object(Token.objects, "get_or_create", side_effect=get_then_logout_elsewhere):
            response = self.login()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertNotEqual(body["token"], old)  # the logged-out key stays dead
        self.assertEqual(self.auth_client(body["token"]).get(ME).status_code, 200)
        self.assertEqual(self.auth_client(old).get(ME).status_code, 401)

    def test_using_the_api_does_not_renew(self):
        # No sliding expiry: a stolen token can't keep itself alive by being used.
        token = self.login().json()["token"]
        self.age(self.NEAR_EXPIRY)
        created = self.token().created
        self.assertEqual(self.auth_client(token).get(ME).status_code, 200)
        self.assertEqual(self.token().created, created)


class LoginFailureTests(AuthTestBase):
    def assertInvalidCredentials(self, response):
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "Invalid username or password."})
        self.assertEqual(Token.objects.count(), 0)

    def test_wrong_password(self):
        self.assertInvalidCredentials(self.login(password="wrong-password"))

    def test_unknown_user_gets_identical_message(self):
        self.assertInvalidCredentials(self.login(username="nobody"))

    def test_deactivated_user_gets_identical_message(self):
        self.tech.is_active = False
        self.tech.save()
        self.assertInvalidCredentials(self.login())

    def test_username_is_case_sensitive(self):
        self.assertInvalidCredentials(self.login(username="TECH"))

    def test_missing_fields(self):
        response = self.client.post(LOGIN, {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("username", response.json())
        self.assertIn("password", response.json())

    def test_blank_fields(self):
        response = self.client.post(LOGIN, {"username": "", "password": ""}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(LOGIN).status_code, 405)

    def test_form_encoded_body_rejected(self):
        # The API only accepts JSON.
        response = self.client.post(LOGIN, {"username": "tech", "password": PASSWORD})
        self.assertEqual(response.status_code, 415)


class LoginThrottleTests(AuthTestBase):
    def test_too_many_attempts_are_throttled(self):
        for _ in range(20):
            self.assertEqual(self.login(password="wrong").status_code, 401)
        response = self.login()  # even the correct password is refused now
        self.assertEqual(response.status_code, 429)
        self.assertIn("Retry-After", response)


def with_proxies(n):
    """Run a test as if NUM_PROXIES were n (0 = local, 1 = behind the host's proxy)."""
    return override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": n})


class ThrottleClientIdentityTests(AuthTestBase):
    """
    The throttle counts attempts per client. The client must be identified by
    something the attacker can't change per request, or the limit is useless.
    X-Forwarded-For is just a request header: anyone can send any value.
    """

    def login_from(self, remote_addr, xff=None, password="wrong"):
        extra = {"REMOTE_ADDR": remote_addr}
        if xff is not None:
            extra["HTTP_X_FORWARDED_FOR"] = xff
        return self.client.post(LOGIN, {"username": "tech", "password": password}, format="json", **extra)

    def exhaust(self, remote_addr, xff=None):
        for _ in range(20):
            self.assertEqual(self.login_from(remote_addr, xff).status_code, 401)

    # --- The project's real settings (no override): the bug as it was found --

    def test_with_project_settings_a_spoofed_header_does_not_reset_the_limit(self):
        for i in range(20):
            self.assertEqual(self.login_from("198.51.100.7", xff=f"10.0.0.{i}").status_code, 401)
        response = self.login_from("198.51.100.7", xff="10.0.0.99", password=PASSWORD)
        self.assertEqual(response.status_code, 429)

    # --- Local: no proxy in front, so the header is ignored entirely ---------

    @with_proxies(0)
    def test_local_rotating_forwarded_for_does_not_reset_the_limit(self):
        for i in range(20):
            self.assertEqual(self.login_from("198.51.100.7", xff=f"10.0.0.{i}").status_code, 401)
        response = self.login_from("198.51.100.7", xff="10.0.0.99", password=PASSWORD)
        self.assertEqual(response.status_code, 429)

    @with_proxies(0)
    def test_local_each_real_address_has_its_own_limit(self):
        self.exhaust("198.51.100.7")
        self.assertEqual(self.login_from("198.51.100.8", password=PASSWORD).status_code, 200)

    # --- Hosted: one proxy, which appends the real client as the last entry --

    @with_proxies(1)
    def test_hosted_spoofed_entries_before_the_proxys_do_not_reset_the_limit(self):
        proxy = "10.1.1.1"  # every request reaches us from the proxy
        for i in range(20):
            xff = f"6.6.6.{i}, 203.0.113.5"  # attacker's fake entry, then the proxy's real one
            self.assertEqual(self.login_from(proxy, xff=xff).status_code, 401)
        response = self.login_from(proxy, xff="6.6.6.99, 203.0.113.5", password=PASSWORD)
        self.assertEqual(response.status_code, 429)

    @with_proxies(1)
    def test_hosted_different_real_clients_have_separate_limits(self):
        # Not one shared bucket for the proxy's address: that would let one
        # attacker lock every user out.
        self.exhaust("10.1.1.1", xff="203.0.113.5")
        self.assertEqual(self.login_from("10.1.1.1", xff="203.0.113.6", password=PASSWORD).status_code, 200)

    @with_proxies(1)
    def test_hosted_without_the_header_falls_back_to_the_connection_address(self):
        self.exhaust("198.51.100.7")
        self.assertEqual(self.login_from("198.51.100.7", password=PASSWORD).status_code, 429)
        self.assertEqual(self.login_from("198.51.100.8", password=PASSWORD).status_code, 200)


class MeTests(AuthTestBase):
    def test_returns_current_user(self):
        token = self.login().json()["token"]
        response = self.auth_client(token).get(ME)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["username"], "tech")

    def test_capabilities_for_each_role(self):
        expected = {
            Role.ADMIN: {"operate_stock": True, "view_dashboard": True, "manage_users": True},
            Role.AUDITOR: {"operate_stock": False, "view_dashboard": True, "manage_users": False},
            Role.TECHNICIAN: {"operate_stock": True, "view_dashboard": False, "manage_users": False},
        }
        for role, caps in expected.items():
            with self.subTest(role=role):
                user = User.objects.create_user(username=f"u_{role}", password=PASSWORD, role=role)
                token = Token.objects.create(user=user)
                body = self.auth_client(token.key).get(ME).json()
                self.assertEqual(body["role"], role)
                self.assertEqual(body["capabilities"], caps)

    def test_no_token_is_401_with_token_challenge(self):
        response = self.client.get(ME)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response["WWW-Authenticate"], "Token")

    def test_unknown_token_is_401(self):
        self.assertEqual(self.auth_client("0" * 40).get(ME).status_code, 401)

    def test_wrong_scheme_is_401(self):
        token = self.login().json()["token"]
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(client.get(ME).status_code, 401)

    def test_token_of_deactivated_user_is_rejected(self):
        token = self.login().json()["token"]
        self.tech.is_active = False
        self.tech.save()
        self.assertEqual(self.auth_client(token).get(ME).status_code, 401)

    def test_expired_token_is_rejected_and_deleted(self):
        token = self.login().json()["token"]
        self.age_token(self.tech, hours=12)  # exactly at expiry counts as expired
        response = self.auth_client(token).get(ME)
        self.assertEqual(response.status_code, 401)
        self.assertIn("expired", response.json()["detail"])
        self.assertFalse(Token.objects.filter(key=token).exists())

    def test_token_just_before_expiry_still_works(self):
        token = self.login().json()["token"]
        self.age_token(self.tech, hours=11.9)
        self.assertEqual(self.auth_client(token).get(ME).status_code, 200)

    @override_settings(TOKEN_TTL_HOURS=1)
    def test_ttl_is_configurable(self):
        token = self.login().json()["token"]
        self.age_token(self.tech, hours=2)
        self.assertEqual(self.auth_client(token).get(ME).status_code, 401)


class LogoutTests(AuthTestBase):
    def test_logout_deletes_token_and_it_stops_working(self):
        token = self.login().json()["token"]
        client = self.auth_client(token)
        self.assertEqual(client.post(LOGOUT).status_code, 204)
        self.assertFalse(Token.objects.filter(key=token).exists())
        self.assertEqual(client.get(ME).status_code, 401)

    def test_logout_without_token_is_401(self):
        self.assertEqual(self.client.post(LOGOUT).status_code, 401)

    def test_logout_only_affects_the_callers_token(self):
        other = User.objects.create_user(username="other", password=PASSWORD)
        mine = self.login().json()["token"]
        theirs = self.login(username="other").json()["token"]
        self.auth_client(mine).post(LOGOUT)
        self.assertEqual(self.auth_client(theirs).get(ME).status_code, 200)

    def test_can_log_in_again_after_logout(self):
        token = self.login().json()["token"]
        self.auth_client(token).post(LOGOUT)
        new = self.login().json()["token"]
        self.assertNotEqual(token, new)
        self.assertEqual(self.auth_client(new).get(ME).status_code, 200)

    def test_get_not_allowed(self):
        token = self.login().json()["token"]
        self.assertEqual(self.auth_client(token).get(LOGOUT).status_code, 405)


class SecureByDefaultTests(AuthTestBase):
    def test_health_stays_public(self):
        self.assertEqual(self.client.get("/health/").status_code, 200)

    def test_api_responses_are_json_only(self):
        response = self.client.get(ME, HTTP_ACCEPT="text/html")
        self.assertEqual(response.status_code, 406)
