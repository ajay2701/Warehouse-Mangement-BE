"""Tests for warehouse.services.stock.unload_pallet."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.db.models import QuerySet
from django.test import TestCase
from django.utils import timezone

from accounts.models import Role, User
from warehouse.exceptions import InvalidStockRequest, StockConflict, StockPermissionError
from warehouse.models import MovementType, Pallet, PalletStatus, StockMovement
from warehouse.services.grid import create_warehouse
from warehouse.services.stock import load_pallet, unload_pallet


class UnloadTestBase(TestCase):
    def setUp(self):
        self.t0 = timezone.now() - timedelta(days=2)
        self.w = create_warehouse("Main", rows=5, columns=5, now=self.t0 - timedelta(days=1))
        self.tech = User.objects.create_user(username="tech", password="x", role=Role.TECHNICIAN)
        self.pallet = self.load()

    def load(self, code="B2", number="PAL-001", barcode="BC-001", now=None):
        return load_pallet(
            user=self.tech, warehouse=self.w, location_code=code, pallet_number=number,
            barcode=barcode, product_name="Widgets", quantity=10, now=now or self.t0,
        )

    def unload(self, **overrides):
        data = dict(user=self.tech, pallet_id=self.pallet.pk)
        data.update(overrides)
        return unload_pallet(**data)

    def assertRefused(self, error_class, code=None, **overrides):
        """The unload raises `error_class` and changes nothing."""
        before = list(Pallet.objects.values_list("pk", "status", "unloaded_at"))
        movements = StockMovement.objects.count()
        with self.assertRaises(error_class) as ctx:
            self.unload(**overrides)
        if code is not None:
            self.assertEqual(ctx.exception.code, code)
        self.assertEqual(list(Pallet.objects.values_list("pk", "status", "unloaded_at")), before)
        self.assertEqual(StockMovement.objects.count(), movements)
        return ctx.exception


class UnloadSuccessTests(UnloadTestBase):
    def test_marks_pallet_unloaded(self):
        now = timezone.now()
        pallet = self.unload(now=now)
        pallet.refresh_from_db()
        self.assertEqual(pallet.status, PalletStatus.UNLOADED)
        self.assertEqual(pallet.unloaded_at, now)

    def test_keeps_row_and_location_for_history(self):
        self.unload()
        pallet = Pallet.objects.get(pk=self.pallet.pk)
        self.assertEqual(pallet.location.code, "B2")
        self.assertEqual((pallet.pallet_number, pallet.quantity), ("PAL-001", 10))

    def test_records_unload_movement_by_the_user(self):
        now = timezone.now()
        self.unload(now=now)
        movement = StockMovement.objects.get(movement_type=MovementType.UNLOAD)
        self.assertEqual((movement.pallet_id, movement.performed_by, movement.created_at), (self.pallet.pk, self.tech, now))

    def test_history_has_load_then_unload(self):
        self.unload()
        types = list(StockMovement.objects.filter(pallet=self.pallet).order_by("created_at").values_list("movement_type", flat=True))
        self.assertEqual(types, [MovementType.LOAD, MovementType.UNLOAD])

    def test_different_user_can_unload(self):
        admin = User.objects.create_user(username="boss", password="x", role=Role.ADMIN)
        self.unload(user=admin)
        self.assertEqual(StockMovement.objects.get(movement_type=MovementType.UNLOAD).performed_by, admin)

    def test_cell_number_and_barcode_free_again(self):
        self.unload()
        again = self.load(now=timezone.now())  # same cell, number and barcode
        self.assertNotEqual(again.pk, self.pallet.pk)
        self.assertEqual(Pallet.objects.in_stock().get().pk, again.pk)

    def test_unload_at_exact_load_time_allowed(self):
        self.assertEqual(self.unload(now=self.t0).unloaded_at, self.t0)

    def test_other_pallets_untouched(self):
        other = self.load(code="C3", number="PAL-002", barcode="BC-002")
        self.unload()
        other.refresh_from_db()
        self.assertEqual(other.status, PalletStatus.IN_STOCK)

    def test_pallet_row_is_locked(self):
        # SQLite ignores the lock, so spy on the call (Postgres honours it).
        original = QuerySet.select_for_update
        locked = []

        def spy(qs, *args, **kwargs):
            locked.append(qs.model)
            return original(qs, *args, **kwargs)

        with mock.patch.object(QuerySet, "select_for_update", spy):
            self.unload()
        self.assertIn(Pallet, locked)


class UnloadPermissionTests(UnloadTestBase):
    def test_auditor_refused(self):
        auditor = User.objects.create_user(username="aud", password="x", role=Role.AUDITOR)
        self.assertRefused(StockPermissionError, code="forbidden", user=auditor)

    def test_inactive_technician_refused(self):
        self.tech.is_active = False
        self.assertRefused(StockPermissionError, user=self.tech)

    def test_anonymous_and_missing_user_refused(self):
        for user in (AnonymousUser(), None):
            with self.subTest(user=user):
                self.assertRefused(StockPermissionError, user=user)

    def test_permission_checked_before_lookup(self):
        auditor = User.objects.create_user(username="aud", password="x", role=Role.AUDITOR)
        self.assertRefused(StockPermissionError, user=auditor, pallet_id=999999)


class UnloadRefusalTests(UnloadTestBase):
    def test_unknown_pallet(self):
        err = self.assertRefused(InvalidStockRequest, code="not_found", pallet_id=999999)
        self.assertIn("999999", err.message)

    def test_invalid_pallet_id(self):
        for value in (None, 0, -1, "1", 1.0, True):
            with self.subTest(value=value):
                self.assertRefused(InvalidStockRequest, code="invalid", pallet_id=value)

    def test_already_unloaded(self):
        self.unload()
        err = self.assertRefused(StockConflict, code="already_unloaded")
        self.assertIn("PAL-001", err.message)
        self.assertIn("B2", err.message)

    def test_already_unloaded_is_refused_before_any_write(self):
        # The backstop would also refuse it, but only after writing and rolling
        # back. The friendly check must stop it first: no UPDATE, no INSERT.
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.unload()
        with CaptureQueriesContext(connection) as ctx, self.assertRaises(StockConflict):
            self.unload()
        writes = [q["sql"] for q in ctx.captured_queries if q["sql"].lstrip().upper().startswith(("UPDATE", "INSERT"))]
        self.assertEqual(writes, [])

    def test_old_stay_cannot_be_unloaded_after_reload(self):
        # The stale-click case: the UI still shows the first pallet's id, but a
        # new pallet with the same number now sits in B2. Only the old id is refused.
        self.unload()
        new = self.load(now=timezone.now())
        self.assertRefused(StockConflict, code="already_unloaded")
        new.refresh_from_db()
        self.assertEqual(new.status, PalletStatus.IN_STOCK)

    def test_unload_before_load_time_refused(self):
        self.assertRefused(InvalidStockRequest, code="before_load", now=self.t0 - timedelta(seconds=1))

    def test_second_unload_row_rolls_back_status_change(self):
        # Backstop: if an UNLOAD movement already exists (the lock was bypassed),
        # the unique index rejects the second one and the status change is undone.
        StockMovement.objects.create(movement_type=MovementType.UNLOAD, pallet=self.pallet, performed_by=self.tech)
        self.assertRefused(StockConflict, code="already_unloaded")
        self.assertTrue(Pallet.objects.get(pk=self.pallet.pk).is_in_stock)

    def test_pallet_rolled_back_if_movement_fails(self):
        with mock.patch.object(StockMovement.objects, "create", side_effect=RuntimeError("disk full")):
            with self.assertRaises(RuntimeError):
                self.unload()
        self.assertTrue(Pallet.objects.get(pk=self.pallet.pk).is_in_stock)
        self.assertEqual(StockMovement.objects.count(), 1)  # only the LOAD
