"""Grid service: create, resize, capacity over time."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from warehouse.exceptions import GridError
from warehouse.models import Location, Warehouse
from warehouse.services.grid import create_warehouse, resize_warehouse, storage_capacity


def active_codes(warehouse):
    return sorted(warehouse.locations.filter(retired_at__isnull=True).values_list("code", flat=True))


class CreateWarehouseTests(TestCase):
    def test_default_5x5_grid(self):
        w = create_warehouse("Main", rows=5, columns=5)
        codes = active_codes(w)
        self.assertEqual(len(codes), 25)
        self.assertEqual(codes[0], "A1")
        self.assertIn("E5", codes)
        self.assertNotIn("F1", codes)
        self.assertNotIn("A6", codes)

    def test_a1_is_the_only_transfer_point_by_default(self):
        w = create_warehouse("Main", rows=5, columns=5)
        transfer = w.locations.filter(is_transfer_point=True)
        self.assertEqual([l.code for l in transfer], ["A1"])

    def test_default_capacity_is_24(self):
        w = create_warehouse("Main", rows=5, columns=5)
        self.assertEqual(storage_capacity(w), 24)

    def test_custom_transfer_point(self):
        w = create_warehouse("Main", rows=5, columns=5, transfer_point=(3, 2))
        self.assertEqual(w.locations.get(is_transfer_point=True).code, "B3")

    def test_non_square_and_large_grids(self):
        w = create_warehouse("Wide", rows=2, columns=30)
        self.assertEqual(storage_capacity(w), 59)
        self.assertIn("AD2", active_codes(w))  # column 30 = AD

    def test_one_by_one_grid_has_zero_capacity(self):
        w = create_warehouse("Tiny", rows=1, columns=1)
        self.assertEqual(storage_capacity(w), 0)

    def test_invalid_dimensions_rejected(self):
        for bad in [0, -1, 2.5, "5", None, True]:
            with self.subTest(bad=bad):
                with self.assertRaises(GridError):
                    create_warehouse(f"Bad{bad}", rows=bad, columns=5)
                with self.assertRaises(GridError):
                    create_warehouse(f"Bad{bad}", rows=5, columns=bad)
        self.assertEqual(Warehouse.objects.count(), 0)

    def test_transfer_point_outside_grid_rejected_and_nothing_created(self):
        with self.assertRaises(GridError):
            create_warehouse("Main", rows=5, columns=5, transfer_point=(6, 1))
        self.assertEqual(Warehouse.objects.count(), 0)
        self.assertEqual(Location.objects.count(), 0)


class ResizeWarehouseTests(TestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)

    def test_add_a_column(self):
        result = resize_warehouse(self.w, rows=5, columns=6)
        self.assertEqual(result.created, ["F1", "F2", "F3", "F4", "F5"])
        self.assertEqual(result.retired, [])
        self.assertEqual(storage_capacity(self.w), 29)
        self.w.refresh_from_db()
        self.assertEqual((self.w.rows, self.w.columns), (5, 6))

    def test_add_a_row(self):
        result = resize_warehouse(self.w, rows=6, columns=5)
        self.assertEqual(result.created, ["A6", "B6", "C6", "D6", "E6"])
        self.assertEqual(storage_capacity(self.w), 29)

    def test_add_row_and_column(self):
        result = resize_warehouse(self.w, rows=6, columns=6)
        self.assertEqual(len(result.created), 11)
        self.assertEqual(storage_capacity(self.w), 35)

    def test_remove_a_column_retires_instead_of_deleting(self):
        result = resize_warehouse(self.w, rows=5, columns=4)
        self.assertEqual(result.retired, ["E1", "E2", "E3", "E4", "E5"])
        self.assertEqual(storage_capacity(self.w), 19)
        # Rows still exist, just retired.
        self.assertEqual(self.w.locations.count(), 25)
        self.assertEqual(self.w.locations.filter(retired_at__isnull=False).count(), 5)

    def test_same_size_is_a_no_op(self):
        result = resize_warehouse(self.w, rows=5, columns=5)
        self.assertEqual((result.created, result.retired), ([], []))
        self.assertEqual(self.w.locations.count(), 25)

    def test_shrink_then_grow_creates_fresh_cells_and_keeps_old_history(self):
        resize_warehouse(self.w, rows=5, columns=4)
        result = resize_warehouse(self.w, rows=5, columns=5)
        self.assertEqual(result.created, ["E1", "E2", "E3", "E4", "E5"])
        self.assertEqual(self.w.locations.filter(code="E1").count(), 2)  # one retired, one active
        self.assertEqual(len(active_codes(self.w)), 25)

    def test_cannot_shrink_past_transfer_point(self):
        w = create_warehouse("Other", rows=5, columns=5, transfer_point=(3, 3))
        with self.assertRaises(GridError):
            resize_warehouse(w, rows=2, columns=5)
        # Nothing changed.
        w.refresh_from_db()
        self.assertEqual((w.rows, w.columns), (5, 5))
        self.assertEqual(w.locations.filter(retired_at__isnull=False).count(), 0)

    def test_invalid_dimensions_rejected(self):
        for bad in [0, -2, 3.5, "4"]:
            with self.subTest(bad=bad), self.assertRaises(GridError):
                resize_warehouse(self.w, rows=bad, columns=5)


class CapacityOverTimeTests(TestCase):
    """Capacity is computed per point in time, so history survives a resize."""

    def setUp(self):
        self.t_create = timezone.now() - timedelta(days=5)
        self.w = create_warehouse("Main", rows=5, columns=5, now=self.t_create)

    def test_capacity_before_warehouse_existed_is_zero(self):
        self.assertEqual(storage_capacity(self.w, at=self.t_create - timedelta(seconds=1)), 0)

    def test_growth_does_not_change_past_capacity(self):
        t_grow = self.t_create + timedelta(days=3)
        resize_warehouse(self.w, rows=5, columns=6, now=t_grow)
        self.assertEqual(storage_capacity(self.w, at=t_grow - timedelta(hours=1)), 24)
        self.assertEqual(storage_capacity(self.w, at=t_grow), 29)
        self.assertEqual(storage_capacity(self.w), 29)

    def test_shrink_does_not_change_past_capacity(self):
        t_shrink = self.t_create + timedelta(days=2)
        resize_warehouse(self.w, rows=4, columns=5, now=t_shrink)
        self.assertEqual(storage_capacity(self.w, at=t_shrink - timedelta(hours=1)), 24)
        self.assertEqual(storage_capacity(self.w), 19)


class ShrinkWithPalletsTests(TestCase):
    """Cells can only be retired when empty."""

    def setUp(self):
        from warehouse.models import Pallet
        self.Pallet = Pallet
        self.w = create_warehouse("Main", rows=5, columns=5)

    def load(self, code, number):
        return self.Pallet.objects.create(
            pallet_number=number, barcode=f"BC-{number}", product_name="Widgets", quantity=1,
            location=self.w.locations.get(code=code, retired_at__isnull=True),
        )

    def test_cannot_retire_occupied_cells_and_error_names_them(self):
        self.load("E3", "P1")
        self.load("E5", "P2")
        self.load("B2", "P3")  # inside the new bounds; irrelevant
        with self.assertRaises(GridError) as ctx:
            resize_warehouse(self.w, rows=5, columns=4)
        self.assertIn("E3, E5", str(ctx.exception))
        self.assertNotIn("B2", str(ctx.exception))
        # Nothing changed.
        self.w.refresh_from_db()
        self.assertEqual(self.w.columns, 5)
        self.assertEqual(self.w.locations.filter(retired_at__isnull=False).count(), 0)

    def test_can_retire_cells_whose_pallets_were_unloaded(self):
        from warehouse.models import PalletStatus
        p = self.load("E3", "P1")
        p.status, p.unloaded_at = PalletStatus.UNLOADED, timezone.now()
        p.save()
        result = resize_warehouse(self.w, rows=5, columns=4)
        self.assertIn("E3", result.retired)
        # The unloaded pallet still points at the (now retired) E3 row.
        p.refresh_from_db()
        self.assertEqual(p.location.code, "E3")
        self.assertFalse(p.location.is_active)

    def test_occupied_cells_inside_new_bounds_do_not_block_shrink(self):
        self.load("B2", "P1")
        result = resize_warehouse(self.w, rows=4, columns=4)
        self.assertEqual(len(result.retired), 9)
