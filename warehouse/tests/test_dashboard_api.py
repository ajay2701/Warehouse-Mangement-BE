"""
HTTP tests for GET /api/dashboard/.

"Now" is frozen at NOW, so day boundaries are exact and results reproducible.
Day offsets: 0 = today (2026-11-28), -1 = yesterday, ... -6 = the oldest day.
"""

from datetime import datetime, timedelta, timezone as dt_timezone
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from warehouse.models import Pallet
from warehouse.selectors import day_measure_points
from warehouse.services.grid import create_warehouse, resize_warehouse, storage_capacity
from warehouse.services.stock import load_pallet, unload_pallet

URL = "/api/dashboard/"
NOW = datetime(2026, 11, 28, 15, 0, tzinfo=dt_timezone.utc)


def at(day_offset, hour=12, minute=0, second=0, microsecond=0):
    """A UTC moment on the day `day_offset` days from today."""
    day = NOW.date() + timedelta(days=day_offset)
    return datetime(day.year, day.month, day.day, hour, minute, second, microsecond, tzinfo=dt_timezone.utc)


class DashboardBase(APITestCase):
    def setUp(self):
        patcher = mock.patch("django.utils.timezone.now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.w = create_warehouse("Main", rows=5, columns=5, now=NOW - timedelta(days=30))
        self.users = {role: User.objects.create_user(username=role, password="x", role=role) for role in Role.values}
        self.client = self.client_for(Role.AUDITOR)
        self.n = 0

    def client_for(self, role):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=self.users[role])[0].key}")
        return client

    def stay(self, code, loaded, unloaded=None, warehouse=None):
        """A pallet in `code` from `loaded` until `unloaded` (None = still in stock)."""
        self.n += 1
        tech = self.users[Role.TECHNICIAN]
        pallet = load_pallet(
            user=tech, warehouse=warehouse or self.w, location_code=code, pallet_number=f"P{self.n}",
            barcode=f"B{self.n}", product_name="Widgets", quantity=self.n, now=loaded,
        )
        if unloaded:
            unload_pallet(user=tech, pallet_id=pallet.pk, now=unloaded)
        return pallet

    def get(self, client=None, **params):
        response = (client or self.client).get(URL, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def occupied_by_day(self, **params):
        return [d["occupied"] for d in self.get(**params)["history"]]

    def capacity_by_day(self, **params):
        return [d["capacity"] for d in self.get(**params)["history"]]


class DashboardAccessTests(DashboardBase):
    def test_auditor_and_admin(self):
        for role in (Role.AUDITOR, Role.ADMIN):
            with self.subTest(role=role):
                self.assertEqual(self.client_for(role).get(URL).status_code, 200)

    def test_technician_403(self):
        self.assertEqual(self.client_for(Role.TECHNICIAN).get(URL).status_code, 403)

    def test_no_token_401(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)

    def test_read_only(self):
        self.assertEqual(self.client.post(URL).status_code, 405)


class DashboardShapeTests(DashboardBase):
    def test_top_level_keys(self):
        body = self.get()
        self.assertEqual(set(body), {"warehouse", "time_zone", "generated_at", "current", "history", "activity", "pallets"})
        self.assertEqual(body["time_zone"], "UTC")

    def test_seven_consecutive_days_ending_today(self):
        history = self.get()["history"]
        self.assertEqual(
            [d["date"] for d in history],
            ["2026-11-22", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27", "2026-11-28"],
        )

    def test_measured_at_is_end_of_day_and_now_for_today(self):
        history = self.get()["history"]
        self.assertEqual(history[0]["measured_at"], "2026-11-22T23:59:59.999999Z")
        self.assertEqual(history[-1]["measured_at"], "2026-11-28T15:00:00Z")

    def test_empty_warehouse(self):
        body = self.get()
        self.assertEqual(body["current"], {"capacity": 24, "occupied": 0, "free": 24, "occupancy_percent": 0.0})
        self.assertEqual({(d["capacity"], d["occupied"], d["free"]) for d in body["history"]}, {(24, 0, 24)})
        self.assertEqual(body["pallets"], [])
        self.assertEqual(body["activity"], {"loads": 0, "unloads": 0})


class DailyValueTests(DashboardBase):
    """The rules in DESIGN.md §6, one test each."""

    def test_pallet_still_in_stock_counts_from_its_load_day(self):
        self.stay("B2", loaded=at(-3))
        self.assertEqual(self.occupied_by_day(), [0, 0, 0, 1, 1, 1, 1])

    def test_loaded_and_unloaded_same_day_not_counted(self):
        self.stay("B2", loaded=at(-2, hour=10), unloaded=at(-2, hour=15))
        self.assertEqual(self.occupied_by_day(), [0] * 7)

    def test_unloaded_yesterday_counts_until_the_day_before(self):
        self.stay("B2", loaded=at(-5), unloaded=at(-1, hour=9))
        self.assertEqual(self.occupied_by_day(), [0, 1, 1, 1, 1, 0, 0])

    def test_load_at_last_microsecond_of_day_counts_that_day(self):
        self.stay("B2", loaded=at(-2, hour=23, minute=59, second=59, microsecond=999999))
        self.assertEqual(self.occupied_by_day(), [0, 0, 0, 0, 1, 1, 1])

    def test_load_at_midnight_counts_from_the_new_day(self):
        self.stay("B2", loaded=at(-1, hour=0))
        self.assertEqual(self.occupied_by_day(), [0, 0, 0, 0, 0, 1, 1])

    def test_unload_at_last_microsecond_not_counted_that_day(self):
        # measured_at is 23:59:59.999999; a pallet unloaded exactly then is gone.
        self.stay("B2", loaded=at(-3), unloaded=at(-2, hour=23, minute=59, second=59, microsecond=999999))
        self.assertEqual(self.occupied_by_day(), [0, 0, 0, 1, 0, 0, 0])

    def test_pallet_older_than_the_window(self):
        self.stay("B2", loaded=at(-20))
        self.assertEqual(self.occupied_by_day(), [1] * 7)

    def test_loaded_later_today_not_counted_yet(self):
        # A future timestamp today (after NOW) is not present at NOW.
        self.stay("B2", loaded=NOW + timedelta(hours=2))
        self.assertEqual(self.occupied_by_day()[-1], 0)

    def test_cell_reused_on_the_same_day(self):
        self.stay("B2", loaded=at(-4), unloaded=at(-2, hour=8))
        self.stay("B2", loaded=at(-2, hour=9))
        self.assertEqual(self.occupied_by_day(), [0, 0, 1, 1, 1, 1, 1])

    def test_free_is_capacity_minus_occupied(self):
        for i, code in enumerate(["B1", "C1", "D1"]):
            self.stay(code, loaded=at(-i))
        for day in self.get()["history"]:
            self.assertEqual(day["free"], day["capacity"] - day["occupied"])


class CapacityHistoryTests(DashboardBase):
    def test_column_added_today(self):
        resize_warehouse(self.w, rows=5, columns=6, now=NOW - timedelta(hours=1))
        self.assertEqual(self.capacity_by_day(), [24, 24, 24, 24, 24, 24, 29])

    def test_column_removed_yesterday(self):
        resize_warehouse(self.w, rows=5, columns=4, now=at(-1, hour=10))
        self.assertEqual(self.capacity_by_day(), [24, 24, 24, 24, 24, 19, 19])

    def test_row_added_then_removed_inside_the_window(self):
        resize_warehouse(self.w, rows=6, columns=5, now=at(-4))
        resize_warehouse(self.w, rows=5, columns=5, now=at(-2))
        self.assertEqual(self.capacity_by_day(), [24, 24, 29, 29, 24, 24, 24])

    def test_warehouse_created_inside_the_window(self):
        new = create_warehouse("New", rows=2, columns=3, now=at(-2))
        self.assertEqual(self.capacity_by_day(warehouse=new.pk), [0, 0, 0, 0, 5, 5, 5])

    def test_single_cell_warehouse_has_no_capacity(self):
        tiny = create_warehouse("Tiny", rows=1, columns=1, now=at(-10))
        body = self.get(warehouse=tiny.pk)
        self.assertEqual(body["current"], {"capacity": 0, "occupied": 0, "free": 0, "occupancy_percent": 0.0})


class ConsistencyTests(DashboardBase):
    def test_today_equals_current_and_the_map(self):
        self.stay("B2", loaded=at(-3))
        self.stay("C3", loaded=at(-1), unloaded=at(0, hour=9))
        self.stay("D4", loaded=at(0, hour=8))
        body = self.get()
        today = body["history"][-1]
        current = body["current"]
        self.assertEqual((today["capacity"], today["occupied"], today["free"]),
                         (current["capacity"], current["occupied"], current["free"]))
        summary = self.client.get("/api/locations/").json()["summary"]
        self.assertEqual((summary["storage_total"], summary["occupied"]), (current["capacity"], current["occupied"]))

    def test_history_agrees_with_the_model_querysets(self):
        # The dashboard repeats the present_at/active rules inside one aggregate.
        # Cross-check every day against the original queryset methods, so the
        # two can never drift apart unnoticed.
        resize_warehouse(self.w, rows=5, columns=6, now=at(-3))
        self.stay("B2", loaded=at(-6), unloaded=at(-2, hour=14))
        self.stay("C2", loaded=at(-4, hour=23, minute=30))
        self.stay("F5", loaded=at(-2), unloaded=at(-2, hour=20))
        self.stay("F1", loaded=at(-1))
        history = self.get()["history"]
        for (day, measured_at), entry in zip(day_measure_points(7, NOW), history):
            with self.subTest(day=day):
                expected = Pallet.objects.filter(location__warehouse=self.w).present_at(measured_at).count()
                self.assertEqual(entry["occupied"], expected)
                self.assertEqual(entry["capacity"], storage_capacity(self.w, measured_at))

    def test_current_percent(self):
        for code in ("B1", "C1", "D1"):
            self.stay(code, loaded=at(-1))
        self.assertEqual(self.get()["current"]["occupancy_percent"], 12.5)  # 3 / 24


class TimeZoneTests(DashboardBase):
    @override_settings(TIME_ZONE="Asia/Kolkata")  # UTC+05:30
    def test_days_follow_time_zone(self):
        # 20:00 UTC on 11-25 is 01:30 on 11-26 in Kolkata; unloaded 07:30 the same local day.
        self.stay("B2", loaded=at(-3, hour=20), unloaded=at(-2, hour=2))
        body = self.get()
        self.assertEqual(body["time_zone"], "Asia/Kolkata")
        self.assertEqual(body["history"][0]["measured_at"], "2026-11-22T23:59:59.999999+05:30")
        self.assertEqual([d["occupied"] for d in body["history"]], [0] * 7)  # same local day

    def test_same_pallet_counts_in_utc(self):
        # In UTC that pallet is present at the end of 11-25.
        self.stay("B2", loaded=at(-3, hour=20), unloaded=at(-2, hour=2))
        self.assertEqual(self.occupied_by_day(), [0, 0, 0, 1, 0, 0, 0])

    @override_settings(TIME_ZONE="America/New_York")
    def test_dst_change_inside_the_window(self):
        # New York switched from EDT to EST on 2026-11-01; use a window spanning it.
        with mock.patch("django.utils.timezone.now", return_value=datetime(2026, 11, 3, 15, tzinfo=dt_timezone.utc)):
            points = day_measure_points(7)
        # Days before the change end at 23:59:59.999999 EDT (-4), after it EST (-5).
        self.assertEqual(points[0][1].utcoffset(), timedelta(hours=-4))   # 2026-10-28
        self.assertEqual(points[-2][1].utcoffset(), timedelta(hours=-5))  # 2026-11-02
        # Every past day still ends exactly 1 µs before local midnight, so the
        # 25-hour day (11-01) is neither skipped nor counted twice.
        tz = points[0][1].tzinfo
        for day, measured_at in points[:-1]:
            local_next = (measured_at + timedelta(microseconds=1)).astimezone(tz)
            self.assertEqual((local_next.date(), local_next.hour, local_next.minute), (day + timedelta(days=1), 0, 0))
        self.assertEqual(len({p[0] for p in points}), 7)


class ActivityAndTableTests(DashboardBase):
    def test_activity_counts_only_the_window(self):
        self.stay("B2", loaded=at(-10), unloaded=at(-9))  # before the window
        self.stay("B3", loaded=at(-8), unloaded=at(-3))   # LOAD before, UNLOAD inside
        self.stay("B4", loaded=at(-6, hour=0))            # first instant of the window
        self.stay("B5", loaded=at(-1), unloaded=at(0, hour=9))
        self.assertEqual(self.get()["activity"], {"loads": 2, "unloads": 2})

    def test_pallet_table_is_current_stock_in_map_order(self):
        self.stay("C3", loaded=at(-1))
        self.stay("B1", loaded=at(-2))
        self.stay("D2", loaded=at(-3), unloaded=at(-1))
        rows = self.get()["pallets"]
        self.assertEqual([r["location"] for r in rows], ["B1", "C3"])  # row 1 before row 3
        self.assertEqual(
            set(rows[0]), {"id", "location", "pallet_number", "barcode", "product_name", "quantity", "loaded_at", "loaded_by"},
        )
        self.assertEqual(rows[0]["loaded_by"], "technician")

    def test_other_warehouse_excluded(self):
        other = create_warehouse("East", rows=3, columns=3, now=at(-30))
        self.stay("B2", loaded=at(-2), warehouse=other)
        body = self.get(warehouse=self.w.pk)
        self.assertEqual((body["current"]["occupied"], body["pallets"], body["activity"]["loads"]), (0, [], 0))


class DaysParamTests(DashboardBase):
    def test_days_one_is_just_today(self):
        self.assertEqual([d["date"] for d in self.get(days=1)["history"]], ["2026-11-28"])

    def test_days_thirty(self):
        history = self.get(days=30)["history"]
        self.assertEqual((len(history), history[0]["date"]), (30, "2026-10-30"))

    def test_invalid_days(self):
        for value in ("0", "91", "-1", "abc", "7.5", ""):
            with self.subTest(value=value):
                response = self.client.get(URL, {"days": value})
                self.assertEqual((response.status_code, response.json()["field"]), (400, "days"))

    def test_query_count_independent_of_days_and_stock(self):
        def count(**params):
            with CaptureQueriesContext(connection) as ctx:
                self.get(**params)
            return len(ctx.captured_queries)

        self.stay("B2", loaded=at(-1))
        baseline = count(days=7)
        self.assertEqual(count(days=90), baseline)
        for i, code in enumerate(["C2", "D2", "E2", "B3", "C3"]):
            self.stay(code, loaded=at(-i))
        self.assertEqual(count(days=7), baseline)


class WindowStartTests(DashboardBase):
    def test_utc(self):
        from warehouse.selectors import window_start
        self.assertEqual(window_start(7, NOW), datetime(2026, 11, 22, tzinfo=dt_timezone.utc))
        self.assertEqual(window_start(1, NOW), datetime(2026, 11, 28, tzinfo=dt_timezone.utc))

    @override_settings(TIME_ZONE="Asia/Kolkata")
    def test_local_midnight(self):
        from warehouse.selectors import window_start
        self.assertEqual(window_start(7, NOW).isoformat(), "2026-11-22T00:00:00+05:30")
