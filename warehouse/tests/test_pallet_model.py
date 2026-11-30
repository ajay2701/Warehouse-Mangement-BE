"""Database-level rules for Pallet. Each test triggers one constraint directly."""

from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from warehouse.models import Pallet, PalletStatus
from warehouse.services.grid import create_warehouse


class PalletTestBase(TestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.b2 = self.w.locations.get(code="B2")
        self.c3 = self.w.locations.get(code="C3")

    def make(self, **overrides):
        data = dict(
            pallet_number="PAL-001", barcode="BC-001", product_name="Widgets", quantity=10, location=self.b2,
        )
        data.update(overrides)
        return Pallet.objects.create(**data)

    def unload(self, pallet, at=None):
        pallet.status = PalletStatus.UNLOADED
        pallet.unloaded_at = at or timezone.now()
        pallet.save()

    def assertRejected(self, **overrides):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(**overrides)


class PalletDefaultsTests(PalletTestBase):
    def test_new_pallet_is_in_stock_with_load_time(self):
        p = self.make()
        self.assertEqual(p.status, PalletStatus.IN_STOCK)
        self.assertTrue(p.is_in_stock)
        self.assertIsNotNone(p.loaded_at)
        self.assertIsNone(p.unloaded_at)

    def test_str(self):
        self.assertEqual(str(self.make()), "PAL-001 @ B2 (IN_STOCK)")

    def test_location_is_kept_after_unload(self):
        p = self.make()
        self.unload(p)
        p.refresh_from_db()
        self.assertEqual(p.location, self.b2)
        self.assertFalse(p.is_in_stock)


class OnePalletPerLocationTests(PalletTestBase):
    def test_second_in_stock_pallet_in_same_location_rejected(self):
        self.make()
        self.assertRejected(pallet_number="PAL-002", barcode="BC-002")

    def test_location_reusable_after_unload(self):
        self.unload(self.make())
        self.make(pallet_number="PAL-002", barcode="BC-002")
        self.assertEqual(self.b2.pallets.count(), 2)

    def test_many_unloaded_pallets_can_share_a_location(self):
        for i in range(3):
            self.unload(self.make(pallet_number=f"OLD-{i}", barcode=f"OLD-BC-{i}"))
        self.assertEqual(self.b2.pallets.filter(status=PalletStatus.UNLOADED).count(), 3)


class PalletNumberAndBarcodeUniquenessTests(PalletTestBase):
    def test_duplicate_in_stock_pallet_number_rejected(self):
        self.make()
        self.assertRejected(location=self.c3, barcode="BC-OTHER")

    def test_pallet_number_uniqueness_is_case_insensitive(self):
        self.make(pallet_number="PAL-001")
        self.assertRejected(location=self.c3, barcode="BC-OTHER", pallet_number="pal-001")

    def test_duplicate_in_stock_barcode_rejected(self):
        self.make()
        self.assertRejected(location=self.c3, pallet_number="PAL-OTHER")

    def test_barcode_uniqueness_is_case_insensitive(self):
        self.make(barcode="ABC123")
        self.assertRejected(location=self.c3, pallet_number="PAL-OTHER", barcode="abc123")

    def test_pallet_number_and_barcode_reusable_after_unload(self):
        self.unload(self.make())
        again = self.make(location=self.c3)  # same number and barcode, new stay
        self.assertTrue(again.is_in_stock)
        self.assertEqual(Pallet.objects.filter(pallet_number="PAL-001").count(), 2)


class PalletValueRulesTests(PalletTestBase):
    def test_quantity_zero_rejected(self):
        self.assertRejected(quantity=0)

    def test_large_quantity_accepted(self):
        p = self.make(quantity=2_000_000_000)
        p.refresh_from_db()
        self.assertEqual(p.quantity, 2_000_000_000)

    def test_blank_text_fields_rejected(self):
        for field in ["pallet_number", "barcode", "product_name"]:
            with self.subTest(field=field):
                self.assertRejected(**{field: ""})

    def test_invalid_status_rejected(self):
        self.assertRejected(status="LOST")


class PalletStateConsistencyTests(PalletTestBase):
    def test_in_stock_with_unloaded_at_rejected(self):
        self.assertRejected(unloaded_at=timezone.now())

    def test_unloaded_without_unloaded_at_rejected(self):
        self.assertRejected(status=PalletStatus.UNLOADED)

    def test_unloaded_before_loaded_rejected(self):
        now = timezone.now()
        self.assertRejected(status=PalletStatus.UNLOADED, loaded_at=now, unloaded_at=now - timedelta(seconds=1))

    def test_unloaded_at_same_instant_as_loaded_allowed(self):
        now = timezone.now()
        p = self.make(status=PalletStatus.UNLOADED, loaded_at=now, unloaded_at=now)
        self.assertFalse(p.is_in_stock)

    def test_location_with_pallets_cannot_be_deleted(self):
        self.make()
        with self.assertRaises(ProtectedError):
            self.b2.delete()


class PalletQuerySetTests(PalletTestBase):
    def setUp(self):
        super().setUp()
        self.t = timezone.now() - timedelta(days=3)
        # still in stock, loaded at t
        self.stay = self.make(pallet_number="STAY", barcode="S", loaded_at=self.t)
        # loaded before t, unloaded exactly at t
        self.left = self.make(
            pallet_number="LEFT", barcode="L", location=self.c3,
            loaded_at=self.t - timedelta(days=1), status=PalletStatus.UNLOADED, unloaded_at=self.t,
        )

    def numbers(self, qs):
        return sorted(qs.values_list("pallet_number", flat=True))

    def test_in_stock(self):
        self.assertEqual(self.numbers(Pallet.objects.in_stock()), ["STAY"])

    def test_present_at_boundaries(self):
        # Loaded exactly at t counts; unloaded exactly at t does not.
        self.assertEqual(self.numbers(Pallet.objects.present_at(self.t)), ["STAY"])

    def test_present_just_before_t(self):
        self.assertEqual(self.numbers(Pallet.objects.present_at(self.t - timedelta(seconds=1))), ["LEFT"])

    def test_present_now(self):
        self.assertEqual(self.numbers(Pallet.objects.present_at(timezone.now())), ["STAY"])
