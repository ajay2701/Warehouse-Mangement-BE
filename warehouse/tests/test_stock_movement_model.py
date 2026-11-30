"""Rules for the append-only StockMovement audit log."""

from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from accounts.models import Role, User
from warehouse.models import AppendOnlyError, MovementType, Pallet, StockMovement
from warehouse.services.grid import create_warehouse


class StockMovementTestBase(TestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.tech = User.objects.create_user(username="tech", password="x-secure-pass-123", role=Role.TECHNICIAN)
        self.pallet = Pallet.objects.create(
            pallet_number="PAL-001", barcode="BC-001", product_name="Widgets", quantity=5,
            location=self.w.locations.get(code="B2"),
        )

    def record(self, movement_type=MovementType.LOAD, **extra):
        return StockMovement.objects.create(
            movement_type=movement_type, pallet=self.pallet, performed_by=self.tech, **extra
        )


class RecordingTests(StockMovementTestBase):
    def test_load_movement_records_who_what_when(self):
        m = self.record()
        m.refresh_from_db()
        self.assertEqual(m.movement_type, MovementType.LOAD)
        self.assertEqual(m.pallet, self.pallet)
        self.assertEqual(m.performed_by, self.tech)
        self.assertIsNotNone(m.created_at)

    def test_location_is_reachable_through_pallet(self):
        self.assertEqual(self.record().pallet.location.code, "B2")

    def test_related_names(self):
        m = self.record()
        self.assertEqual(list(self.pallet.movements.all()), [m])
        self.assertEqual(list(self.tech.stock_movements.all()), [m])

    def test_str(self):
        self.assertIn("LOAD PAL-001 by tech", str(self.record()))

    def test_newest_first_ordering(self):
        now = timezone.now()
        load = self.record(created_at=now - timedelta(hours=1))
        unload = self.record(MovementType.UNLOAD, created_at=now)
        self.assertEqual(list(StockMovement.objects.all()), [unload, load])


class TypeAndCardinalityTests(StockMovementTestBase):
    def test_invalid_type_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.record("MOVE")

    def test_load_then_unload_allowed(self):
        self.record(MovementType.LOAD)
        self.record(MovementType.UNLOAD)
        self.assertEqual(self.pallet.movements.count(), 2)

    def test_second_load_for_same_pallet_rejected(self):
        self.record(MovementType.LOAD)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.record(MovementType.LOAD)

    def test_second_unload_for_same_pallet_rejected(self):
        self.record(MovementType.LOAD)
        self.record(MovementType.UNLOAD)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.record(MovementType.UNLOAD)


class AppendOnlyTests(StockMovementTestBase):
    def test_saving_an_existing_movement_is_refused(self):
        m = self.record()
        m.movement_type = MovementType.UNLOAD
        with self.assertRaises(AppendOnlyError):
            m.save()
        m.refresh_from_db()
        self.assertEqual(m.movement_type, MovementType.LOAD)

    def test_deleting_a_movement_is_refused(self):
        m = self.record()
        with self.assertRaises(AppendOnlyError):
            m.delete()
        self.assertTrue(StockMovement.objects.filter(pk=m.pk).exists())

    def test_bulk_update_is_refused(self):
        self.record()
        with self.assertRaises(AppendOnlyError):
            StockMovement.objects.filter(pallet=self.pallet).update(movement_type=MovementType.UNLOAD)

    def test_bulk_delete_is_refused(self):
        self.record()
        with self.assertRaises(AppendOnlyError):
            StockMovement.objects.all().delete()
        self.assertEqual(StockMovement.objects.count(), 1)


class ProtectionTests(StockMovementTestBase):
    def test_user_with_movements_cannot_be_deleted(self):
        # Matches the access policy: users are deactivated, never deleted.
        self.record()
        with self.assertRaises(ProtectedError):
            self.tech.delete()

    def test_pallet_with_movements_cannot_be_deleted(self):
        self.record()
        with self.assertRaises(ProtectedError):
            self.pallet.delete()
