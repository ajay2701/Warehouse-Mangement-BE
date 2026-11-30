"""HTTP tests for GET /api/locations/ (map) and GET /api/locations/<code>/ (one cell)."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from warehouse.services.grid import create_warehouse, resize_warehouse
from warehouse.services.stock import load_pallet, unload_pallet

MAP = "/api/locations/"


def cell_url(code):
    return f"/api/locations/{code}/"


class LocationApiBase(APITestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.users = {role: User.objects.create_user(username=role, password="x", role=role) for role in Role.values}
        self.client = self.client_for(Role.AUDITOR)  # read-only role on purpose

    def client_for(self, role):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=self.users[role])[0].key}")
        return client

    def load(self, code, n=1, user=None, warehouse=None):
        return load_pallet(
            user=user or self.users[Role.TECHNICIAN], warehouse=warehouse or self.w, location_code=code,
            pallet_number=f"PAL-{n}", barcode=f"BC-{n}", product_name=f"Product {n}", quantity=n,
        )

    def get_map(self, client=None, **params):
        response = (client or self.client).get(MAP, params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def cells_by_code(self, body):
        return {c["code"]: c for c in body["cells"]}


class MapAccessTests(LocationApiBase):
    def test_every_role_can_read(self):
        for role in Role.values:
            with self.subTest(role=role):
                self.assertEqual(self.client_for(role).get(MAP).status_code, 200)

    def test_no_token_401(self):
        self.assertEqual(APIClient().get(MAP).status_code, 401)

    def test_read_only(self):
        for method in ("post", "put", "patch", "delete"):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(MAP).status_code, 405)


class MapShapeTests(LocationApiBase):
    def test_warehouse_dimensions(self):
        body = self.get_map()
        self.assertEqual(body["warehouse"], {"id": self.w.pk, "name": "Main", "rows": 5, "columns": 5})

    def test_one_entry_per_cell_in_row_major_order(self):
        cells = self.get_map()["cells"]
        self.assertEqual(len(cells), 25)
        self.assertEqual([(c["row"], c["column"]) for c in cells], [(r, c) for r in range(1, 6) for c in range(1, 6)])
        self.assertEqual([c["code"] for c in cells[:6]], ["A1", "B1", "C1", "D1", "E1", "A2"])

    def test_cell_fields(self):
        cell = self.cells_by_code(self.get_map())["C4"]
        self.assertEqual(cell, {
            "code": "C4", "row": 4, "column": 3, "column_label": "C",
            "is_transfer_point": False, "state": "free", "pallet": None,
        })

    def test_transfer_point_state(self):
        cells = self.get_map()["cells"]
        self.assertEqual([c["code"] for c in cells if c["state"] == "transfer_point"], ["A1"])

    def test_empty_warehouse_summary(self):
        self.assertEqual(self.get_map()["summary"], {"storage_total": 24, "occupied": 0, "free": 24})


class MapStockTests(LocationApiBase):
    def test_occupied_cell_has_pallet_details(self):
        pallet = self.load("B3", n=7)
        cell = self.cells_by_code(self.get_map())["B3"]
        self.assertEqual(cell["state"], "occupied")
        self.assertEqual(cell["pallet"]["id"], pallet.pk)
        self.assertEqual(
            {k: cell["pallet"][k] for k in ("pallet_number", "barcode", "product_name", "quantity", "loaded_by")},
            {"pallet_number": "PAL-7", "barcode": "BC-7", "product_name": "Product 7", "quantity": 7, "loaded_by": "technician"},
        )
        self.assertIsNotNone(cell["pallet"]["loaded_at"])

    def test_loaded_by_is_whoever_loaded_it(self):
        self.load("B3", user=self.users[Role.ADMIN])
        self.assertEqual(self.cells_by_code(self.get_map())["B3"]["pallet"]["loaded_by"], "admin")

    def test_summary_counts(self):
        for n, code in enumerate(["B1", "C2", "D3"], start=1):
            self.load(code, n=n)
        self.assertEqual(self.get_map()["summary"], {"storage_total": 24, "occupied": 3, "free": 21})

    def test_unloaded_pallet_frees_the_cell(self):
        pallet = self.load("B3")
        unload_pallet(user=self.users[Role.TECHNICIAN], pallet_id=pallet.pk)
        cell = self.cells_by_code(self.get_map())["B3"]
        self.assertEqual((cell["state"], cell["pallet"]), ("free", None))

    def test_pallet_details_hide_internal_fields(self):
        self.load("B3")
        pallet = self.cells_by_code(self.get_map())["B3"]["pallet"]
        self.assertEqual(
            set(pallet), {"id", "pallet_number", "barcode", "product_name", "quantity", "loaded_at", "loaded_by"},
        )

    def test_other_warehouse_stock_not_shown(self):
        other = create_warehouse("East", rows=3, columns=3)
        self.load("B2", warehouse=other)
        body = self.get_map(warehouse=self.w.pk)
        self.assertEqual(body["summary"]["occupied"], 0)
        self.assertEqual(len(body["cells"]), 25)

    def test_query_count_does_not_grow_with_stock(self):
        # No N+1: 1 pallet and 12 pallets cost the same number of queries.
        # (With 0 pallets it is one fewer: Django skips the movements prefetch
        # when there is nothing to prefetch.)
        def count_queries():
            with CaptureQueriesContext(connection) as ctx:
                self.get_map()
            return ctx.captured_queries

        storage = [c for c in self.cells_by_code(self.get_map()) if c != "A1"]
        self.load(storage[0], n=1)
        one = count_queries()
        for n, code in enumerate(storage[1:12], start=2):
            self.load(code, n=n)
        twelve = count_queries()
        self.assertEqual(len(twelve), len(one), [q["sql"][:80] for q in twelve])
        # token+user (one join), warehouse, cells, pallets, LOAD movements.
        self.assertEqual(len(one), 5, [q["sql"][:90] for q in one])


class MapFlexibleGridTests(LocationApiBase):
    def test_added_column_appears(self):
        resize_warehouse(self.w, rows=5, columns=6)
        body = self.get_map()
        self.assertEqual((body["warehouse"]["columns"], len(body["cells"])), (6, 30))
        self.assertIn("F5", self.cells_by_code(body))
        self.assertEqual(body["summary"]["storage_total"], 29)

    def test_removed_column_disappears(self):
        resize_warehouse(self.w, rows=5, columns=4)
        body = self.get_map()
        self.assertEqual(len(body["cells"]), 20)
        self.assertNotIn("E1", self.cells_by_code(body))

    def test_wide_non_square_grid_labels(self):
        wide = create_warehouse("Wide", rows=2, columns=30)
        body = self.get_map(warehouse=wide.pk)
        self.assertEqual(len(body["cells"]), 60)
        labels = [c["column_label"] for c in body["cells"] if c["row"] == 1]
        self.assertEqual(labels[25:], ["Z", "AA", "AB", "AC", "AD"])


class MapWarehouseParamTests(LocationApiBase):
    def test_explicit_warehouse(self):
        other = create_warehouse("East", rows=3, columns=4)
        body = self.get_map(warehouse=other.pk)
        self.assertEqual((body["warehouse"]["name"], len(body["cells"])), ("East", 12))

    def test_several_warehouses_need_param(self):
        create_warehouse("East", rows=3, columns=3)
        response = self.client.get(MAP)
        self.assertEqual((response.status_code, response.json()["code"]), (400, "required"))

    def test_invalid_param(self):
        for value in ("abc", "0", "-1", "1.5", ""):
            with self.subTest(value=value):
                response = self.client.get(MAP, {"warehouse": value})
                self.assertEqual((response.status_code, response.json()["code"]), (400, "invalid"))

    def test_unknown_warehouse(self):
        response = self.client.get(MAP, {"warehouse": 999})
        self.assertEqual((response.status_code, response.json()["code"]), (400, "not_found"))


class CellDetailTests(LocationApiBase):
    def test_occupied_cell(self):
        pallet = self.load("B3", n=4)
        response = self.client.get(cell_url("B3"))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["code"], body["state"], body["pallet"]["id"]), ("B3", "occupied", pallet.pk))
        self.assertEqual(body["pallet"]["loaded_by"], "technician")

    def test_same_shape_as_map_entry(self):
        self.load("B3")
        self.assertEqual(self.client.get(cell_url("B3")).json(), self.cells_by_code(self.get_map())["B3"])

    def test_free_cell(self):
        body = self.client.get(cell_url("D2")).json()
        self.assertEqual((body["state"], body["pallet"]), ("free", None))

    def test_transfer_point(self):
        self.assertEqual(self.client.get(cell_url("A1")).json()["state"], "transfer_point")

    def test_code_is_case_insensitive(self):
        self.assertEqual(self.client.get(cell_url("c5")).json()["code"], "C5")

    def test_unknown_code_404(self):
        for code in ("Z9", "F1", "A6", "hello"):
            with self.subTest(code=code):
                response = self.client.get(cell_url(code))
                self.assertEqual(response.status_code, 404)
                self.assertEqual((response.json()["code"], response.json()["field"]), ("not_found", "location"))

    def test_retired_cell_404(self):
        resize_warehouse(self.w, rows=5, columns=4)
        self.assertEqual(self.client.get(cell_url("E1")).status_code, 404)

    def test_cell_in_other_warehouse(self):
        other = create_warehouse("East", rows=3, columns=3)
        self.load("C3", warehouse=other)
        body = self.client.get(cell_url("C3"), {"warehouse": other.pk}).json()
        self.assertEqual(body["state"], "occupied")
        main = self.client.get(cell_url("C3"), {"warehouse": self.w.pk}).json()
        self.assertEqual(main["state"], "free")

    def test_every_role_can_read_no_token_cannot(self):
        for role in Role.values:
            with self.subTest(role=role):
                self.assertEqual(self.client_for(role).get(cell_url("B2")).status_code, 200)
        self.assertEqual(APIClient().get(cell_url("B2")).status_code, 401)
