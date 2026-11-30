"""HTTP tests for GET /api/movements/ (the audit log)."""

from datetime import timedelta
from urllib.parse import parse_qs, urlparse

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from warehouse.models import StockMovement
from warehouse.services.grid import create_warehouse
from warehouse.services.stock import load_pallet, unload_pallet

URL = "/api/movements/"


class MovementApiBase(APITestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5, now=timezone.now() - timedelta(days=30))
        self.users = {role: User.objects.create_user(username=role, password="x", role=role) for role in Role.values}
        self.client = self.client_for(Role.AUDITOR)
        self.t0 = timezone.now() - timedelta(days=10)

    def client_for(self, role):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=self.users[role])[0].key}")
        return client

    def load(self, code="B2", number="PAL-1", at=None, user=None, warehouse=None):
        return load_pallet(
            user=user or self.users[Role.TECHNICIAN], warehouse=warehouse or self.w, location_code=code,
            pallet_number=number, barcode=f"BC-{number}", product_name="Widgets", quantity=3, now=at or self.t0,
        )

    def unload(self, pallet, at, user=None):
        return unload_pallet(user=user or self.users[Role.TECHNICIAN], pallet_id=pallet.pk, now=at)

    def cycles(self, n, code="B2", start=None):
        """n load+unload cycles in one cell, one minute apart → 2n movements, oldest first."""
        start = start or self.t0
        for i in range(n):
            pallet = self.load(code=code, number=f"P{i}", at=start + timedelta(minutes=2 * i))
            self.unload(pallet, at=start + timedelta(minutes=2 * i + 1))

    def get(self, client=None, **params):
        response = (client or self.client).get(URL, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def ids(self, body):
        return [m["id"] for m in body["results"]]


class MovementAccessTests(MovementApiBase):
    def test_auditor_and_admin_can_read(self):
        for role in (Role.AUDITOR, Role.ADMIN):
            with self.subTest(role=role):
                self.assertEqual(self.client_for(role).get(URL).status_code, 200)

    def test_technician_403(self):
        self.assertEqual(self.client_for(Role.TECHNICIAN).get(URL).status_code, 403)

    def test_no_token_401(self):
        self.assertEqual(APIClient().get(URL).status_code, 401)

    def test_read_only(self):
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(URL).status_code, 405)


class MovementShapeTests(MovementApiBase):
    def test_empty_log(self):
        body = self.get()
        self.assertEqual((body["results"], body["next"], body["previous"]), ([], None, None))

    def test_entry_fields(self):
        pallet = self.load(code="C3", number="PAL-9")
        entry = self.get()["results"][0]
        self.assertEqual(entry["type"], "LOAD")
        self.assertEqual(entry["performed_by"], "technician")
        self.assertEqual((entry["location"], entry["warehouse"]), ("C3", self.w.pk))
        self.assertEqual(entry["pallet"], {
            "id": pallet.pk, "pallet_number": "PAL-9", "barcode": "BC-PAL-9", "product_name": "Widgets", "quantity": 3,
        })
        self.assertEqual(set(entry), {"id", "type", "created_at", "performed_by", "location", "warehouse", "pallet"})

    def test_unload_entry_keeps_location_and_user(self):
        pallet = self.load(code="D4")
        self.unload(pallet, at=self.t0 + timedelta(hours=1), user=self.users[Role.ADMIN])
        latest = self.get()["results"][0]
        self.assertEqual((latest["type"], latest["location"], latest["performed_by"]), ("UNLOAD", "D4", "admin"))


class MovementOrderingTests(MovementApiBase):
    def test_newest_first(self):
        self.cycles(3)
        created = [m["created_at"] for m in self.get()["results"]]
        self.assertEqual(created, sorted(created, reverse=True))
        self.assertEqual(len(created), 6)

    def test_equal_timestamps_ordered_by_id(self):
        self.load(code="B2", number="A", at=self.t0)
        self.load(code="B3", number="B", at=self.t0)
        ids = self.ids(self.get())
        self.assertEqual(ids, sorted(ids, reverse=True))


class MovementFilterTests(MovementApiBase):
    def setUp(self):
        super().setUp()
        self.p1 = self.load(code="B2", number="PAL-1", at=self.t0)                                    # LOAD  t0
        self.unload(self.p1, at=self.t0 + timedelta(hours=1), user=self.users[Role.ADMIN])           # UNLOAD t0+1h
        self.p2 = self.load(code="C3", number="PAL-2", at=self.t0 + timedelta(hours=2))              # LOAD  t0+2h
        self.p1b = self.load(code="B2", number="pal-1", at=self.t0 + timedelta(hours=3))             # LOAD  t0+3h (2nd stay)

    def types_and_numbers(self, **params):
        return [(m["type"], m["pallet"]["pallet_number"]) for m in self.get(**params)["results"]]

    def test_type(self):
        self.assertEqual(self.types_and_numbers(type="UNLOAD"), [("UNLOAD", "PAL-1")])
        self.assertEqual(len(self.get(type="load")["results"]), 3)  # case-insensitive

    def test_pallet_id(self):
        self.assertEqual(self.types_and_numbers(pallet=self.p1.pk), [("UNLOAD", "PAL-1"), ("LOAD", "PAL-1")])

    def test_pallet_number_spans_stays_case_insensitively(self):
        self.assertEqual(len(self.get(pallet_number="PAL-1")["results"]), 3)  # two stays

    def test_location(self):
        self.assertEqual(len(self.get(location="b2")["results"]), 3)
        self.assertEqual(self.types_and_numbers(location="C3"), [("LOAD", "PAL-2")])

    def test_user(self):
        self.assertEqual(self.types_and_numbers(user="ADMIN"), [("UNLOAD", "PAL-1")])

    def test_warehouse(self):
        other = create_warehouse("East", rows=3, columns=3, now=self.t0 - timedelta(days=1))
        self.load(code="B2", number="EAST-1", warehouse=other, at=self.t0)
        self.assertEqual(self.types_and_numbers(warehouse=other.pk), [("LOAD", "EAST-1")])
        self.assertEqual(len(self.get(warehouse=self.w.pk)["results"]), 4)

    def test_since_inclusive_before_exclusive(self):
        t1, t2 = self.t0 + timedelta(hours=1), self.t0 + timedelta(hours=2)
        body = self.get(since=t1.isoformat(), before=t2.isoformat())
        self.assertEqual([m["type"] for m in body["results"]], ["UNLOAD"])  # t1 in, t2 out

    def test_date_only_since(self):
        # A bare date means midnight at the start of that day. Dates are taken from
        # the first/last movement, so the test holds whatever time of day it runs.
        first_day = self.t0.date()
        day_after_last = (self.t0 + timedelta(hours=3, days=1)).date()
        self.assertEqual(len(self.get(since=first_day.isoformat())["results"]), 4)
        self.assertEqual(self.get(since=day_after_last.isoformat())["results"], [])

    def test_filters_combine(self):
        self.assertEqual(self.types_and_numbers(location="B2", type="LOAD"), [("LOAD", "pal-1"), ("LOAD", "PAL-1")])

    def test_no_match_is_empty_not_error(self):
        self.assertEqual(self.get(user="nobody")["results"], [])

    def test_invalid_values_400(self):
        cases = {
            "type": "MOVE", "pallet": "abc", "warehouse": "0",
            "since": "not-a-date", "before": "2026-13-45",
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                response = self.client.get(URL, {field: value})
                self.assertEqual(response.status_code, 400)
                self.assertEqual((response.json()["code"], response.json()["field"]), ("invalid", field))

    def test_since_after_before_400(self):
        response = self.client.get(URL, {"since": "2026-02-01", "before": "2026-01-01"})
        self.assertEqual((response.status_code, response.json()["field"]), (400, "before"))

    def test_unknown_params_ignored(self):
        self.assertEqual(len(self.get(colour="red")["results"]), 4)


class MovementPaginationTests(MovementApiBase):
    def follow(self, body):
        """Fetch the page at body['next'] (an absolute URL including the cursor and filters)."""
        response = self.client.get(body["next"])
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_default_page_size_50_and_walk_all_pages(self):
        self.cycles(60)  # 120 movements
        body = self.get()
        self.assertEqual(len(body["results"]), 50)
        seen = self.ids(body)
        while body["next"]:
            body = self.follow(body)
            seen += self.ids(body)
        self.assertEqual(len(seen), 120)
        self.assertEqual(len(set(seen)), 120)
        self.assertEqual(seen, list(StockMovement.objects.order_by("-created_at", "-id").values_list("id", flat=True)))

    def test_page_size_param_and_cap(self):
        self.cycles(110)  # 220 movements
        self.assertEqual(len(self.get(page_size=10)["results"]), 10)
        self.assertEqual(len(self.get(page_size=1000)["results"]), 200)

    def test_next_link_keeps_filters(self):
        self.cycles(30)
        body = self.get(type="LOAD", page_size=10)
        query = parse_qs(urlparse(body["next"]).query)
        self.assertEqual((query["type"], query["page_size"]), (["LOAD"], ["10"]))
        self.assertTrue(all(m["type"] == "LOAD" for m in self.follow(body)["results"]))

    def test_pages_stable_while_new_rows_arrive(self):
        # The reason for cursor pagination: new rows at the top must not shift
        # older rows into the next page (no duplicates, no gaps).
        self.cycles(10)  # 20 movements
        first = self.get(page_size=10)
        self.cycles(3, code="C3", start=timezone.now() - timedelta(minutes=10))  # 6 newer rows
        second = self.follow(first)
        self.assertEqual(set(self.ids(first)) & set(self.ids(second)), set())
        expected_second = list(StockMovement.objects.order_by("-created_at", "-id").values_list("id", flat=True))[16:26]
        self.assertEqual(self.ids(second), expected_second)

    def test_previous_link(self):
        self.cycles(15)
        first = self.get(page_size=10)
        second = self.follow(first)
        back = self.client.get(second["previous"]).json()
        self.assertEqual(self.ids(back), self.ids(first))

    def test_invalid_cursor_404(self):
        self.assertEqual(self.client.get(URL, {"cursor": "garbage"}).status_code, 404)

    def test_query_count_independent_of_page_size(self):
        self.cycles(30)

        def count(size):
            with CaptureQueriesContext(connection) as ctx:
                self.get(page_size=size)
            return len(ctx.captured_queries)

        self.assertEqual(count(5), count(50))
