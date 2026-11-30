"""Tests for POST /api/users/<id>/password/ (admin reset, and an admin's own change)."""

from django.core.cache import cache
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from accounts.services import UserAdminError, set_password

LOGIN = "/api/auth/login/"
OLD = "correct-horse-battery-1"
NEW = "purple-lantern-river-7"


def url(user_or_id):
    return f"/api/users/{getattr(user_or_id, 'pk', user_or_id)}/password/"


class PasswordApiBase(APITestCase):
    def setUp(self):
        cache.clear()  # login throttle counters
        self.users = {role: User.objects.create_user(username=role, password=OLD, role=role) for role in Role.values}
        self.admin = self.users[Role.ADMIN]
        self.tech = self.users[Role.TECHNICIAN]
        self.client = self.client_for(self.admin)

    def client_for(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=user)[0].key}")
        return client

    def post(self, target, expected=204, client=None, **body):
        response = (client or self.client).post(url(target), body, format="json")
        self.assertEqual(response.status_code, expected, response.content)
        return response.json() if response.content else None

    def login(self, username, password):
        return APIClient().post(LOGIN, {"username": username, "password": password}, format="json").status_code


class AccessTests(PasswordApiBase):
    def test_non_admins_403_and_password_unchanged(self):
        for role in (Role.AUDITOR, Role.TECHNICIAN):
            with self.subTest(role=role):
                self.post(self.users[role], expected=403, client=self.client_for(self.users[role]),
                          password=NEW, current_password=OLD)  # not even their own
                self.post(self.admin, expected=403, client=self.client_for(self.users[role]), password=NEW)
        for user in self.users.values():
            user.refresh_from_db()
            self.assertTrue(user.check_password(OLD))

    def test_no_token_401(self):
        self.assertEqual(APIClient().post(url(self.tech), {"password": NEW}, format="json").status_code, 401)

    def test_only_post(self):
        for method in ("get", "put", "patch", "delete"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(url(self.tech)).status_code, 405)

    def test_unknown_user_404(self):
        for user_id in (999999, 2**63):
            with self.subTest(user_id=user_id):
                self.assertEqual(self.post(user_id, expected=404, password=NEW)["code"], "not_found")


class ResetOtherUserTests(PasswordApiBase):
    def test_old_stops_working_new_works(self):
        self.assertIsNone(self.post(self.tech, password=NEW))  # 204, empty body
        self.assertEqual(self.login("technician", OLD), 401)
        self.assertEqual(self.login("technician", NEW), 200)

    def test_stored_hashed(self):
        self.post(self.tech, password=NEW)
        self.tech.refresh_from_db()
        self.assertNotIn(NEW, self.tech.password)
        self.assertTrue(self.tech.check_password(NEW))

    def test_their_sessions_are_logged_out(self):
        tech_client = self.client_for(self.tech)
        self.post(self.tech, password=NEW)
        self.assertEqual(tech_client.get("/api/auth/me/").status_code, 401)
        self.assertFalse(Token.objects.filter(user=self.tech).exists())

    def test_admin_stays_logged_in_after_resetting_someone_else(self):
        self.post(self.tech, password=NEW)
        self.assertEqual(self.client.get("/api/users/").status_code, 200)

    def test_no_current_password_needed_for_others(self):
        self.post(self.tech, password=NEW)  # the admin doesn't know theirs

    def test_current_password_ignored_for_others(self):
        self.post(self.tech, password=NEW, current_password="whatever")
        self.assertEqual(self.login("technician", NEW), 200)

    def test_another_admin(self):
        other = User.objects.create_user(username="admin2", password=OLD, role=Role.ADMIN)
        self.post(other, password=NEW)
        self.assertEqual(self.login("admin2", NEW), 200)

    def test_inactive_user_allowed_and_stays_inactive(self):
        User.objects.filter(pk=self.tech.pk).update(is_active=False)
        self.post(self.tech, password=NEW)
        self.tech.refresh_from_db()
        self.assertFalse(self.tech.is_active)
        self.assertTrue(self.tech.check_password(NEW))
        self.assertEqual(self.login("technician", NEW), 401)  # still can't log in until reactivated

    def test_only_password_changes(self):
        self.post(self.tech, password=NEW, role="admin", is_active=False, username="x")
        self.tech.refresh_from_db()
        self.assertEqual((self.tech.username, self.tech.role, self.tech.is_active), ("technician", "technician", True))

    def test_spaces_kept(self):
        self.post(self.tech, password=f"  {NEW}  ")
        self.assertEqual(self.login("technician", f"  {NEW}  "), 200)
        self.assertEqual(self.login("technician", NEW), 401)

    def test_same_password_again_allowed(self):
        # Django's default validators don't forbid reuse; the tokens are still revoked.
        self.post(self.tech, password=OLD)
        self.assertEqual(self.login("technician", OLD), 200)


class OwnPasswordTests(PasswordApiBase):
    def test_needs_current_password(self):
        for current in (None, "", "wrong-password-123"):
            with self.subTest(current=current):
                body = {"password": NEW} if current is None else {"password": NEW, "current_password": current}
                response = self.client.post(url(self.admin), body, format="json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual((response.json()["code"], response.json()["field"]), ("wrong_password", "current_password"))
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password(OLD))

    def test_with_current_password(self):
        self.post(self.admin, password=NEW, current_password=OLD)
        self.assertEqual(self.login("admin", NEW), 200)
        self.assertEqual(self.login("admin", OLD), 401)

    def test_own_token_revoked_too(self):
        self.post(self.admin, password=NEW, current_password=OLD)
        self.assertEqual(self.client.get("/api/users/").status_code, 401)

    def test_wrong_current_checked_before_strength(self):
        # Don't hint about the new password's quality to someone who doesn't know the old one.
        body = self.post(self.admin, expected=400, password="1", current_password="nope")
        self.assertEqual(body["code"], "wrong_password")


class StrengthTests(PasswordApiBase):
    def test_weak_rejected_and_nothing_changes(self):
        tech_client = self.client_for(self.tech)
        cases = {"too short": "x7#kq", "too common": "password", "all numbers": "804719265331",
                 "like the username": "technician1"}
        for reason, password in cases.items():
            with self.subTest(reason=reason):
                body = self.post(self.tech, expected=400, password=password)
                self.assertEqual((body["code"], body["field"]), ("invalid", "password"))
        self.tech.refresh_from_db()
        self.assertTrue(self.tech.check_password(OLD))
        self.assertEqual(tech_client.get("/api/auth/me/").status_code, 200)  # not logged out

    def test_similarity_uses_the_target_not_the_admin(self):
        # "technician1" is fine for the auditor, but too similar for the technician.
        self.post(self.users[Role.AUDITOR], password="technician-99x")
        self.post(self.tech, expected=400, password="technician1")

    def test_every_failure_listed(self):
        body = self.post(self.tech, expected=400, password="1234")
        self.assertGreaterEqual(len(body["errors"]["password"]), 3)
        self.assertEqual(body["detail"], body["errors"]["password"][0])
        self.assertNotIn("1234", str(body))

    def test_missing_blank_or_too_long(self):
        for value in (None, "", "a" * 129):
            with self.subTest(value=value):
                body = {} if value is None else {"password": value}
                response = self.client.post(url(self.tech), body, format="json")
                self.assertEqual((response.status_code, response.json()["field"]), (400, "password"))


class ServiceTests(PasswordApiBase):
    def test_actor_demoted_meanwhile_refused(self):
        stale_admin = User.objects.get(pk=self.admin.pk)
        User.objects.filter(pk=self.admin.pk).update(role=Role.AUDITOR)
        with self.assertRaises(UserAdminError) as ctx:
            set_password(actor=stale_admin, user_id=self.tech.pk, password=NEW)
        self.assertEqual(ctx.exception.code, "forbidden")
        self.tech.refresh_from_db()
        self.assertTrue(self.tech.check_password(OLD))
