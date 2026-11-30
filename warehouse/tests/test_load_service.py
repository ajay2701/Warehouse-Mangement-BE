"""Tests for warehouse.services.stock.load_pallet: every business rule, one test each."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.db.models import QuerySet
from django.test import TestCase
from django.utils import timezone

from accounts.models import Role, User
from warehouse.exceptions import InvalidStockRequest, StockConflict, StockError, StockPermissionError
from warehouse.models import Location, MovementType, Pallet, PalletStatus, StockMovement
from warehouse.services.grid import create_warehouse, resize_warehouse
from warehouse.services.stock import MAX_QUANTITY, load_pallet


class LoadTestBase(TestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.tech = User.objects.create_user(username="tech", password="x", role=Role.TECHNICIAN)

    def load(self, **overrides):
        data = dict(
            user=self.tech, warehouse=self.w, location_code="B2",
            pallet_number="PAL-001", barcode="BC-001", product_name="Widgets", quantity=10,
        )
        data.update(overrides)
        return load_pallet(**data)

    def assertRefused(self, error_class, field=None, code=None, **overrides):
        """The load raises `error_class` and writes nothing."""
        pallets, movements = Pallet.objects.count(), StockMovement.objects.count()
        with self.assertRaises(error_class) as ctx:
            self.load(**overrides)
        if field is not None:
            self.assertEqual(ctx.exception.field, field)
        if code is not None:
            self.assertEqual(ctx.exception.code, code)
        self.assertEqual(Pallet.objects.count(), pallets, "a pallet was written")
        self.assertEqual(StockMovement.objects.count(), movements, "a movement was written")
        return ctx.exception

    def unload(self, pallet):
        # Direct DB change; the real unload service arrives in step 4.3.
        Pallet.objects.filter(pk=pallet.pk).update(status=PalletStatus.UNLOADED, unloaded_at=timezone.now())


class LoadSuccessTests(LoadTestBase):
    def test_creates_in_stock_pallet_at_destination(self):
        pallet = self.load()
        self.assertEqual(pallet.status, PalletStatus.IN_STOCK)
        self.assertEqual(pallet.location, self.w.locations.get(code="B2"))
        self.assertEqual(
            (pallet.pallet_number, pallet.barcode, pallet.product_name, pallet.quantity),
            ("PAL-001", "BC-001", "Widgets", 10),
        )
        self.assertIsNone(pallet.unloaded_at)

    def test_records_one_load_movement_by_the_user(self):
        pallet = self.load()
        movement = StockMovement.objects.get()
        self.assertEqual(movement.pallet, pallet)
        self.assertEqual(movement.movement_type, MovementType.LOAD)
        self.assertEqual(movement.performed_by, self.tech)

    def test_pallet_and_movement_share_the_same_timestamp(self):
        now = timezone.now() - timedelta(hours=3)
        old = create_warehouse("Old", rows=2, columns=2, now=now - timedelta(days=1))
        pallet = self.load(warehouse=old, now=now)
        self.assertEqual(pallet.loaded_at, now)
        self.assertEqual(StockMovement.objects.get().created_at, now)

    def test_admin_can_load(self):
        admin = User.objects.create_user(username="boss", password="x", role=Role.ADMIN)
        self.assertEqual(self.load(user=admin).location.code, "B2")

    def test_text_is_trimmed_but_case_kept(self):
        pallet = self.load(pallet_number="  pal-7 ", barcode="\tbc-7\n", product_name="  Blue Widgets  ")
        self.assertEqual((pallet.pallet_number, pallet.barcode, pallet.product_name), ("pal-7", "bc-7", "Blue Widgets"))

    def test_location_code_is_trimmed_and_case_insensitive(self):
        self.assertEqual(self.load(location_code="  c4 ").location.code, "C4")

    def test_quantity_boundaries_accepted(self):
        self.assertEqual(self.load(quantity=1).quantity, 1)
        p = self.load(location_code="B3", pallet_number="P2", barcode="B2", quantity=MAX_QUANTITY)
        self.assertEqual(p.quantity, MAX_QUANTITY)

    def test_text_at_max_length_accepted(self):
        for field in ("pallet_number", "barcode", "product_name"):
            Pallet.objects.all().update(status=PalletStatus.UNLOADED, unloaded_at=timezone.now())
            limit = Pallet._meta.get_field(field).max_length
            with self.subTest(field=field):
                self.assertEqual(len(getattr(self.load(**{field: "x" * limit}), field)), limit)

    def test_max_quantity_is_portable_postgres_limit(self):
        self.assertEqual(MAX_QUANTITY, 2_147_483_647)

    def test_every_storage_cell_can_be_loaded(self):
        codes = list(self.w.locations.active().storage().values_list("code", flat=True))
        for i, code in enumerate(codes):
            self.load(location_code=code, pallet_number=f"P{i}", barcode=f"B{i}")
        self.assertEqual(Pallet.objects.in_stock().count(), 24)

    def test_cell_added_by_resize_can_be_loaded(self):
        resize_warehouse(self.w, rows=5, columns=6)
        self.assertEqual(self.load(location_code="F3").location.code, "F3")


class LoadPermissionTests(LoadTestBase):
    def test_auditor_refused(self):
        auditor = User.objects.create_user(username="aud", password="x", role=Role.AUDITOR)
        self.assertRefused(StockPermissionError, code="forbidden", user=auditor)

    def test_inactive_technician_refused(self):
        self.tech.is_active = False
        self.assertRefused(StockPermissionError, user=self.tech)

    def test_anonymous_refused(self):
        self.assertRefused(StockPermissionError, user=AnonymousUser())

    def test_no_user_refused(self):
        self.assertRefused(StockPermissionError, user=None)

    def test_permission_checked_before_input(self):
        # A forbidden user learns nothing about whether their input was valid.
        auditor = User.objects.create_user(username="aud", password="x", role=Role.AUDITOR)
        self.assertRefused(StockPermissionError, user=auditor, quantity=0, location_code="A1")


class LoadInputValidationTests(LoadTestBase):
    TEXT_FIELDS = ("pallet_number", "barcode", "product_name")

    def test_blank_text_fields_refused(self):
        for field in self.TEXT_FIELDS:
            for value in ("", "   ", "\t\n"):
                with self.subTest(field=field, value=value):
                    self.assertRefused(InvalidStockRequest, field=field, code="required", **{field: value})

    def test_non_text_values_refused(self):
        for field in self.TEXT_FIELDS:
            for value in (None, 123, ["a"]):
                with self.subTest(field=field, value=value):
                    self.assertRefused(InvalidStockRequest, field=field, **{field: value})

    def test_text_over_max_length_refused(self):
        for field in self.TEXT_FIELDS:
            limit = Pallet._meta.get_field(field).max_length
            with self.subTest(field=field):
                err = self.assertRefused(InvalidStockRequest, field=field, code="too_long", **{field: "x" * (limit + 1)})
                self.assertIn(str(limit), err.message)

    def test_length_measured_after_trimming(self):
        limit = Pallet._meta.get_field("pallet_number").max_length
        self.assertEqual(len(self.load(pallet_number=" " + "x" * limit + " ").pallet_number), limit)

    def test_quantity_below_one_refused(self):
        for value in (0, -1, -1000):
            with self.subTest(value=value):
                self.assertRefused(InvalidStockRequest, field="quantity", code="min_value", quantity=value)

    def test_quantity_above_max_refused(self):
        self.assertRefused(InvalidStockRequest, field="quantity", code="max_value", quantity=MAX_QUANTITY + 1)

    def test_quantity_must_be_an_int(self):
        for value in (1.5, 2.0, "5", None, True, False):
            with self.subTest(value=value):
                self.assertRefused(InvalidStockRequest, field="quantity", code="invalid", quantity=value)

    def test_first_invalid_field_is_reported(self):
        err = self.assertRefused(InvalidStockRequest, pallet_number="", quantity=0)
        self.assertEqual(err.field, "pallet_number")

    def test_bad_input_reported_before_occupied_location(self):
        self.load()
        self.assertRefused(InvalidStockRequest, field="quantity", pallet_number="P2", barcode="B2", quantity=0)


class LoadDestinationTests(LoadTestBase):
    def test_transfer_point_refused(self):
        err = self.assertRefused(InvalidStockRequest, field="location", code="transfer_point", location_code="A1")
        self.assertIn("transfer point", err.message)

    def test_transfer_point_refused_in_any_case(self):
        self.assertRefused(InvalidStockRequest, code="transfer_point", location_code=" a1 ")

    def test_transfer_point_rule_follows_configuration(self):
        # Nothing assumes the transfer point is A1.
        other = create_warehouse("East", rows=3, columns=3, transfer_point=(2, 2))
        self.assertRefused(InvalidStockRequest, code="transfer_point", warehouse=other, location_code="B2")
        self.assertEqual(self.load(warehouse=other, location_code="A1").location.code, "A1")

    def test_unknown_code_refused(self):
        for code in ("Z9", "F1", "A6", "A0", "11", "B-2"):
            with self.subTest(code=code):
                err = self.assertRefused(InvalidStockRequest, field="location", code="not_found", location_code=code)
                self.assertIn(code, err.message)

    def test_missing_code_refused(self):
        for code in (None, "", "   ", 12):
            with self.subTest(code=code):
                self.assertRefused(InvalidStockRequest, field="location", code="required", location_code=code)

    def test_retired_cell_refused(self):
        resize_warehouse(self.w, rows=5, columns=4)
        self.assertRefused(InvalidStockRequest, field="location", code="retired", location_code="E2")

    def test_cell_not_active_yet_refused(self):
        # Back-dated load to a time before this cell existed.
        earlier = timezone.now() - timedelta(hours=1)
        self.assertRefused(InvalidStockRequest, field="location", code="not_active", location_code="B2", now=earlier)

    def test_cell_of_another_warehouse_not_reachable(self):
        create_warehouse("Big", rows=10, columns=10)
        self.assertRefused(InvalidStockRequest, code="not_found", location_code="J10")

    def test_destination_row_is_locked(self):
        # SQLite ignores row locks, so instead of reading SQL we spy on the call:
        # the destination lookup must use select_for_update (Postgres honours it).
        original = QuerySet.select_for_update
        locked_models = []

        def spy(qs, *args, **kwargs):
            locked_models.append(qs.model)
            return original(qs, *args, **kwargs)

        with mock.patch.object(QuerySet, "select_for_update", spy):
            self.load()
        self.assertIn(Location, locked_models)


class LoadConflictTests(LoadTestBase):
    def test_occupied_location_refused(self):
        self.load()
        err = self.assertRefused(
            StockConflict, field="location", code="occupied", pallet_number="P2", barcode="B2",
        )
        self.assertIn("B2", err.message)
        self.assertIn("PAL-001", err.message)

    def test_duplicate_pallet_number_refused_case_insensitively(self):
        self.load()
        for number in ("PAL-001", "pal-001", "  Pal-001 "):
            with self.subTest(number=number):
                err = self.assertRefused(
                    StockConflict, field="pallet_number", code="duplicate",
                    location_code="C3", pallet_number=number, barcode="OTHER",
                )
                self.assertIn("B2", err.message)  # tells the user where the pallet is

    def test_duplicate_barcode_refused_case_insensitively(self):
        self.load()
        for barcode in ("BC-001", "bc-001"):
            with self.subTest(barcode=barcode):
                self.assertRefused(
                    StockConflict, field="barcode", code="duplicate",
                    location_code="C3", pallet_number="OTHER", barcode=barcode,
                )

    def test_duplicate_in_another_warehouse_refused(self):
        # A physical pallet can only be in one place, in any warehouse.
        other = create_warehouse("East", rows=3, columns=3)
        self.load(warehouse=other)
        self.assertRefused(StockConflict, field="pallet_number", location_code="C3", barcode="OTHER")

    def test_occupied_reported_before_duplicate(self):
        self.load()
        self.assertRefused(StockConflict, code="occupied")  # same cell AND same number

    def test_unloaded_pallet_frees_cell_number_and_barcode(self):
        first = self.load()
        self.unload(first)
        second = self.load()  # same cell, number and barcode
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(Pallet.objects.filter(pallet_number="PAL-001").count(), 2)
        self.assertEqual(Pallet.objects.in_stock().count(), 1)

    def test_conflicts_are_stock_errors(self):
        # The API can catch one base class and map subclasses to status codes.
        for cls in (InvalidStockRequest, StockConflict, StockPermissionError):
            with self.subTest(cls=cls.__name__):
                self.assertTrue(issubclass(cls, StockError))


class LoadAtomicityTests(LoadTestBase):
    def test_pallet_rolled_back_if_movement_fails(self):
        with mock.patch.object(StockMovement.objects, "create", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                self.load()
        self.assertFalse(Pallet.objects.exists())
        self.assertFalse(StockMovement.objects.exists())
