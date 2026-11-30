"""
Creating and resizing warehouse grids, and counting storage capacity.

All grid changes go through these functions so the rules live in one place:
  - dimensions are integers >= 1
  - the transfer point must stay inside the grid
  - shrinking retires cells (never deletes them), and only if they are empty
"""

from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from warehouse.exceptions import GridError
from warehouse.models import Location, Pallet, Warehouse


@dataclass
class ResizeResult:
    created: list[str] = field(default_factory=list)  # codes of new cells
    retired: list[str] = field(default_factory=list)  # codes of retired cells


def _validate_dimension(name: str, value) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise GridError(f"{name} must be an integer >= 1, got {value!r}")


@transaction.atomic
def create_warehouse(name: str, rows: int, columns: int, transfer_point=(1, 1), now=None) -> Warehouse:
    """
    Create a warehouse and all of its cells in one transaction.
    `transfer_point` is (row, column); default A1.
    """
    _validate_dimension("rows", rows)
    _validate_dimension("columns", columns)
    t_row, t_col = transfer_point
    if not (1 <= t_row <= rows and 1 <= t_col <= columns):
        raise GridError("transfer point must be inside the grid")

    now = now or timezone.now()
    warehouse = Warehouse.objects.create(name=name, rows=rows, columns=columns)
    for r in range(1, rows + 1):
        for c in range(1, columns + 1):
            Location.objects.create(
                warehouse=warehouse,
                row=r,
                column=c,
                is_transfer_point=(r, c) == (t_row, t_col),
                active_from=now,
            )
    return warehouse


@transaction.atomic
def resize_warehouse(warehouse: Warehouse, rows: int, columns: int, now=None) -> ResizeResult:
    """
    Change the grid size.

    Growing creates the new cells. Shrinking retires cells outside the new bounds;
    their history is kept, and the transfer point can never be removed.
    """
    _validate_dimension("rows", rows)
    _validate_dimension("columns", columns)
    now = now or timezone.now()

    # Lock the warehouse row so two resizes can't interleave, and lock its active
    # cells so a pallet can't be loaded into a cell while we're retiring it.
    warehouse = Warehouse.objects.select_for_update().get(pk=warehouse.pk)
    active = {
        (loc.row, loc.column): loc
        for loc in warehouse.locations.filter(retired_at__isnull=True).select_for_update()
    }

    transfer = next(loc for loc in active.values() if loc.is_transfer_point)
    if transfer.row > rows or transfer.column > columns:
        raise GridError(f"cannot shrink: transfer point {transfer.code} would be outside the grid")

    to_retire = [loc for (r, c), loc in sorted(active.items()) if r > rows or c > columns]

    # Never retire a cell that still holds a pallet: it must be unloaded first.
    occupied = sorted(
        Pallet.objects.in_stock()
        .filter(location__in=to_retire)
        .values_list("location__code", flat=True)
    )
    if occupied:
        raise GridError(f"cannot shrink: unload these locations first: {', '.join(occupied)}")

    result = ResizeResult()

    for loc in to_retire:
        loc.retired_at = now
        loc.save(update_fields=["retired_at"])
        result.retired.append(loc.code)

    # Create cells that are inside the new bounds but don't exist (or were retired).
    for r in range(1, rows + 1):
        for c in range(1, columns + 1):
            if (r, c) not in active:
                loc = Location.objects.create(warehouse=warehouse, row=r, column=c, active_from=now)
                result.created.append(loc.code)

    warehouse.rows = rows
    warehouse.columns = columns
    warehouse.save(update_fields=["rows", "columns"])
    return result


def storage_capacity(warehouse: Warehouse, at=None) -> int:
    """Number of storage locations (transfer point excluded) active at time `at` (default: now)."""
    return Location.objects.filter(warehouse=warehouse).storage().active(at).count()
