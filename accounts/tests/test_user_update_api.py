"""Tests for GET/PATCH /api/users/<id>/ (role change, deactivate, reactivate)."""

import threading
import unittest

from django.core.cache import cache
from django.db import connection
from django.test import TransactionTestCase
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from accounts.services import UserAdminError, update_user
from warehouse.models import StockMovement
from warehouse.services.grid import create_warehouse
from warehouse.services.stock import load_pallet

LOGIN = "/api/auth/login/"
ME = "/api/auth/me/"
PASSWORD = "correct-horse-battery-1"


def url(user_or_id):
    return f"/api/users/{getattr(user_or_id, 'pk', user_or_id)}/"


class UserUpdateBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.users = {role: User.objects.create_user(username=role, password=PASSWORD, role=role) for role in Role.values}
        self.admin = self.users[Role.ADMIN]
        self.tech = self.users[Role.TECHNICIAN]
        self.client = self.client_for(self.admin)

    def client_for(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=user)[0].key}")
        return client

    def patch(self, target, expected=200, client=None, **body):
        response = (client or self.client).patch(url(target), body, format="json")
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def login(self, username, password=PASSWORD):
        return APIClient().post(LOGIN, {"username": username, "password": password}, format="json")


class AccessTests(UserUpdateBase):
    def test_non_admins_403_and_nothing_changes(self):
        for role in (Role.AUDITOR, Role.TECHNICIAN):
            with self.subTest(role=role):
                client = self.client_for(self.users[role])
                self.assertEqual(client.get(url(self.tech)).status_code, 403)
                self.patch(self.admin, expected=403, client=client, role=Role.AUDITOR)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, Role.ADMIN)

    def test_no_token_401(self):
        self.assertEqual(APIClient().patch(url(self.tech), {"role": "auditor"}, format="json").status_code, 401)

    def test_no_delete_or_put(self):
        # Users are deactivated, never deleted (their movements must keep a user).
        for method in ("delete", "put", "post"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(url(self.tech)).status_code, 405)
        self.assertTrue(User.objects.filter(pk=self.tech.pk).exists())


class DetailTests(UserUpdateBase):
    def test_get(self):
        body = self.client.get(url(self.tech)).json()
        self.assertEqual((body["id"], body["username"], body["role"]), (self.tech.pk, "technician", "technician"))
        self.assertNotIn("password", body)

    def test_unknown_404(self):
        for user_id in (999999, 2**63):  # 2**63 is beyond the id column's range
            with self.subTest(user_id=user_id):
                response = self.client.get(url(user_id))
                self.assertEqual((response.status_code, response.json()["code"]), (404, "not_found"))
                body = self.patch(user_id, expected=404, role=Role.AUDITOR)
                self.assertEqual(body["code"], "not_found")

    def test_non_numeric_id_404(self):
        self.assertEqual(self.client.get("/api/users/abc/").status_code, 404)


class RoleChangeTests(UserUpdateBase):
    def test_every_role_change(self):
        for role in (Role.AUDITOR, Role.ADMIN, Role.TECHNICIAN):
            with self.subTest(role=role):
                self.assertEqual(self.patch(self.tech, role=role)["role"], role)
                self.tech.refresh_from_db()
                self.assertEqual(self.tech.role, role)

    def test_applies_to_the_next_request_with_the_same_token(self):
        # Permissions are read per request, so no re-login is needed.
        # An empty load body is 400 when allowed (bad input) and 403 when not.
        tech_client = self.client_for(self.tech)
        self.assertEqual(tech_client.post("/api/pallets/", {}, format="json").status_code, 400)
        self.assertEqual(tech_client.get("/api/dashboard/").status_code, 403)
        self.patch(self.tech, role=Role.AUDITOR)
        self.assertEqual(tech_client.post("/api/pallets/", {}, format="json").status_code, 403)
        self.assertNotEqual(tech_client.get("/api/dashboard/").status_code, 403)

    def test_capabilities_follow_role_immediately(self):
        tech_client = self.client_for(self.tech)
        self.patch(self.tech, role=Role.AUDITOR)
        self.assertEqual(tech_client.get(ME).json()["capabilities"],
                         {"operate_stock": False, "view_dashboard": True, "manage_users": False})
        self.assertEqual(tech_client.post("/api/pallets/", {}, format="json").status_code, 403)

    def test_role_change_keeps_token(self):
        key = Token.objects.get_or_create(user=self.tech)[0].key
        self.patch(self.tech, role=Role.AUDITOR)
        self.assertTrue(Token.objects.filter(key=key).exists())

    def test_demoting_another_admin(self):
        other = User.objects.create_user(username="admin2", password=PASSWORD, role=Role.ADMIN)
        self.assertEqual(self.patch(other, role=Role.AUDITOR)["role"], "auditor")

    def test_demoted_superuser_loses_admin_site_flags(self):
        boss = User.objects.create_superuser(username="boss", password=PASSWORD)
        self.patch(boss, role=Role.TECHNICIAN)
        boss.refresh_from_db()
        self.assertEqual((boss.role, boss.is_staff, boss.is_superuser), (Role.TECHNICIAN, False, False))

    def test_superuser_keeps_flags_when_role_stays_admin(self):
        boss = User.objects.create_superuser(username="boss", password=PASSWORD)
        self.patch(boss, is_active=True)
        boss.refresh_from_db()
        self.assertEqual((boss.is_staff, boss.is_superuser), (True, True))

    def test_invalid_role(self):
        for role in ("superuser", "", None, 3):
            with self.subTest(role=role):
                body = self.patch(self.tech, expected=400, role=role)
                self.assertEqual(body["field"], "role")
        self.tech.refresh_from_db()
        self.assertEqual(self.tech.role, Role.TECHNICIAN)


class DeactivateTests(UserUpdateBase):
    def test_deactivate_logs_out_and_blocks_login(self):
        tech_client = self.client_for(self.tech)
        self.assertEqual(tech_client.get(ME).status_code, 200)
        self.assertFalse(self.patch(self.tech, is_active=False)["is_active"])
        self.assertFalse(Token.objects.filter(user=self.tech).exists())
        self.assertEqual(tech_client.get(ME).status_code, 401)         # old token is gone
        self.assertEqual(self.login("technician").status_code, 401)    # can't get a new one

    def test_deactivated_user_still_listed_with_history_kept(self):
        w = create_warehouse("Main", rows=5, columns=5)
        load_pallet(user=self.tech, warehouse=w, location_code="B2", pallet_number="P1",
                    barcode="B1", product_name="Widgets", quantity=1)
        self.patch(self.tech, is_active=False)
        listed = {u["username"]: u for u in self.client.get("/api/users/").json()["users"]}
        self.assertFalse(listed["technician"]["is_active"])
        self.assertEqual(StockMovement.objects.filter(performed_by=self.tech).count(), 1)

    def test_deactivating_twice_is_fine(self):
        self.patch(self.tech, is_active=False)
        self.assertFalse(self.patch(self.tech, is_active=False)["is_active"])

    def test_reactivate_needs_fresh_login(self):
        self.patch(self.tech, is_active=False)
        self.assertTrue(self.patch(self.tech, is_active=True)["is_active"])
        self.assertFalse(Token.objects.filter(user=self.tech).exists())
        self.assertEqual(self.login("technician").status_code, 200)

    def test_role_and_active_together(self):
        body = self.patch(self.tech, role=Role.AUDITOR, is_active=False)
        self.assertEqual((body["role"], body["is_active"]), ("auditor", False))

    def test_deactivate_another_admin(self):
        other = User.objects.create_user(username="admin2", password=PASSWORD, role=Role.ADMIN)
        other_client = self.client_for(other)
        self.patch(other, is_active=False)
        self.assertEqual(other_client.get("/api/users/").status_code, 401)

    def test_invalid_is_active(self):
        for value in ("maybe", None, [], {}):
            with self.subTest(value=value):
                self.assertEqual(self.patch(self.tech, expected=400, is_active=value)["field"], "is_active")
        self.tech.refresh_from_db()
        self.assertTrue(self.tech.is_active)


class SelfProtectionTests(UserUpdateBase):
    def test_cannot_deactivate_self(self):
        body = self.patch(self.admin, expected=400, is_active=False)
        self.assertEqual((body["code"], body["field"]), ("self_deactivate", "is_active"))
        self.assertEqual(body["errors"], {"is_active": ["You can't deactivate your own account."]})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)
        self.assertTrue(Token.objects.filter(user=self.admin).exists())

    def test_cannot_demote_self(self):
        for role in (Role.AUDITOR, Role.TECHNICIAN):
            with self.subTest(role=role):
                body = self.patch(self.admin, expected=400, role=role)
                self.assertEqual((body["code"], body["field"]), ("self_demote", "role"))
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, Role.ADMIN)

    def test_refused_combo_changes_nothing(self):
        # A valid part (is_active=True) must not be saved when another part is refused.
        self.patch(self.admin, expected=400, role=Role.AUDITOR, is_active=True)
        self.admin.refresh_from_db()
        self.assertEqual(self.admin.role, Role.ADMIN)

    def test_harmless_self_updates_allowed(self):
        body = self.patch(self.admin, role=Role.ADMIN, is_active=True)
        self.assertEqual((body["role"], body["is_active"]), ("admin", True))


class InputTests(UserUpdateBase):
    def test_empty_body_400(self):
        body = self.patch(self.tech, expected=400)
        self.assertEqual(body["field"], "non_field_errors")

    def test_username_and_password_not_changeable_here(self):
        self.patch(self.tech, expected=400, username="renamed", password="new-horse-battery-9")
        self.tech.refresh_from_db()
        self.assertEqual(self.tech.username, "technician")
        self.assertTrue(self.tech.check_password(PASSWORD))

    def test_extra_fields_ignored_alongside_valid_ones(self):
        self.patch(self.tech, role=Role.AUDITOR, is_superuser=True, is_staff=True)
        self.tech.refresh_from_db()
        self.assertEqual((self.tech.is_superuser, self.tech.is_staff), (False, False))


class ServiceTests(UserUpdateBase):
    """The service re-checks the actor itself, for callers other than the API."""

    def test_non_admin_actor_refused(self):
        with self.assertRaises(UserAdminError) as ctx:
            update_user(actor=self.tech, user_id=self.users[Role.AUDITOR].pk, role=Role.ADMIN)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("forbidden", 403))

    def test_actor_demoted_since_their_request_started(self):
        # The `actor` object is stale; the service must read the current row.
        stale_admin = User.objects.get(pk=self.admin.pk)
        User.objects.filter(pk=self.admin.pk).update(role=Role.AUDITOR)
        with self.assertRaises(UserAdminError) as ctx:
            update_user(actor=stale_admin, user_id=self.tech.pk, is_active=False)
        self.assertEqual(ctx.exception.code, "forbidden")
        self.tech.refresh_from_db()
        self.assertTrue(self.tech.is_active)

    def test_actor_deactivated_since_their_request_started(self):
        stale_admin = User.objects.get(pk=self.admin.pk)
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        with self.assertRaises(UserAdminError):
            update_user(actor=stale_admin, user_id=self.tech.pk, role=Role.ADMIN)


@unittest.skipUnless(connection.vendor == "postgresql", "real races need Postgres row locks")
class RealMutualDemotionRaceTests(TransactionTestCase):
    """Two admins demote (or deactivate) each other at the same instant."""

    def race(self, **change):
        a = User.objects.create_user(username="admin_a", password="x", role=Role.ADMIN)
        b = User.objects.create_user(username="admin_b", password="x", role=Role.ADMIN)
        pairs = [(a, b), (b, a)]
        start = threading.Barrier(2)
        results = [None, None]

        def worker(i):
            actor, target = pairs[i]
            try:
                start.wait()
                results[i] = update_user(actor=actor, user_id=target.pk, **change)
            except Exception as exc:  # asserted on below
                results[i] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        wins = [r for r in results if isinstance(r, User)]
        refused = [r for r in results if isinstance(r, UserAdminError)]
        self.assertEqual((len(wins), len(refused)), (1, 1), results)
        self.assertEqual(refused[0].code, "forbidden")
        return User.objects.filter(role=Role.ADMIN, is_active=True).count()

    def test_mutual_demotion_leaves_one_admin(self):
        self.assertEqual(self.race(role=Role.AUDITOR), 1)

    def test_mutual_deactivation_leaves_one_admin(self):
        self.assertEqual(self.race(is_active=False), 1)
