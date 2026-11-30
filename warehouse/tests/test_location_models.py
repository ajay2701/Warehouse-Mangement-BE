"""Database-level rules for Warehouse and Location."""

from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from warehouse.models import Location, Warehouse


class WarehouseModelTests(TestCase):
    def test_name_is_unique(self):
        Warehouse.objects.create(name="Main", rows=5, columns=5)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Warehouse.objects.create(name="Main", rows=2, columns=2)

    def test_rows_and_columns_must_be_at_least_one(self):
        for rows, columns in [(0, 5), (5, 0)]:
            with self.subTest(rows=rows, columns=columns):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Warehouse.objects.create(name=f"W{rows}{columns}", rows=rows, columns=columns)

    def test_cannot_delete_warehouse_that_has_locations(self):
        w = Warehouse.objects.create(name="Main", rows=1, columns=1)
        Location.objects.create(warehouse=w, row=1, column=1, is_transfer_point=True)
        with self.assertRaises(ProtectedError):
            w.delete()


class LocationModelTests(TestCase):
    def setUp(self):
        self.w = Warehouse.objects.create(name="Main", rows=5, columns=5)

    def test_code_is_derived_from_row_and_column(self):
        loc = Location.objects.create(warehouse=self.w, row=3, column=2)
        self.assertEqual(loc.code, "B3")

    def test_code_follows_row_and_column_changes(self):
        loc = Location.objects.create(warehouse=self.w, row=1, column=2)
        loc.row, loc.column = 4, 5
        loc.save()
        loc.refresh_from_db()
        self.assertEqual(loc.code, "E4")

    def test_two_active_cells_at_same_position_rejected(self):
        Location.objects.create(warehouse=self.w, row=1, column=2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Location.objects.create(warehouse=self.w, row=1, column=2)

    def test_same_position_allowed_again_after_old_cell_is_retired(self):
        now = timezone.now()
        old = Location.objects.create(warehouse=self.w, row=1, column=2, active_from=now - timedelta(days=3))
        old.retired_at = now - timedelta(days=1)
        old.save()
        new = Location.objects.create(warehouse=self.w, row=1, column=2, active_from=now)
        self.assertNotEqual(old.pk, new.pk)
        self.assertEqual(Location.objects.filter(code="B1").count(), 2)

    def test_same_position_in_different_warehouses_allowed(self):
        other = Warehouse.objects.create(name="Second", rows=5, columns=5)
        Location.objects.create(warehouse=self.w, row=1, column=1)
        Location.objects.create(warehouse=other, row=1, column=1)
        self.assertEqual(Location.objects.filter(code="A1").count(), 2)

    def test_only_one_transfer_point_per_warehouse(self):
        Location.objects.create(warehouse=self.w, row=1, column=1, is_transfer_point=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Location.objects.create(warehouse=self.w, row=1, column=2, is_transfer_point=True)

    def test_each_warehouse_can_have_its_own_transfer_point(self):
        other = Warehouse.objects.create(name="Second", rows=5, columns=5)
        Location.objects.create(warehouse=self.w, row=1, column=1, is_transfer_point=True)
        Location.objects.create(warehouse=other, row=1, column=1, is_transfer_point=True)

    def test_database_rejects_row_or_column_below_one(self):
        # save() would refuse to build a code, so go straight to the DB with update().
        loc = Location.objects.create(warehouse=self.w, row=1, column=2)
        for field in ["row", "column"]:
            with self.subTest(field=field):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    Location.objects.filter(pk=loc.pk).update(**{field: 0})

    def test_save_rejects_row_below_one_before_reaching_db(self):
        with self.assertRaises(ValueError):
            Location.objects.create(warehouse=self.w, row=0, column=1)

    def test_cannot_retire_before_active_from(self):
        now = timezone.now()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Location.objects.create(
                warehouse=self.w, row=2, column=2, active_from=now, retired_at=now - timedelta(seconds=1)
            )

    def test_transfer_point_cannot_be_retired(self):
        loc = Location.objects.create(warehouse=self.w, row=1, column=1, is_transfer_point=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Location.objects.filter(pk=loc.pk).update(retired_at=timezone.now())

    def test_cannot_delete_warehouse_via_location_cascade(self):
        loc = Location.objects.create(warehouse=self.w, row=1, column=1)
        with self.assertRaises(ProtectedError):
            self.w.delete()
        self.assertTrue(Location.objects.filter(pk=loc.pk).exists())

    def test_default_ordering_is_row_then_column(self):
        for r, c in [(2, 1), (1, 2), (1, 1), (2, 2)]:
            Location.objects.create(warehouse=self.w, row=r, column=c)
        self.assertEqual([l.code for l in Location.objects.all()], ["A1", "B1", "A2", "B2"])


class LocationQuerySetTests(TestCase):
    def setUp(self):
        self.w = Warehouse.objects.create(name="Main", rows=2, columns=2)
        self.t0 = timezone.now() - timedelta(days=10)
        self.a1 = Location.objects.create(warehouse=self.w, row=1, column=1, is_transfer_point=True, active_from=self.t0)
        self.b1 = Location.objects.create(warehouse=self.w, row=1, column=2, active_from=self.t0)
        self.a2 = Location.objects.create(
            warehouse=self.w, row=2, column=1, active_from=self.t0, retired_at=self.t0 + timedelta(days=5)
        )
        self.b2 = Location.objects.create(warehouse=self.w, row=2, column=2, active_from=self.t0 + timedelta(days=7))

    def codes(self, qs):
        return sorted(l.code for l in qs)

    def test_storage_excludes_transfer_point(self):
        self.assertNotIn("A1", self.codes(Location.objects.storage()))

    def test_active_now(self):
        self.assertEqual(self.codes(Location.objects.active()), ["A1", "B1", "B2"])

    def test_active_at_past_time_respects_active_from_and_retired_at(self):
        day2 = self.t0 + timedelta(days=2)  # A2 active, B2 not yet
        self.assertEqual(self.codes(Location.objects.active(day2)), ["A1", "A2", "B1"])

    def test_retired_exactly_at_time_is_not_active(self):
        self.assertNotIn("A2", self.codes(Location.objects.active(self.a2.retired_at)))

    def test_is_active_property(self):
        self.assertTrue(self.b1.is_active)
        self.assertFalse(self.a2.is_active)
