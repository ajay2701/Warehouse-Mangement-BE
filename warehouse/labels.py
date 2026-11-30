"""
Location labels, spreadsheet style.

Columns are letters (1 -> A, 26 -> Z, 27 -> AA, 28 -> AB ...) and rows are
numbers, so column 2 / row 3 is "B3". This works for any grid size.
"""


def column_label(column: int) -> str:
    """1 -> 'A', 26 -> 'Z', 27 -> 'AA', 702 -> 'ZZ', 703 -> 'AAA'."""
    if not isinstance(column, int) or isinstance(column, bool) or column < 1:
        raise ValueError(f"column must be an integer >= 1, got {column!r}")

    letters = ""
    while column > 0:
        # Bijective base-26: there is no "zero" letter, so shift by one before dividing.
        column, remainder = divmod(column - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def location_code(row: int, column: int) -> str:
    """(row=3, column=2) -> 'B3'."""
    if not isinstance(row, int) or isinstance(row, bool) or row < 1:
        raise ValueError(f"row must be an integer >= 1, got {row!r}")
    return f"{column_label(column)}{row}"
