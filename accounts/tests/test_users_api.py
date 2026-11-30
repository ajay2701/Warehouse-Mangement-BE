"""HTTP tests for GET/POST /api/users/ (user administration, admins only)."""

from unittest import mock

from django.core.cache import cache
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from accounts.serializers import UserCreateSerializer

URL = "/api/users/"
LOGIN = "/api/auth/login/"
STRONG = "correct-horse-battery-1"


class UsersApiBase(APITestCase):
    def setUp(self):
        cache.clear()  # login throttle counters
        self.users = {role: User.objects.create_user(username=role, password=STRONG, role=role) for role in Role.values}
        self.client = self.client_for(Role.ADMIN)

    def client_for(self, role):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=self.users[role])[0].key}")
        return client

    def create(self, expected=201, **overrides):
        body = {"username": "new.user", "password": STRONG, "role": Role.TECHNICIAN, **overrides}
        body = {k: v for k, v in body.items() if v is not None}  # None = leave the field out
        response = self.client.post(URL, body, format="json")
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def assert_field_error(self, body, field):
        self.assertEqual((body["code"], body["field"]), ("invalid", field), body)
        self.assertIn(field, body["errors"])


class UserAccessTests(UsersApiBase):
    def test_admin_can_list_and_create(self):
        self.assertEqual(self.client.get(URL).status_code, 200)
        self.create()

    def test_other_roles_403_and_nothing_created(self):
        for role in (Role.AUDITOR, Role.TECHNICIAN):
            with self.subTest(role=role):
                client = self.client_for(role)
                self.assertEqual(client.get(URL).status_code, 403)
                response = client.post(URL, {"username": "x1", "password": STRONG, "role": "admin"}, format="json")
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["detail"], "Only admins can manage users.")
        self.assertFalse(User.objects.filter(username="x1").exists())

    def test_no_token_401(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)
        self.assertEqual(APIClient().post(URL, {}, format="json").status_code, 401)

    def test_deactivated_admin_401(self):
        client = self.client_for(Role.ADMIN)
        User.objects.filter(pk=self.users[Role.ADMIN].pk).update(is_active=False)
        self.assertEqual(client.get(URL).status_code, 401)

    def test_other_methods_405(self):
        for method in ("put", "patch", "delete"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(URL).status_code, 405)


class UserListTests(UsersApiBase):
    def test_fields_and_no_password(self):
        entry = next(u for u in self.client.get(URL).json()["users"] if u["username"] == "technician")
        self.assertEqual(
            set(entry), {"id", "username", "role", "role_label", "is_active", "last_login", "date_joined"},
        )
        self.assertEqual((entry["role"], entry["role_label"], entry["is_active"]), ("technician", "Technician", True))
        self.assertNotIn("pbkdf2", self.client.get(URL).content.decode())  # no hash anywhere

    def test_ordered_by_username_and_includes_inactive(self):
        User.objects.create_user(username="aaron", password=STRONG, is_active=False)
        users = self.client.get(URL).json()["users"]
        self.assertEqual([u["username"] for u in users], ["aaron", "admin", "auditor", "technician"])
        self.assertFalse(users[0]["is_active"])

    def test_last_login_filled_after_login(self):
        self.client.post(LOGIN, {"username": "auditor", "password": STRONG}, format="json")
        users = {u["username"]: u for u in self.client.get(URL).json()["users"]}
        self.assertIsNotNone(users["auditor"]["last_login"])
        self.assertIsNone(users["technician"]["last_login"])

    def test_query_count_fixed(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(URL)
            return len(ctx.captured_queries)

        before = count()
        for i in range(10):
            User.objects.create_user(username=f"bulk{i}", password=STRONG)
        self.assertEqual(count(), before)


class UserCreateTests(UsersApiBase):
    def test_created_user_shape(self):
        body = self.create(username="dock.worker", role=Role.AUDITOR)
        user = User.objects.get(username="dock.worker")
        self.assertEqual(body, {
            "id": user.pk, "username": "dock.worker", "role": "auditor", "role_label": "Auditor",
            "is_active": True, "last_login": None, "date_joined": body["date_joined"],
        })

    def test_every_role(self):
        for i, role in enumerate(Role.values):
            with self.subTest(role=role):
                self.assertEqual(self.create(username=f"user{i}", role=role)["role"], role)
                self.assertEqual(User.objects.get(username=f"user{i}").role, role)

    def test_password_is_hashed_and_new_user_can_log_in(self):
        self.create(username="dock.worker")
        user = User.objects.get(username="dock.worker")
        self.assertNotEqual(user.password, STRONG)
        self.assertTrue(user.check_password(STRONG))
        response = self.client.post(LOGIN, {"username": "dock.worker", "password": STRONG}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["role"], "technician")

    def test_no_token_until_first_login(self):
        self.create(username="dock.worker")
        self.assertFalse(Token.objects.filter(user__username="dock.worker").exists())

    def test_extra_fields_ignored(self):
        # Mass assignment: only username, password and role can be set.
        self.create(username="sneaky", is_superuser=True, is_staff=True, is_active=False, id=9999)
        user = User.objects.get(username="sneaky")
        self.assertEqual((user.is_superuser, user.is_staff, user.is_active), (False, False, True))
        self.assertNotEqual(user.pk, 9999)

    def test_spaces_in_password_are_kept(self):
        password = "  " + STRONG + "  "
        self.create(username="spacey", password=password)
        user = User.objects.get(username="spacey")
        self.assertTrue(user.check_password(password))
        self.assertFalse(user.check_password(STRONG))


class UsernameRuleTests(UsersApiBase):
    def test_duplicate(self):
        self.assert_field_error(self.create(expected=400, username="auditor"), "username")

    def test_duplicate_other_case(self):
        body = self.create(expected=400, username="AUDITOR")
        self.assert_field_error(body, "username")
        self.assertEqual(body["errors"]["username"], ["A user with that username already exists."])
        self.assertEqual(User.objects.filter(username__iexact="auditor").count(), 1)

    def test_duplicate_rejected_before_any_insert(self):
        # The pre-check, not the database backstop, handles the normal case: no
        # INSERT is attempted (and no password is hashed for nothing).
        with CaptureQueriesContext(connection) as ctx:
            self.create(expected=400, username="Auditor")
        self.assertFalse([q for q in ctx.captured_queries if q["sql"].upper().startswith("INSERT")])

    def test_surrounding_spaces_trimmed(self):
        self.assertEqual(self.create(username="  padded  ")["username"], "padded")

    def test_allowed_and_disallowed_characters(self):
        for i, name in enumerate(("a.b", "a-b", "a_b", "a+b", "a@b", "user9")):
            with self.subTest(name=name):
                self.create(username=name)
        for name in ("has space", "a/b", "a;b", "<script>"):
            with self.subTest(name=name):
                self.assert_field_error(self.create(expected=400, username=name), "username")

    def test_length_limit_from_model(self):
        self.create(username="u" * 150)
        self.assert_field_error(self.create(expected=400, username="v" * 151), "username")

    def test_missing_or_blank(self):
        for value in (None, "", "   "):
            with self.subTest(value=value):
                self.assert_field_error(self.create(expected=400, username=value), "username")

    def test_database_rejects_case_duplicate(self):
        # The backstop when two requests pass the check at the same time.
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(username="Technician", password=STRONG)

    def test_race_reported_as_duplicate_not_500(self):
        # Simulate the other request committing right after our duplicate check
        # passed (outside our savepoint, as a separate request would be).
        real_check = UserCreateSerializer.validate_username

        def check_then_other_admin_wins(serializer, value):
            value = real_check(serializer, value)
            User.objects.create_user(username=value.upper(), password=STRONG)
            return value

        with mock.patch.object(UserCreateSerializer, "validate_username", check_then_other_admin_wins):
            body = self.create(expected=400, username="racer")
        self.assert_field_error(body, "username")
        self.assertEqual(list(User.objects.filter(username__iexact="racer").values_list("username", flat=True)), ["RACER"])


class RoleRuleTests(UsersApiBase):
    def test_unknown_role(self):
        for role in ("superuser", "ADMIN", "", 1):
            with self.subTest(role=role):
                self.assert_field_error(self.create(expected=400, role=role), "role")

    def test_role_required(self):
        self.assert_field_error(self.create(expected=400, role=None), "role")
        self.assertFalse(User.objects.filter(username="new.user").exists())


class PasswordRuleTests(UsersApiBase):
    """The rules come from AUTH_PASSWORD_VALIDATORS in settings, not from this code."""

    def test_weak_passwords_rejected(self):
        cases = {
            "too short": "x7#kq",
            "too common": "password",
            "all numbers": "804719265331",
            "like the username": "new.user1",
        }
        for reason, password in cases.items():
            with self.subTest(reason=reason):
                self.assert_field_error(self.create(expected=400, password=password), "password")
        self.assertFalse(User.objects.filter(username="new.user").exists())

    def test_every_failure_reported(self):
        messages = self.create(expected=400, password="1234")["errors"]["password"]
        self.assertGreaterEqual(len(messages), 3)  # short, common, numeric

    def test_missing_or_blank(self):
        for value in (None, ""):
            with self.subTest(value=value):
                self.assert_field_error(self.create(expected=400, password=value), "password")

    def test_password_never_echoed(self):
        body = self.create(expected=400, password="1234")
        self.assertNotIn("1234", str(body))
        self.assertNotIn("password", self.create(username="ok.user"))


class ErrorShapeTests(UsersApiBase):
    def test_shape(self):
        body = self.create(expected=400, username="auditor")
        self.assertEqual(set(body), {"detail", "code", "field", "errors"})
        self.assertTrue(body["detail"].startswith("username:"))

    def test_non_object_body(self):
        response = self.client.post(URL, ["not", "an", "object"], format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()), {"detail", "code", "field", "errors"})
