"""
HTTP tests for POST /api/pallets/ and POST /api/pallets/<id>/unload/.

The service rules are tested in test_load_service / test_unload_service. Here
we test what the HTTP layer adds: routing, roles, status codes, the error
shape, JSON type coercion and the response body.
"""

from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient, APITestCase

from accounts.models import Role, User
from warehouse.models import Pallet, PalletStatus, StockMovement
from warehouse.services.grid import create_warehouse
from warehouse.services.stock import MAX_QUANTITY

MAX_BIGINT = 2**63 - 1  # largest value of the id column

LOAD = "/api/pallets/"


def unload_url(pallet_id):
    return f"/api/pallets/{pallet_id}/unload/"


VALID = {"location": "B2", "pallet_number": "PAL-001", "barcode": "BC-001", "product_name": "Widgets", "quantity": 10}
ERROR_KEYS = {"detail", "code", "field", "errors"}


class StockApiBase(APITestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.users = {
            role: User.objects.create_user(username=role, password="x", role=role) for role in Role.values
        }
        self.client = self.client_for(Role.TECHNICIAN)

    def client_for(self, role):
        client = APIClient()
        token = Token.objects.create(user=self.users[role])
        client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        return client

    def load(self, client=None, **overrides):
        body = {**VALID, **overrides}
        return (client or self.client).post(LOAD, body, format="json")

    def assertError(self, response, status, code, field=None):
        self.assertEqual(response.status_code, status, response.content)
        body = response.json()
        self.assertEqual(set(body), ERROR_KEYS)
        self.assertEqual(body["code"], code)
        self.assertEqual(body["field"], field)
        self.assertTrue(body["detail"])
        if field:
            self.assertIn(field, body["errors"])
        return body

    def assertNothingWritten(self):
        self.assertEqual(Pallet.objects.count(), 0)
        self.assertEqual(StockMovement.objects.count(), 0)


class LoadApiSuccessTests(StockApiBase):
    def test_201_with_pallet_body(self):
        response = self.load()
        self.assertEqual(response.status_code, 201)
        body = response.json()
        pallet = Pallet.objects.get()
        self.assertEqual(body["id"], pallet.pk)
        self.assertEqual(
            {k: body[k] for k in ("pallet_number", "barcode", "product_name", "quantity", "status", "location", "warehouse")},
            {"pallet_number": "PAL-001", "barcode": "BC-001", "product_name": "Widgets", "quantity": 10,
             "status": "IN_STOCK", "location": "B2", "warehouse": self.w.pk},
        )
        self.assertIsNotNone(body["loaded_at"])
        self.assertIsNone(body["unloaded_at"])

    def test_movement_records_the_logged_in_user(self):
        self.load()
        self.assertEqual(StockMovement.objects.get().performed_by, self.users[Role.TECHNICIAN])

    def test_admin_can_load(self):
        self.assertEqual(self.load(self.client_for(Role.ADMIN)).status_code, 201)

    def test_quantity_as_numeric_string_accepted(self):
        response = self.load(quantity="7")
        self.assertEqual((response.status_code, response.json()["quantity"]), (201, 7))

    def test_whitespace_and_lowercase_cleaned(self):
        body = self.load(location=" c3 ", pallet_number="  pal-9 ").json()
        self.assertEqual((body["location"], body["pallet_number"]), ("C3", "pal-9"))

    def test_explicit_warehouse(self):
        other = create_warehouse("East", rows=2, columns=2)
        body = self.load(warehouse=other.pk).json()
        self.assertEqual(body["warehouse"], other.pk)

    def test_unknown_extra_fields_ignored(self):
        # e.g. a client trying to set status or loaded_at itself
        body = self.load(status="UNLOADED", loaded_at="2000-01-01T00:00:00Z", id=999).json()
        self.assertEqual(body["status"], "IN_STOCK")
        self.assertNotEqual(body["id"], 999)
        self.assertFalse(body["loaded_at"].startswith("2000"))


class LoadApiAccessTests(StockApiBase):
    def test_auditor_403(self):
        response = self.load(self.client_for(Role.AUDITOR))
        self.assertEqual(response.status_code, 403)
        self.assertIn("detail", response.json())
        self.assertNothingWritten()

    def test_no_token_401(self):
        response = APIClient().post(LOAD, VALID, format="json")
        self.assertEqual(response.status_code, 401)
        self.assertNothingWritten()

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(LOAD).status_code, 405)

    def test_form_body_rejected(self):
        self.assertEqual(self.client.post(LOAD, VALID).status_code, 415)  # multipart, not JSON


class LoadApiValidationTests(StockApiBase):
    def test_each_missing_field_400(self):
        for field in VALID:
            body = {k: v for k, v in VALID.items() if k != field}
            with self.subTest(field=field):
                response = self.client.post(LOAD, body, format="json")
                self.assertError(response, 400, "invalid", field)
        self.assertNothingWritten()

    def test_all_missing_reports_every_field(self):
        body = self.assertError(self.client.post(LOAD, {}, format="json"), 400, "invalid", "location")
        self.assertEqual(set(body["errors"]), set(VALID))

    def test_blank_text_400_from_service(self):
        for field in ("location", "pallet_number", "barcode", "product_name"):
            with self.subTest(field=field):
                self.assertError(self.load(**{field: "  "}), 400, "required", field)

    def test_bad_quantity_types_400(self):
        for value in ("abc", 5.5, "5.5", True, None, [], {}):
            with self.subTest(value=value):
                self.assertError(self.load(quantity=value), 400, "invalid", "quantity")

    def test_quantity_range_400(self):
        self.assertError(self.load(quantity=0), 400, "min_value", "quantity")
        self.assertError(self.load(quantity=MAX_QUANTITY + 1), 400, "max_value", "quantity")
        self.assertError(self.load(quantity=10**30), 400, "max_value", "quantity")

    def test_too_long_400(self):
        self.assertError(self.load(pallet_number="x" * 51), 400, "too_long", "pallet_number")

    def test_non_object_body_400(self):
        response = self.client.post(LOAD, ["not", "an", "object"], format="json")
        self.assertEqual(response.status_code, 400)

    def test_malformed_json_400(self):
        response = self.client.post(LOAD, "{bad json", content_type="application/json")
        self.assertEqual(response.status_code, 400)


class LoadApiRuleTests(StockApiBase):
    def test_transfer_point_400(self):
        self.assertError(self.load(location="A1"), 400, "transfer_point", "location")

    def test_unknown_location_400(self):
        self.assertError(self.load(location="Z9"), 400, "not_found", "location")

    def test_occupied_409(self):
        self.load()
        body = self.assertError(self.load(pallet_number="P2", barcode="B2"), 409, "occupied", "location")
        self.assertIn("PAL-001", body["detail"])

    def test_duplicate_pallet_number_409(self):
        self.load()
        self.assertError(self.load(location="C3", pallet_number="pal-001", barcode="X"), 409, "duplicate", "pallet_number")

    def test_duplicate_barcode_409(self):
        self.load()
        self.assertError(self.load(location="C3", pallet_number="X", barcode="bc-001"), 409, "duplicate", "barcode")

    def test_error_message_is_in_errors_for_its_field(self):
        body = self.assertError(self.load(location="A1"), 400, "transfer_point", "location")
        self.assertEqual(body["errors"], {"location": [body["detail"]]})


class LoadApiWarehouseChoiceTests(StockApiBase):
    def test_unknown_warehouse_400(self):
        self.assertError(self.load(warehouse=999), 400, "not_found", "warehouse")

    def test_invalid_warehouse_id_400(self):
        for value in (0, -1, "abc"):
            with self.subTest(value=value):
                self.assertError(self.load(warehouse=value), 400, "invalid", "warehouse")

    def test_several_warehouses_require_a_choice(self):
        create_warehouse("East", rows=2, columns=2)
        self.assertError(self.load(), 400, "required", "warehouse")



class NoWarehouseTests(APITestCase):
    """A fresh system where no warehouse has been created yet."""

    def test_load_400_no_warehouse(self):
        tech = User.objects.create_user(username="tech", password="x", role=Role.TECHNICIAN)
        self.client.force_authenticate(tech)
        response = self.client.post(LOAD, VALID, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual((response.json()["code"], response.json()["field"]), ("no_warehouse", "warehouse"))


class UnloadApiTests(StockApiBase):
    def setUp(self):
        super().setUp()
        self.pallet_id = self.load().json()["id"]

    def unload(self, client=None, pallet_id=None):
        return (client or self.client).post(unload_url(pallet_id or self.pallet_id), format="json")

    def test_200_with_unloaded_pallet(self):
        response = self.unload()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["id"], body["status"], body["location"]), (self.pallet_id, "UNLOADED", "B2"))
        self.assertIsNotNone(body["unloaded_at"])
        self.assertEqual(Pallet.objects.get().status, PalletStatus.UNLOADED)

    def test_second_unload_409(self):
        self.unload()
        self.assertError(self.unload(), 409, "already_unloaded", "pallet")

    def test_unknown_pallet_404(self):
        self.assertError(self.unload(pallet_id=999999), 404, "not_found", "pallet")

    def test_id_beyond_database_range_404_not_500(self):
        # Regression guard: Django >= 5.0 turns out-of-range lookups into "no rows".
        for pallet_id in (MAX_BIGINT, MAX_BIGINT + 1, 10**30):
            with self.subTest(pallet_id=pallet_id):
                response = self.unload(pallet_id=pallet_id)
                self.assertEqual(response.status_code, 404)

    def test_non_numeric_id_404_from_router(self):
        self.assertEqual(self.client.post("/api/pallets/abc/unload/").status_code, 404)

    def test_auditor_403_and_nothing_changes(self):
        response = self.unload(self.client_for(Role.AUDITOR))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Pallet.objects.get().status, PalletStatus.IN_STOCK)

    def test_no_token_401(self):
        self.assertEqual(APIClient().post(unload_url(self.pallet_id)).status_code, 401)

    def test_get_not_allowed(self):
        self.assertEqual(self.client.get(unload_url(self.pallet_id)).status_code, 405)

    def test_admin_can_unload_a_technicians_pallet(self):
        self.assertEqual(self.unload(self.client_for(Role.ADMIN)).status_code, 200)

    def test_load_unload_reload_same_cell(self):
        self.unload()
        response = self.load()
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.json()["id"], self.pallet_id)
        self.assertEqual(Pallet.objects.count(), 2)
        self.assertEqual(StockMovement.objects.count(), 3)  # LOAD, UNLOAD, LOAD
