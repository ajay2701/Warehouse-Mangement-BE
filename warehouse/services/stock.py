"""
Loading and unloading pallets.

Every stock change goes through these functions, so the business rules live in
one place and the API, management commands and tests all share them.

Order of checks in load_pallet (cheapest and most basic first):
  1. the user may move stock                      → StockPermissionError (403)
  2. inputs are well-formed                        → InvalidStockRequest  (400)
  3. the destination exists, is active, is not A1  → InvalidStockRequest  (400)
  4. the destination is empty                      → StockConflict        (409)
  5. pallet number / barcode not already in stock  → StockConflict        (409)
Only then are the Pallet and its LOAD movement written, in one transaction.
"""

from django.db import IntegrityError, transaction
from django.db.backends.base.operations import BaseDatabaseOperations
from django.utils import timezone

from warehouse.exceptions import InvalidStockRequest, StockConflict, StockPermissionError
from warehouse.models import Location, MovementType, Pallet, PalletStatus, StockMovement, Warehouse

# Largest quantity every supported database can store in a PositiveIntegerField.
# SQLite allows more than Postgres; using Django's portable default keeps the
# rule identical locally and when hosted.
MAX_QUANTITY = BaseDatabaseOperations.integer_field_ranges["PositiveIntegerField"][1]


def _max_length(field_name: str) -> int:
    """Read the limit from the model, so it is defined in exactly one place."""
    return Pallet._meta.get_field(field_name).max_length


def _clean_text(field: str, value, label: str) -> str:
    if not isinstance(value, str):
        raise InvalidStockRequest(f"{label} must be text.", field=field)
    value = value.strip()
    if not value:
        raise InvalidStockRequest(f"{label} is required.", field=field, code="required")
    limit = _max_length(field)
    if len(value) > limit:
        raise InvalidStockRequest(f"{label} must be at most {limit} characters.", field=field, code="too_long")
    return value


def _clean_quantity(value) -> int:
    # bool is a subclass of int in Python, so True would otherwise count as 1.
    if not isinstance(value, int) or isinstance(value, bool):
        raise InvalidStockRequest("Quantity must be a whole number.", field="quantity")
    if value < 1:
        raise InvalidStockRequest("Quantity must be at least 1.", field="quantity", code="min_value")
    if value > MAX_QUANTITY:
        raise InvalidStockRequest(f"Quantity must be at most {MAX_QUANTITY}.", field="quantity", code="max_value")
    return value


def _lock_destination(warehouse: Warehouse, code, now) -> Location:
    """Find the active cell for `code` and lock its row until the transaction ends."""
    if not isinstance(code, str) or not code.strip():
        raise InvalidStockRequest("Location is required.", field="location", code="required")
    code = code.strip().upper()

    cells = Location.objects.filter(warehouse=warehouse, code=code)
    location = cells.active(now).select_for_update().first()
    if location is None:
        if cells.filter(retired_at__lte=now).exists():  # removed by a resize
            raise InvalidStockRequest(
                f"Location {code} is not in use (it was removed from the grid).", field="location", code="retired",
            )
        if cells.exists():  # added by a resize after `now`
            raise InvalidStockRequest(f"Location {code} was not in use yet at that time.", field="location", code="not_active")
        raise InvalidStockRequest(f"Location {code} does not exist.", field="location", code="not_found")
    if location.is_transfer_point:
        raise InvalidStockRequest(
            f"{code} is the transfer point; pallets cannot be stored there.",
            field="location",
            code="transfer_point",
        )
    return location


def _raise_if_conflict(location: Location, pallet_number: str, barcode: str) -> None:
    """Raise StockConflict if the cell is taken or the pallet/barcode is already in stock."""
    in_stock = Pallet.objects.in_stock()
    occupant = in_stock.filter(location=location).first()
    if occupant:
        raise StockConflict(
            f"Location {location.code} is already occupied by pallet {occupant.pallet_number}.",
            field="location",
            code="occupied",
        )
    # Case-insensitive, matching the database's LOWER(...) unique indexes.
    clash = in_stock.filter(pallet_number__iexact=pallet_number).select_related("location").first()
    if clash:
        raise StockConflict(
            f"Pallet {clash.pallet_number} is already in stock at {clash.location.code}.",
            field="pallet_number",
            code="duplicate",
        )
    clash = in_stock.filter(barcode__iexact=barcode).select_related("location").first()
    if clash:
        raise StockConflict(
            f"Barcode {clash.barcode} is already in stock at {clash.location.code}.",
            field="barcode",
            code="duplicate",
        )


@transaction.atomic
def load_pallet(
    *, user, warehouse: Warehouse, location_code, pallet_number, barcode, product_name, quantity, now=None,
) -> Pallet:
    """
    Move a pallet from the transfer point into an empty storage cell.

    Concurrency (two technicians press Load at the same moment):
      - Same cell: the destination row is locked, so the second request waits
        until the first commits, then sees the cell occupied → StockConflict.
      - Same pallet number or barcode, different cells: the locks don't overlap,
        so both pass the checks. The database's partial unique index lets only
        one INSERT succeed; the other gets IntegrityError, which we turn back
        into the same StockConflict by re-running the checks.
    Either way exactly one load succeeds and the other gets a clear 409.
    """
    if not (user and user.is_authenticated and user.is_active and user.can_operate_stock):
        raise StockPermissionError("Your role is not allowed to load pallets.", code="forbidden")

    pallet_number = _clean_text("pallet_number", pallet_number, "Pallet number")
    barcode = _clean_text("barcode", barcode, "Barcode")
    product_name = _clean_text("product_name", product_name, "Product name")
    quantity = _clean_quantity(quantity)

    now = now or timezone.now()
    location = _lock_destination(warehouse, location_code, now)
    _raise_if_conflict(location, pallet_number, barcode)

    try:
        # Savepoint: if the INSERT fails, only this block is rolled back and the
        # outer transaction stays usable for the follow-up queries below.
        with transaction.atomic():
            pallet = Pallet.objects.create(
                pallet_number=pallet_number,
                barcode=barcode,
                product_name=product_name,
                quantity=quantity,
                location=location,
                loaded_at=now,
            )
    except IntegrityError:
        # Another request won the race between our checks and our INSERT.
        # Its row is committed now, so the checks find it and raise the right error.
        _raise_if_conflict(location, pallet_number, barcode)
        raise  # not a stock conflict: a real bug, so let it surface
    StockMovement.objects.create(movement_type=MovementType.LOAD, pallet=pallet, performed_by=user, created_at=now)
    return pallet


def _clean_pallet_id(value) -> int:
    # No upper bound needed: since Django 5.0 a lookup with an integer beyond the
    # column's range returns no rows instead of a database overflow error.
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise InvalidStockRequest("Pallet id must be a positive whole number.", field="pallet", code="invalid")
    return value


@transaction.atomic
def unload_pallet(*, user, pallet_id, now=None) -> Pallet:
    """
    Move an in-stock pallet from its cell back to the transfer point.

    The pallet is chosen by id, not by cell code: if the UI showed PAL-1 in B3
    but someone else has since swapped it for PAL-2, unloading "B3" would remove
    the wrong pallet. By id, the stale request fails with a clear 409 instead.

    The row is kept (status=UNLOADED, unloaded_at set, location unchanged) so
    history stays answerable, and an UNLOAD movement is appended.

    Concurrency (two technicians unload the same pallet at once):
      - The pallet row is locked, so the second request waits, then sees
        UNLOADED → StockConflict.
      - Backstop: UNIQUE(pallet, movement_type) allows only one UNLOAD row. If
        a second unload ever got past the lock, its INSERT fails and the whole
        unload is rolled back as the same StockConflict.
    """
    if not (user and user.is_authenticated and user.is_active and user.can_operate_stock):
        raise StockPermissionError("Your role is not allowed to unload pallets.", code="forbidden")
    pallet_id = _clean_pallet_id(pallet_id)

    pallet = Pallet.objects.select_for_update().select_related("location").filter(pk=pallet_id).first()
    if pallet is None:
        raise InvalidStockRequest(f"Pallet {pallet_id} does not exist.", field="pallet", code="not_found")
    if not pallet.is_in_stock:
        raise StockConflict(
            f"Pallet {pallet.pallet_number} was already unloaded from {pallet.location.code}.",
            field="pallet",
            code="already_unloaded",
        )

    now = now or timezone.now()
    if now < pallet.loaded_at:
        # The DB would also refuse this (unloaded_at >= loaded_at), but as a 500.
        raise InvalidStockRequest("A pallet cannot be unloaded before it was loaded.", field="pallet", code="before_load")

    pallet.status = PalletStatus.UNLOADED
    pallet.unloaded_at = now
    pallet.save(update_fields=["status", "unloaded_at"])
    try:
        with transaction.atomic():
            StockMovement.objects.create(
                movement_type=MovementType.UNLOAD, pallet=pallet, performed_by=user, created_at=now,
            )
    except IntegrityError:
        # An UNLOAD for this pallet already exists. Raising here makes the outer
        # transaction roll back the status change above too.
        raise StockConflict(
            f"Pallet {pallet.pallet_number} was already unloaded from {pallet.location.code}.",
            field="pallet",
            code="already_unloaded",
        ) from None
    return pallet
