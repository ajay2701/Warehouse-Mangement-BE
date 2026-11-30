"""Rules for the Shuttle model."""

from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase

from warehouse.models import Shuttle, ShuttleStatus
from warehouse.services.grid import create_warehouse


class ShuttleModelTests(TestCase):
    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)

    def make(self, **overrides):
        data = dict(warehouse=self.w, identifier="SH-01", battery_percent=80)
        data.update(overrides)
        return Shuttle.objects.create(**data)

    def assertRejected(self, **overrides):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(**overrides)

    def test_defaults_and_str(self):
        s = self.make()
        self.assertEqual(s.status, ShuttleStatus.IDLE)
        self.assertIsNotNone(s.updated_at)
        self.assertEqual(str(s), "SH-01 (IDLE, 80%)")

    def test_values_are_read_back_from_database(self):
        s = self.make(status=ShuttleStatus.CHARGING, battery_percent=37)
        fresh = Shuttle.objects.get(pk=s.pk)
        self.assertEqual((fresh.status, fresh.battery_percent), (ShuttleStatus.CHARGING, 37))

    def test_battery_boundaries_accepted(self):
        self.assertEqual(self.make(identifier="SH-LO", battery_percent=0).battery_percent, 0)
        self.assertEqual(self.make(identifier="SH-HI", battery_percent=100).battery_percent, 100)

    def test_battery_above_100_rejected(self):
        self.assertRejected(battery_percent=101)

    def test_negative_battery_rejected(self):
        self.assertRejected(battery_percent=-1)

    def test_every_status_accepted(self):
        for i, status in enumerate(ShuttleStatus.values):
            with self.subTest(status=status):
                self.assertEqual(self.make(identifier=f"SH-{i}", status=status).status, status)

    def test_invalid_status_rejected(self):
        self.assertRejected(status="FLYING")

    def test_identifier_unique_case_insensitive(self):
        self.make(identifier="SH-01")
        self.assertRejected(identifier="sh-01")

    def test_blank_identifier_rejected(self):
        self.assertRejected(identifier="")

    def test_several_shuttles_per_warehouse_allowed(self):
        self.make(identifier="SH-01")
        self.make(identifier="SH-02")
        self.assertEqual(self.w.shuttles.count(), 2)

    def test_updated_at_changes_on_save(self):
        s = self.make()
        before = s.updated_at
        s.battery_percent = 50
        s.save()
        s.refresh_from_db()
        self.assertGreater(s.updated_at, before)

    def test_warehouse_with_shuttle_cannot_be_deleted(self):
        self.make()
        with self.assertRaises(ProtectedError):
            self.w.delete()
