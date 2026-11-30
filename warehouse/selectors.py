"""
Read-only queries for the API ("selectors"). Services change data; selectors only read it.

The map query uses a fixed number of SQL queries however big the grid is:
  1. the active cells of the warehouse
  2. the in-stock pallets in that warehouse
  3. the LOAD movements of those pallets, with the user (for "loaded by")
Each cell gets a `current_pallet` attribute (a Pallet or None), and each
pallet gets `loaded_by` (a username or None).
"""

from datetime import datetime, time, timedelta

from django.db.models import Count, Prefetch, Q
from django.utils import timezone

from warehouse.models import Location, MovementType, Pallet, StockMovement, Warehouse


def _in_stock_pallets(warehouse: Warehouse):
    load_movements = StockMovement.objects.filter(movement_type=MovementType.LOAD).select_related("performed_by")
    return (
        Pallet.objects.in_stock()
        .filter(location__warehouse=warehouse)
        .prefetch_related(Prefetch("movements", queryset=load_movements, to_attr="load_movements"))
    )


def _attach_pallets(cells: list[Location], pallets) -> list[Location]:
    by_location = {}
    for pallet in pallets:
        load = pallet.load_movements[0] if pallet.load_movements else None
        pallet.loaded_by = load.performed_by.username if load else None
        by_location[pallet.location_id] = pallet
    for cell in cells:
        cell.current_pallet = by_location.get(cell.pk)
    return cells


def map_cells(warehouse: Warehouse) -> list[Location]:
    """Every active cell, in row-then-column order, with its current pallet."""
    now = timezone.now()
    cells = list(Location.objects.filter(warehouse=warehouse).active(now).order_by("row", "column"))
    return _attach_pallets(cells, _in_stock_pallets(warehouse))


def map_cell(warehouse: Warehouse, code: str) -> Location | None:
    """One active cell by code (case-insensitive), with its current pallet; None if there is none."""
    code = code.strip().upper()
    cell = Location.objects.filter(warehouse=warehouse, code=code).active().first()
    if cell is None:
        return None
    return _attach_pallets([cell], _in_stock_pallets(warehouse).filter(location=cell))[0]


def movements(*, movement_type=None, pallet_id=None, pallet_number=None, location=None,
              username=None, warehouse_id=None, since=None, before=None):
    """
    The audit log, newest first, with every filter optional.
    Joins pallet, location and user up front, so a page costs one query.
    `since` is inclusive and `before` exclusive, so consecutive ranges never overlap.
    """
    qs = StockMovement.objects.select_related("pallet__location", "performed_by").order_by("-created_at", "-id")
    if movement_type:
        qs = qs.filter(movement_type=movement_type)
    if pallet_id:
        qs = qs.filter(pallet_id=pallet_id)
    if pallet_number:
        qs = qs.filter(pallet__pallet_number__iexact=pallet_number)
    if location:
        qs = qs.filter(pallet__location__code=location.upper())
    if username:
        qs = qs.filter(performed_by__username__iexact=username)
    if warehouse_id:
        qs = qs.filter(pallet__location__warehouse_id=warehouse_id)
    if since:
        qs = qs.filter(created_at__gte=since)
    if before:
        qs = qs.filter(created_at__lt=before)
    return qs


# --- Dashboard ---------------------------------------------------------------

def day_measure_points(days: int, now=None) -> list[tuple]:
    """
    (local_date, measured_at) for the last `days` days, oldest first, today last.

    measured_at is the end of that day in TIME_ZONE (one microsecond before the
    next local midnight), so a pallet loaded and unloaded on the same day is not
    counted. For today the day isn't over yet, so measured_at is `now`; that is
    why today's point always equals the live map.
    """
    now = now or timezone.now()
    today = timezone.localdate(now)
    tz = timezone.get_current_timezone()
    points = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        next_midnight = timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min), tz)
        points.append((day, min(next_midnight - timedelta(microseconds=1), now)))
    return points


def window_start(days: int, now=None):
    """Local midnight at the start of the oldest day in the window (inclusive)."""
    now = now or timezone.now()
    first_day = timezone.localdate(now) - timedelta(days=days - 1)
    return timezone.make_aware(datetime.combine(first_day, time.min), timezone.get_current_timezone())


def occupancy_history(warehouse: Warehouse, days: int, now=None) -> list[dict]:
    """
    Capacity, occupied and free at the end of each day, from timestamps alone.
    Two queries in total, whatever `days` is: one COUNT(... FILTER ...) per day,
    all inside a single aggregate per table.
    """
    points = day_measure_points(days, now)

    def present(at):  # same rule as Pallet.objects.present_at(at)
        return Q(loaded_at__lte=at) & (Q(unloaded_at__isnull=True) | Q(unloaded_at__gt=at))

    def active(at):  # same rule as Location.objects.active(at)
        return Q(active_from__lte=at) & (Q(retired_at__isnull=True) | Q(retired_at__gt=at))

    occupied = Pallet.objects.filter(location__warehouse=warehouse).aggregate(
        **{f"d{i}": Count("id", filter=present(at)) for i, (_, at) in enumerate(points)}
    )
    capacity = Location.objects.filter(warehouse=warehouse).storage().aggregate(
        **{f"d{i}": Count("id", filter=active(at)) for i, (_, at) in enumerate(points)}
    )
    history = []
    for i, (day, at) in enumerate(points):
        cap, occ = capacity[f"d{i}"], occupied[f"d{i}"]
        history.append({"date": day, "measured_at": at, "capacity": cap, "occupied": occ, "free": cap - occ})
    return history


def movement_counts(warehouse: Warehouse, since) -> dict:
    """Number of LOAD and UNLOAD movements in the warehouse since `since` (one query)."""
    qs = StockMovement.objects.filter(pallet__location__warehouse=warehouse, created_at__gte=since)
    return qs.aggregate(
        loads=Count("id", filter=Q(movement_type=MovementType.LOAD)),
        unloads=Count("id", filter=Q(movement_type=MovementType.UNLOAD)),
    )


def in_stock_pallets(warehouse: Warehouse) -> list[Pallet]:
    """Current stock for the inspection table, in map order, with `loaded_by` attached."""
    pallets = list(_in_stock_pallets(warehouse).select_related("location").order_by("location__row", "location__column"))
    for pallet in pallets:
        load = pallet.load_movements[0] if pallet.load_movements else None
        pallet.loaded_by = load.performed_by.username if load else None
    return pallets
