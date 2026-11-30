"""Tests for the custom User model and its role rules."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase

from accounts.models import Role, User


class UserModelSetupTests(TestCase):
    def test_project_uses_custom_user_model(self):
        self.assertEqual(settings.AUTH_USER_MODEL, "accounts.User")
        self.assertIs(get_user_model(), User)

    def test_exactly_three_roles_exist(self):
        self.assertEqual(sorted(Role.values), ["admin", "auditor", "technician"])

    def test_str_is_username(self):
        user = User.objects.create_user(username="alice", password="x-secure-pass-123")
        self.assertEqual(str(user), "alice")


class RoleDefaultAndValidationTests(TestCase):
    def test_default_role_is_auditor_least_privilege(self):
        user = User.objects.create_user(username="newbie", password="x-secure-pass-123")
        self.assertEqual(user.role, Role.AUDITOR)

    def test_each_valid_role_can_be_saved(self):
        for role in Role.values:
            with self.subTest(role=role):
                user = User.objects.create_user(username=f"u_{role}", password="x-secure-pass-123", role=role)
                user.refresh_from_db()
                self.assertEqual(user.role, role)

    def test_database_rejects_invalid_role(self):
        # Bypasses Python validation entirely: only the DB CHECK constraint can stop this.
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create(username="hacker", role="superboss")

    def test_database_rejects_invalid_role_on_update(self):
        user = User.objects.create_user(username="bob", password="x-secure-pass-123")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(pk=user.pk).update(role="")

    def test_model_validation_rejects_invalid_role(self):
        # full_clean is what forms/admin use; gives a friendly error instead of a DB error.
        user = User(username="carol", role="manager")
        user.set_password("x-secure-pass-123")
        with self.assertRaises(ValidationError) as ctx:
            user.full_clean()
        self.assertIn("role", ctx.exception.message_dict)

    def test_role_is_case_sensitive(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create(username="dave", role="Admin")


class UsernameAndPasswordTests(TestCase):
    def test_username_is_unique(self):
        User.objects.create_user(username="sam", password="x-secure-pass-123")
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.create_user(username="sam", password="another-pass-456")

    def test_password_is_hashed_not_stored_raw(self):
        user = User.objects.create_user(username="erin", password="x-secure-pass-123")
        self.assertNotEqual(user.password, "x-secure-pass-123")
        self.assertTrue(user.check_password("x-secure-pass-123"))
        self.assertFalse(user.check_password("wrong-password"))

    def test_new_users_are_active(self):
        user = User.objects.create_user(username="fay", password="x-secure-pass-123")
        self.assertTrue(user.is_active)


class SuperuserTests(TestCase):
    def test_create_superuser_gets_admin_role(self):
        user = User.objects.create_superuser(username="root", password="x-secure-pass-123")
        self.assertEqual(user.role, Role.ADMIN)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_staff)

    def test_create_superuser_explicit_role_is_respected(self):
        # setdefault only fills the role in when the caller didn't pass one.
        user = User.objects.create_superuser(username="root2", password="x-secure-pass-123", role=Role.AUDITOR)
        self.assertEqual(user.role, Role.AUDITOR)

    def test_regular_create_user_is_not_staff_or_superuser(self):
        user = User.objects.create_user(username="plain", password="x-secure-pass-123", role=Role.ADMIN)
        # An app admin is not automatically a Django-admin-site superuser.
        self.assertFalse(user.is_superuser)
        self.assertFalse(user.is_staff)


class RoleHelperTests(TestCase):
    """Truth table: every role against every helper."""

    EXPECTED = {
        #                is_admin is_auditor is_technician can_operate_stock can_view_dashboard can_manage_users
        Role.ADMIN:      (True,    False,     False,        True,             True,              True),
        Role.AUDITOR:    (False,   True,      False,        False,            True,              False),
        Role.TECHNICIAN: (False,   False,     True,         True,             False,             False),
    }
    HELPERS = (
        "is_admin", "is_auditor", "is_technician",
        "can_operate_stock", "can_view_dashboard", "can_manage_users",
    )

    def test_role_helper_truth_table(self):
        for role, expected in self.EXPECTED.items():
            user = User(username=f"t_{role}", role=role)
            for helper, value in zip(self.HELPERS, expected):
                with self.subTest(role=role, helper=helper):
                    self.assertIs(getattr(user, helper), value)

    def test_every_role_is_covered_by_truth_table(self):
        self.assertEqual(set(self.EXPECTED), set(Role))
