"""Tests for `python manage.py seed_demo`."""

import os
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest import mock

from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from accounts.models import Role, User
from warehouse.management.commands.seed_demo import SAMPLE_PLAN
from warehouse.models import Location, MovementType, Pallet, Shuttle, StockMovement, Warehouse
from warehouse.services.grid import create_warehouse
from warehouse.services.stock import load_pallet

ENV = {
    "EVAL_ADMIN_USERNAME": "demo_admin", "EVAL_ADMIN_PASSWORD": "test-only-admin-pw-1",
    "EVAL_AUDITOR_USERNAME": "demo_auditor", "EVAL_AUDITOR_PASSWORD": "test-only-auditor-pw-1",
    "EVAL_TECHNICIAN_USERNAME": "demo_technician", "EVAL_TECHNICIAN_PASSWORD": "test-only-tech-pw-1",
}
NOW = datetime(2026, 11, 28, 15, 0, tzinfo=dt_timezone.utc)
EXPECTED_OCCUPIED = [2, 4, 5, 5, 7, 6, 6]  # end of each day, oldest first (documented in the command)


class SeedBase(TestCase):
    def setUp(self):
        cache.clear()  # login throttle

    def seed(self, env=None, now=NOW):
        """Run the command with a frozen clock and the given environment. Returns (stdout, stderr)."""
        out, err = StringIO(), StringIO()
        with mock.patch.dict(os.environ, env or ENV, clear=False), \
                mock.patch("django.utils.timezone.now", return_value=now):
            call_command("seed_demo", stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def login(self, username, password):
        response = APIClient().post("/api/auth/login/", {"username": username, "password": password}, format="json")
        return response.status_code, response.json()

    def dashboard(self, now=NOW):
        _, body = self.login("demo_auditor", ENV["EVAL_AUDITOR_PASSWORD"])
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {body['token']}")
        with mock.patch("django.utils.timezone.now", return_value=now):
            response = client.get("/api/dashboard/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def counts(self):
        return {
            "warehouses": Warehouse.objects.count(), "locations": Location.objects.count(),
            "shuttles": Shuttle.objects.count(), "users": User.objects.count(),
            "pallets": Pallet.objects.count(), "movements": StockMovement.objects.count(),
        }


class EnvironmentTests(SeedBase):
    def test_each_missing_variable_named_and_nothing_written(self):
        for name in ENV:
            with self.subTest(name=name):
                env = {k: v for k, v in ENV.items() if k != name}
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(CommandError) as ctx:
                        call_command("seed_demo", stdout=StringIO())
                self.assertIn(name, str(ctx.exception))
                self.assertEqual(self.counts(), dict.fromkeys(self.counts(), 0))

    def test_all_missing_listed_together(self):
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaises(CommandError) as ctx:
            call_command("seed_demo", stdout=StringIO())
        for name in ENV:
            self.assertIn(name, str(ctx.exception))

    def test_blank_counts_as_missing(self):
        with self.assertRaises(CommandError) as ctx:
            self.seed({**ENV, "EVAL_AUDITOR_PASSWORD": "   "})
        self.assertIn("EVAL_AUDITOR_PASSWORD", str(ctx.exception))

    def test_invalid_username(self):
        with self.assertRaises(CommandError) as ctx:
            self.seed({**ENV, "EVAL_ADMIN_USERNAME": "demo admin"})
        self.assertIn("EVAL_ADMIN_USERNAME", str(ctx.exception))
        self.assertEqual(User.objects.count(), 0)

    def test_usernames_must_differ_ignoring_case(self):
        with self.assertRaises(CommandError):
            self.seed({**ENV, "EVAL_AUDITOR_USERNAME": "DEMO_ADMIN"})

    def test_passwords_never_printed(self):
        out, err = self.seed()
        for key, value in ENV.items():
            if key.endswith("PASSWORD"):
                self.assertNotIn(value, out + err)

    def test_password_not_trimmed_and_not_strength_checked(self):
        # The organizer chooses these values; the seed must accept them as given.
        self.seed({**ENV, "EVAL_TECHNICIAN_PASSWORD": " x1 "})
        self.assertEqual(self.login("demo_technician", " x1 ")[0], 200)
        self.assertEqual(self.login("demo_technician", "x1")[0], 401)


class FreshDatabaseTests(SeedBase):
    def setUp(self):
        super().setUp()
        self.out, self.err = self.seed()

    def test_warehouse_and_shuttle(self):
        w = Warehouse.objects.get(name="Main")
        self.assertEqual((w.rows, w.columns), (5, 5))
        self.assertEqual(w.locations.count(), 25)
        self.assertEqual(list(w.locations.filter(is_transfer_point=True).values_list("code", flat=True)), ["A1"])
        shuttle = Shuttle.objects.get()
        self.assertEqual((shuttle.identifier, shuttle.warehouse), ("SH-01", w))

    def test_users_can_log_in_with_their_roles(self):
        for role, prefix in (("admin", "EVAL_ADMIN"), ("auditor", "EVAL_AUDITOR"), ("technician", "EVAL_TECHNICIAN")):
            with self.subTest(role=role):
                status, body = self.login(ENV[f"{prefix}_USERNAME"], ENV[f"{prefix}_PASSWORD"])
                self.assertEqual((status, body["user"]["role"]), (200, role))
        self.assertFalse(User.objects.filter(is_superuser=True).exists())

    def test_dashboard_shows_the_documented_history(self):
        body = self.dashboard()
        self.assertEqual([d["occupied"] for d in body["history"]], EXPECTED_OCCUPIED)
        self.assertEqual({d["capacity"] for d in body["history"]}, {24})
        self.assertEqual(body["activity"], {"loads": 10, "unloads": 4})
        self.assertEqual(body["current"]["occupied"], 6)
        self.assertEqual(
            sorted(p["pallet_number"] for p in body["pallets"]),
            sorted(s.number for s in SAMPLE_PLAN if s.unloaded is None),
        )

    def test_history_ends_in_the_current_stock(self):
        # Today's point is "now", so it equals the live map.
        body = self.dashboard()
        self.assertEqual(body["history"][-1]["occupied"], body["current"]["occupied"])

    def test_movements_are_real_and_attributed(self):
        loads = StockMovement.objects.filter(movement_type=MovementType.LOAD)
        unloads = StockMovement.objects.filter(movement_type=MovementType.UNLOAD)
        self.assertEqual((loads.count(), unloads.count()), (10, 4))
        self.assertEqual(set(loads.values_list("performed_by__username", flat=True)), {"demo_technician"})
        self.assertEqual(set(unloads.values_list("performed_by__username", flat=True)), {"demo_admin"})

    def test_all_sample_times_are_in_the_past_window(self):
        times = StockMovement.objects.values_list("created_at", flat=True)
        self.assertTrue(all(NOW - timedelta(days=7) < t < NOW for t in times))

    def test_reports_what_it_did(self):
        self.assertIn("Warehouse Main: created", self.out)
        self.assertIn("Sample history: 10 pallets", self.out)
        self.assertEqual(self.err, "")


class ReproducibleShapeTests(SeedBase):
    """The chart has the same shape whenever and wherever the seed runs."""

    def history_for(self, now):
        self.seed(now=now)
        return [d["occupied"] for d in self.dashboard(now=now)["history"]]

    def test_just_after_midnight(self):
        self.assertEqual(self.history_for(datetime(2026, 11, 28, 0, 5, tzinfo=dt_timezone.utc)), EXPECTED_OCCUPIED)

    def test_just_before_midnight(self):
        self.assertEqual(self.history_for(datetime(2026, 11, 28, 23, 55, tzinfo=dt_timezone.utc)), EXPECTED_OCCUPIED)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_other_time_zone(self):
        self.assertEqual(self.history_for(NOW), EXPECTED_OCCUPIED)

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_local_date_ahead_of_utc_date(self):
        # 20:00 UTC on the 28th is 01:30 on the 29th in Kolkata: "today" is the 29th.
        self.assertEqual(self.history_for(datetime(2026, 11, 28, 20, 0, tzinfo=dt_timezone.utc)), EXPECTED_OCCUPIED)

    @override_settings(TIME_ZONE="America/New_York")
    def test_local_date_behind_utc_date(self):
        # 02:00 UTC on the 28th is 21:00 on the 27th in New York.
        self.assertEqual(self.history_for(datetime(2026, 11, 28, 2, 0, tzinfo=dt_timezone.utc)), EXPECTED_OCCUPIED)

    @override_settings(TIME_ZONE="America/New_York")
    def test_week_with_a_daylight_saving_change(self):
        # Clocks went back on 1 Nov 2026 in New York, inside this window.
        self.assertEqual(self.history_for(datetime(2026, 11, 4, 18, 0, tzinfo=dt_timezone.utc)), EXPECTED_OCCUPIED)


class RerunTests(SeedBase):
    def test_second_run_changes_nothing(self):
        self.seed()
        before = self.counts()
        out, _ = self.seed()
        self.assertEqual(self.counts(), before)
        self.assertIn("Sample history: skipped", out)
        self.assertIn("up to date", out)

    def test_rerun_days_later_adds_nothing(self):
        self.seed()
        before = self.counts()
        self.seed(now=NOW + timedelta(days=3))
        self.assertEqual(self.counts(), before)

    def test_keeps_real_data(self):
        self.seed()
        other = User.objects.create_user(username="real_person", password="x", role=Role.AUDITOR)
        real = load_pallet(user=User.objects.get(username="demo_technician"), warehouse=Warehouse.objects.get(),
                           location_code="E5", pallet_number="REAL-1", barcode="REAL-BC", product_name="Real", quantity=1)
        self.seed()
        self.assertTrue(User.objects.filter(pk=other.pk).exists())
        self.assertTrue(Pallet.objects.filter(pk=real.pk, status="IN_STOCK").exists())
        self.assertEqual(Pallet.objects.count(), len(SAMPLE_PLAN) + 1)

    def test_history_not_added_to_a_warehouse_with_real_pallets(self):
        w = create_warehouse("Main", rows=5, columns=5, now=NOW - timedelta(days=30))
        tech = User.objects.create_user(username="someone", password="x", role=Role.TECHNICIAN)
        load_pallet(user=tech, warehouse=w, location_code="B1", pallet_number="REAL-1",
                    barcode="REAL-BC", product_name="Real", quantity=1, now=NOW - timedelta(days=1))
        out, _ = self.seed()
        self.assertEqual(list(Pallet.objects.values_list("pallet_number", flat=True)), ["REAL-1"])
        self.assertIn("skipped (the warehouse already has pallets)", out)

    def test_changed_password_updates_and_logs_out(self):
        self.seed()
        _, body = self.login("demo_admin", ENV["EVAL_ADMIN_PASSWORD"])
        new_env = {**ENV, "EVAL_ADMIN_PASSWORD": "rotated-admin-pw-2"}
        out, _ = self.seed(new_env)
        self.assertIn("demo_admin (admin): updated: password", out)
        self.assertEqual(self.login("demo_admin", ENV["EVAL_ADMIN_PASSWORD"])[0], 401)
        self.assertEqual(self.login("demo_admin", "rotated-admin-pw-2")[0], 200)
        self.assertFalse(Token.objects.filter(key=body["token"]).exists())

    def test_unchanged_password_keeps_sessions(self):
        self.seed()
        _, body = self.login("demo_auditor", ENV["EVAL_AUDITOR_PASSWORD"])
        self.seed()
        self.assertTrue(Token.objects.filter(key=body["token"]).exists())

    def test_restores_role_and_active_flag(self):
        self.seed()
        User.objects.filter(username="demo_technician").update(role=Role.AUDITOR, is_active=False)
        out, _ = self.seed()
        user = User.objects.get(username="demo_technician")
        self.assertEqual((user.role, user.is_active), (Role.TECHNICIAN, True))
        self.assertIn("updated: role, reactivated", out)

    def test_existing_user_in_other_case_renamed_not_duplicated(self):
        User.objects.create_user(username="Demo_Admin", password="old", role=Role.AUDITOR)
        self.seed()
        self.assertEqual(list(User.objects.filter(username__iexact="demo_admin").values_list("username", "role")),
                         [("demo_admin", "admin")])
        self.assertEqual(self.login("demo_admin", ENV["EVAL_ADMIN_PASSWORD"])[0], 200)

    def test_new_usernames_create_new_users_old_ones_kept(self):
        self.seed()
        self.seed({**ENV, "EVAL_AUDITOR_USERNAME": "inspector"})
        self.assertTrue(User.objects.filter(username="demo_auditor").exists())  # not deleted
        self.assertEqual(User.objects.get(username="inspector").role, Role.AUDITOR)

    def test_existing_shuttle_left_alone(self):
        self.seed()
        Shuttle.objects.update(battery_percent=12, status="CHARGING")
        self.seed()
        self.assertEqual(Shuttle.objects.values_list("battery_percent", "status").get(), (12, "CHARGING"))


class ExistingWarehouseTests(SeedBase):
    def test_different_size_left_unchanged_history_skipped_users_still_made(self):
        create_warehouse("Main", rows=3, columns=3, now=NOW - timedelta(days=30))  # no D5, E4 ...
        out, err = self.seed()
        w = Warehouse.objects.get()
        self.assertEqual((w.rows, w.columns, w.locations.count()), (3, 3, 9))
        self.assertIn("left unchanged", out)
        self.assertIn("Sample history: skipped", err)
        self.assertEqual((Pallet.objects.count(), StockMovement.objects.count()), (0, 0))  # nothing half-loaded
        self.assertEqual(User.objects.count(), 3)

    def test_cells_too_new_for_the_history(self):
        create_warehouse("Main", rows=5, columns=5, now=NOW - timedelta(hours=1))
        _, err = self.seed()
        self.assertIn("Sample history: skipped", err)
        self.assertEqual(Pallet.objects.count(), 0)
        self.assertEqual(self.login("demo_admin", ENV["EVAL_ADMIN_PASSWORD"])[0], 200)
