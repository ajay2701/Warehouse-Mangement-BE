"""
What happens when two loads race each other.

Two kinds of test:
  - Simulated races (any database): make the friendly checks "miss" the other
    pallet, so the INSERT hits the database's unique index, exactly as when
    another request commits between our checks and our INSERT.
  - Real races (Postgres only): several threads, each with its own database
    connection, load at the same moment. SQLite has no row locks and allows
    only one writer, so it cannot run this kind of test meaningfully.
"""

import threading
import unittest
from unittest import mock

from django.db import IntegrityError, connection
from django.test import TestCase, TransactionTestCase

from accounts.models import Role, User
from warehouse.exceptions import StockConflict
from warehouse.models import Pallet, StockMovement
from warehouse.services import stock
from warehouse.services.grid import create_warehouse
from warehouse.services.stock import load_pallet, unload_pallet


def make_tech(name="tech"):
    return User.objects.create_user(username=name, password="x", role=Role.TECHNICIAN)


class SimulatedRaceTests(TestCase):
    """The IntegrityError → StockConflict translation, deterministically."""

    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.tech = make_tech()
        # The "other technician" whose load committed first.
        load_pallet(
            user=self.tech, warehouse=self.w, location_code="B2",
            pallet_number="PAL-1", barcode="BC-1", product_name="Widgets", quantity=1,
        )

    def race(self, **overrides):
        """Load while the first conflict check sees nothing, as if the winner hadn't committed yet."""
        data = dict(
            user=self.tech, warehouse=self.w, location_code="C3",
            pallet_number="PAL-2", barcode="BC-2", product_name="Gadgets", quantity=1,
        )
        data.update(overrides)
        real_check = stock._raise_if_conflict
        calls = []

        def first_check_misses(*args):
            calls.append(args)
            if len(calls) > 1:  # the re-check after IntegrityError sees the truth
                real_check(*args)

        with mock.patch.object(stock, "_raise_if_conflict", first_check_misses):
            with self.assertRaises(StockConflict) as ctx:
                load_pallet(**data)
        self.assertEqual(len(calls), 2, "the INSERT should have failed and been re-checked")
        return ctx.exception

    def assertNothingNewWritten(self):
        self.assertEqual(Pallet.objects.count(), 1)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_same_cell(self):
        err = self.race(location_code="B2")
        self.assertEqual((err.field, err.code), ("location", "occupied"))
        self.assertNothingNewWritten()

    def test_same_pallet_number_case_insensitive(self):
        err = self.race(pallet_number="pal-1")
        self.assertEqual((err.field, err.code), ("pallet_number", "duplicate"))
        self.assertNothingNewWritten()

    def test_same_barcode(self):
        err = self.race(barcode="bc-1")
        self.assertEqual((err.field, err.code), ("barcode", "duplicate"))
        self.assertNothingNewWritten()

    def test_transaction_still_usable_after_lost_race(self):
        # The savepoint means the failed INSERT doesn't poison the connection.
        self.race(location_code="B2")
        self.assertEqual(Pallet.objects.in_stock().count(), 1)
        load_pallet(
            user=self.tech, warehouse=self.w, location_code="D4",
            pallet_number="PAL-3", barcode="BC-3", product_name="Gizmos", quantity=1,
        )
        self.assertEqual(Pallet.objects.in_stock().count(), 2)

    def test_unexplained_integrity_error_is_not_hidden(self):
        # If the re-check finds no conflict, the error is a bug: re-raise it, don't
        # dress it up as a 409.
        with mock.patch.object(stock, "_raise_if_conflict", lambda *a: None):
            with self.assertRaises(IntegrityError):
                load_pallet(
                    user=self.tech, warehouse=self.w, location_code="B2",
                    pallet_number="PAL-9", barcode="BC-9", product_name="X", quantity=1,
                )
        self.assertNothingNewWritten()


@unittest.skipUnless(connection.vendor == "postgresql", "real races need Postgres row locks")
class RealRaceTests(TransactionTestCase):
    """Threads with separate DB connections, released at the same instant."""

    THREADS = 5

    def setUp(self):
        self.w = create_warehouse("Main", rows=5, columns=5)
        self.techs = [make_tech(f"tech{i}") for i in range(self.THREADS)]

    def run_together(self, requests, sync_after_checks=False):
        """
        Run each request dict in its own thread. Returns (successes, conflicts).

        sync_after_checks=True holds every thread after its first conflict check
        until all have passed it, forcing the "both passed the checks" race. Only
        valid when the requests lock different cells (else the lock would block
        a thread before it reaches the barrier).
        """
        start = threading.Barrier(len(requests))
        after_checks = threading.Barrier(len(requests), timeout=10)
        results = [None] * len(requests)
        real_check = stock._raise_if_conflict
        passed = threading.local()

        def check_then_wait(*args):
            real_check(*args)
            if not getattr(passed, "done", False):
                passed.done = True
                after_checks.wait()

        def worker(i, data):
            try:
                start.wait()
                results[i] = load_pallet(warehouse=self.w, product_name="Widgets", quantity=1, **data)
            except Exception as exc:  # recorded and asserted on below
                results[i] = exc
            finally:
                connection.close()  # each thread opened its own connection

        patch = mock.patch.object(stock, "_raise_if_conflict", check_then_wait) if sync_after_checks else None
        if patch:
            patch.start()
        try:
            threads = [threading.Thread(target=worker, args=(i, d)) for i, d in enumerate(requests)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        finally:
            if patch:
                patch.stop()

        unexpected = [r for r in results if not isinstance(r, (Pallet, StockConflict))]
        self.assertEqual(unexpected, [], "only success or StockConflict is acceptable")
        successes = [r for r in results if isinstance(r, Pallet)]
        conflicts = [r for r in results if isinstance(r, StockConflict)]
        return successes, conflicts

    def assertDatabaseMatches(self, successes):
        self.assertEqual(Pallet.objects.in_stock().count(), len(successes))
        self.assertEqual(StockMovement.objects.count(), len(successes))

    def test_same_cell_exactly_one_wins(self):
        requests = [
            dict(user=t, location_code="B2", pallet_number=f"P{i}", barcode=f"B{i}")
            for i, t in enumerate(self.techs)
        ]
        successes, conflicts = self.run_together(requests)
        self.assertEqual(len(successes), 1)
        self.assertEqual({c.code for c in conflicts}, {"occupied"})
        self.assertDatabaseMatches(successes)

    def test_same_pallet_number_in_different_cells_exactly_one_wins(self):
        cells = ["B2", "B3", "B4", "C2", "C3"]
        requests = [
            dict(user=t, location_code=cells[i], pallet_number="PAL-SAME" if i % 2 else "pal-same", barcode=f"B{i}")
            for i, t in enumerate(self.techs)
        ]
        successes, conflicts = self.run_together(requests, sync_after_checks=True)
        self.assertEqual(len(successes), 1)
        self.assertEqual({(c.field, c.code) for c in conflicts}, {("pallet_number", "duplicate")})
        self.assertDatabaseMatches(successes)

    def test_same_barcode_in_different_cells_exactly_one_wins(self):
        cells = ["B2", "B3", "B4", "C2", "C3"]
        requests = [
            dict(user=t, location_code=cells[i], pallet_number=f"P{i}", barcode="BC-SAME")
            for i, t in enumerate(self.techs)
        ]
        successes, conflicts = self.run_together(requests, sync_after_checks=True)
        self.assertEqual(len(successes), 1)
        self.assertEqual({(c.field, c.code) for c in conflicts}, {("barcode", "duplicate")})
        self.assertDatabaseMatches(successes)

    def test_unrelated_loads_all_succeed(self):
        # Locks are per cell, so independent loads never block each other into errors.
        cells = ["B2", "B3", "B4", "C2", "C3"]
        requests = [
            dict(user=t, location_code=cells[i], pallet_number=f"P{i}", barcode=f"B{i}")
            for i, t in enumerate(self.techs)
        ]
        successes, conflicts = self.run_together(requests, sync_after_checks=True)
        self.assertEqual((len(successes), len(conflicts)), (self.THREADS, 0))
        self.assertDatabaseMatches(successes)


@unittest.skipUnless(connection.vendor == "postgresql", "real races need Postgres row locks")
class RealUnloadRaceTests(TransactionTestCase):
    THREADS = 5

    def test_same_pallet_exactly_one_unload_wins(self):
        w = create_warehouse("Main", rows=5, columns=5)
        techs = [make_tech(f"tech{i}") for i in range(self.THREADS)]
        pallet = load_pallet(
            user=techs[0], warehouse=w, location_code="B2",
            pallet_number="PAL-1", barcode="BC-1", product_name="Widgets", quantity=1,
        )
        start = threading.Barrier(self.THREADS)
        results = [None] * self.THREADS

        def worker(i):
            try:
                start.wait()
                results[i] = unload_pallet(user=techs[i], pallet_id=pallet.pk)
            except Exception as exc:  # asserted on below
                results[i] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(self.THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        successes = [r for r in results if isinstance(r, Pallet)]
        conflicts = [r for r in results if isinstance(r, StockConflict)]
        self.assertEqual((len(successes), len(conflicts)), (1, self.THREADS - 1), results)
        self.assertEqual({c.code for c in conflicts}, {"already_unloaded"})
        self.assertEqual(StockMovement.objects.filter(pallet=pallet).count(), 2)  # one LOAD, one UNLOAD
