"""HTTP tests for GET /api/shuttles/."""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from warehouse.models import Shuttle, ShuttleStatus
from warehouse.services.grid import create_warehouse

URL = "/api/shuttles/"


class ShuttleApiBase(APITestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.users = {role: User.objects.create_user(username=role, password="x", role=role) for role in Role.values}
        self.client = self.client_for(Role.TECHNICIAN)

    def client_for(self, role):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=self.users[role])[0].key}")
        return client

    def add(self, identifier="SH-01", status=ShuttleStatus.IDLE, battery=80, warehouse=None):
        return Shuttle.objects.create(
            warehouse=warehouse or self.w, identifier=identifier, status=status, battery_percent=battery,
        )

    def get(self, **params):
        response = self.client.get(URL, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()


class ShuttleAccessTests(ShuttleApiBase):
    def test_every_role_can_read(self):
        self.add()
        for role in Role.values:
            with self.subTest(role=role):
                self.assertEqual(self.client_for(role).get(URL).status_code, 200)

    def test_no_token_401(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)

    def test_read_only(self):
        # The brief: status editing is not required, so no write methods exist.
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(URL).status_code, 405)


class ShuttleValueTests(ShuttleApiBase):
    def test_returns_stored_values(self):
        shuttle = self.add(identifier="SH-01", status=ShuttleStatus.CHARGING, battery=42)
        body = self.get()
        self.assertEqual(body["warehouse"]["name"], "Main")
        self.assertEqual(len(body["shuttles"]), 1)
        entry = body["shuttles"][0]
        self.assertEqual(
            {k: entry[k] for k in ("id", "identifier", "status", "status_label", "battery_percent")},
            {"id": shuttle.pk, "identifier": "SH-01", "status": "CHARGING", "status_label": "Charging", "battery_percent": 42},
        )
        self.assertEqual(parse_datetime(entry["updated_at"]), shuttle.updated_at)

    def test_every_status_has_a_label(self):
        for i, status in enumerate(ShuttleStatus):
            self.add(identifier=f"SH-{i}", status=status)
        labels = {s["status"]: s["status_label"] for s in self.get()["shuttles"]}
        self.assertEqual(labels, {s.value: s.label for s in ShuttleStatus})

    def test_battery_boundaries(self):
        self.add(identifier="SH-A", battery=0)
        self.add(identifier="SH-B", battery=100)
        self.assertEqual([s["battery_percent"] for s in self.get()["shuttles"]], [0, 100])

    def test_reflects_database_changes(self):
        # Values are read on every request, nothing is cached.
        shuttle = self.add(battery=80)
        before = self.get()["shuttles"][0]
        Shuttle.objects.filter(pk=shuttle.pk).update(
            battery_percent=15, status=ShuttleStatus.BUSY, updated_at=timezone.now() + timedelta(minutes=5),
        )
        after = self.get()["shuttles"][0]
        self.assertEqual((after["battery_percent"], after["status"]), (15, "BUSY"))
        self.assertGreater(parse_datetime(after["updated_at"]), parse_datetime(before["updated_at"]))

    def test_no_shuttle_is_empty_list(self):
        self.assertEqual(self.get()["shuttles"], [])

    def test_several_shuttles_ordered_by_identifier(self):
        for identifier in ("SH-03", "SH-01", "SH-02"):
            self.add(identifier=identifier)
        self.assertEqual([s["identifier"] for s in self.get()["shuttles"]], ["SH-01", "SH-02", "SH-03"])

    def test_only_this_warehouses_shuttles(self):
        other = create_warehouse("East", rows=2, columns=2)
        self.add(identifier="SH-01")
        self.add(identifier="EAST-1", warehouse=other)
        self.assertEqual([s["identifier"] for s in self.get(warehouse=self.w.pk)["shuttles"]], ["SH-01"])
        self.assertEqual([s["identifier"] for s in self.get(warehouse=other.pk)["shuttles"]], ["EAST-1"])

    def test_several_warehouses_need_param(self):
        create_warehouse("East", rows=2, columns=2)
        response = self.client.get(URL)
        self.assertEqual((response.status_code, response.json()["code"]), (400, "required"))

    def test_query_count_fixed(self):
        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.get()
            return len(ctx.captured_queries)

        self.add(identifier="SH-01")
        one = count()
        for i in range(2, 8):
            self.add(identifier=f"SH-0{i}")
        self.assertEqual(count(), one)
