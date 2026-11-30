"""Tests for spreadsheet-style location labels. Pure functions, no database."""

from django.test import SimpleTestCase

from warehouse.labels import column_label, location_code


class ColumnLabelTests(SimpleTestCase):
    def test_single_letters(self):
        self.assertEqual(column_label(1), "A")
        self.assertEqual(column_label(5), "E")
        self.assertEqual(column_label(26), "Z")

    def test_rollover_to_two_letters(self):
        self.assertEqual(column_label(27), "AA")
        self.assertEqual(column_label(28), "AB")
        self.assertEqual(column_label(52), "AZ")
        self.assertEqual(column_label(53), "BA")

    def test_rollover_to_three_letters(self):
        self.assertEqual(column_label(702), "ZZ")
        self.assertEqual(column_label(703), "AAA")

    def test_labels_are_unique_and_ordered_for_first_1000_columns(self):
        labels = [column_label(n) for n in range(1, 1001)]
        self.assertEqual(len(set(labels)), 1000)
        # Shorter labels come first; same length sorts alphabetically, like a spreadsheet.
        self.assertEqual(labels, sorted(labels, key=lambda s: (len(s), s)))

    def test_invalid_columns_rejected(self):
        for bad in [0, -1, 1.5, "A", None, True]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                column_label(bad)


class LocationCodeTests(SimpleTestCase):
    def test_default_grid_corners(self):
        self.assertEqual(location_code(row=1, column=1), "A1")
        self.assertEqual(location_code(row=5, column=5), "E5")
        self.assertEqual(location_code(row=3, column=2), "B3")

    def test_large_grid(self):
        self.assertEqual(location_code(row=12, column=27), "AA12")

    def test_invalid_rows_rejected(self):
        for bad in [0, -3, 2.0, "1", None, False]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                location_code(row=bad, column=1)
