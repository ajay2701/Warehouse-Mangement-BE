"""
Warehouse floor models.

Nothing about the floor's size is hardcoded: a Warehouse stores its rows and
columns, and each grid cell is a Location row. The brief's 5x5 floor is just
the seeded default.
"""

from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone

from warehouse.labels import location_code


class Warehouse(models.Model):
    name = models.CharField(max_length=100, unique=True)
    rows = models.PositiveIntegerField()
    columns = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(rows__gte=1), name="warehouse_rows_gte_1"),
            models.CheckConstraint(condition=Q(columns__gte=1), name="warehouse_columns_gte_1"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.rows}x{self.columns})"


class LocationQuerySet(models.QuerySet):
    def active(self, at=None):
        """Cells usable at time `at` (default: now)."""
        at = at or timezone.now()
        return self.filter(active_from__lte=at).filter(Q(retired_at__isnull=True) | Q(retired_at__gt=at))

    def storage(self):
        """Cells that can hold a pallet: everything except the transfer point."""
        return self.filter(is_transfer_point=False)


class Location(models.Model):
    """
    One grid cell during one active period.

    Shrinking the grid sets `retired_at` instead of deleting the row, so pallets
    and movements that reference it stay valid. If the cell is added back later,
    it gets a new row. Uniqueness rules therefore only apply to active cells
    (`retired_at IS NULL`).
    """

    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT, related_name="locations")
    row = models.PositiveIntegerField()
    column = models.PositiveIntegerField()
    code = models.CharField(max_length=16, editable=False)
    is_transfer_point = models.BooleanField(default=False)
    active_from = models.DateTimeField(default=timezone.now)
    retired_at = models.DateTimeField(null=True, blank=True)

    objects = LocationQuerySet.as_manager()

    class Meta:
        ordering = ["warehouse_id", "row", "column"]
        constraints = [
            models.CheckConstraint(condition=Q(row__gte=1), name="location_row_gte_1"),
            models.CheckConstraint(condition=Q(column__gte=1), name="location_column_gte_1"),
            # A cell can't be retired before it became active.
            models.CheckConstraint(
                condition=Q(retired_at__isnull=True) | Q(retired_at__gte=F("active_from")),
                name="location_retired_after_active",
            ),
            # The transfer point is never retired.
            models.CheckConstraint(
                condition=Q(is_transfer_point=False) | Q(retired_at__isnull=True),
                name="location_transfer_point_not_retired",
            ),
            # Among ACTIVE cells: one per (row, column), one per code, one transfer point.
            models.UniqueConstraint(
                fields=["warehouse", "row", "column"],
                condition=Q(retired_at__isnull=True),
                name="location_unique_active_cell",
            ),
            models.UniqueConstraint(
                fields=["warehouse", "code"],
                condition=Q(retired_at__isnull=True),
                name="location_unique_active_code",
            ),
            models.UniqueConstraint(
                fields=["warehouse"],
                condition=Q(is_transfer_point=True),
                name="location_one_transfer_point_per_warehouse",
            ),
        ]

    def save(self, *args, **kwargs):
        # The code is always derived from row and column, so the two can't disagree.
        self.code = location_code(self.row, self.column)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.code

    @property
    def is_active(self) -> bool:
        return self.retired_at is None


class PalletStatus(models.TextChoices):
    IN_STOCK = "IN_STOCK", "In stock"
    UNLOADED = "UNLOADED", "Unloaded"


class PalletQuerySet(models.QuerySet):
    def in_stock(self):
        return self.filter(status=PalletStatus.IN_STOCK)

    def present_at(self, at):
        """
        Pallets that were in the warehouse at time `at`.
        Loaded at or before `at`, and not yet unloaded at `at`.
        """
        return self.filter(loaded_at__lte=at).filter(Q(unloaded_at__isnull=True) | Q(unloaded_at__gt=at))


IN_STOCK = Q(status=PalletStatus.IN_STOCK)


class Pallet(models.Model):
    """
    One stay of a pallet in the warehouse: loaded once, unloaded at most once.

    Rows are never deleted. Unloading sets status=UNLOADED and unloaded_at, and
    keeps `location`, so history ("what was in B3 last Tuesday, in which
    warehouse?") stays answerable. Loading the same pallet number again later
    creates a new row.
    """

    pallet_number = models.CharField(max_length=50)
    barcode = models.CharField(max_length=64)
    product_name = models.CharField(max_length=200)
    quantity = models.PositiveIntegerField()
    status = models.CharField(max_length=10, choices=PalletStatus.choices, default=PalletStatus.IN_STOCK)
    # The storage location of this stay. Kept after unload.
    location = models.ForeignKey(Location, on_delete=models.PROTECT, related_name="pallets")
    loaded_at = models.DateTimeField(default=timezone.now, db_index=True)
    unloaded_at = models.DateTimeField(null=True, blank=True, db_index=True)

    objects = PalletQuerySet.as_manager()

    class Meta:
        ordering = ["-loaded_at"]
        constraints = [
            # --- Uniqueness, only among pallets currently in stock ---------
            # One pallet per storage location.
            models.UniqueConstraint(
                fields=["location"], condition=IN_STOCK, name="pallet_one_in_stock_per_location",
            ),
            # A physical pallet / barcode can only be in one place. Case-insensitive.
            models.UniqueConstraint(
                Lower("pallet_number"), condition=IN_STOCK, name="pallet_number_unique_in_stock",
            ),
            models.UniqueConstraint(
                Lower("barcode"), condition=IN_STOCK, name="pallet_barcode_unique_in_stock",
            ),
            # --- Value rules -----------------------------------------------
            models.CheckConstraint(condition=Q(quantity__gte=1), name="pallet_quantity_gte_1"),
            models.CheckConstraint(condition=Q(status__in=PalletStatus.values), name="pallet_status_valid"),
            models.CheckConstraint(condition=~Q(pallet_number=""), name="pallet_number_not_blank"),
            models.CheckConstraint(condition=~Q(barcode=""), name="pallet_barcode_not_blank"),
            models.CheckConstraint(condition=~Q(product_name=""), name="pallet_product_not_blank"),
            # --- State consistency -----------------------------------------
            # IN_STOCK has no unloaded_at; UNLOADED must have one. No half-unloaded rows.
            models.CheckConstraint(
                condition=(
                    (Q(status=PalletStatus.IN_STOCK) & Q(unloaded_at__isnull=True))
                    | (Q(status=PalletStatus.UNLOADED) & Q(unloaded_at__isnull=False))
                ),
                name="pallet_status_matches_unloaded_at",
            ),
            models.CheckConstraint(
                condition=Q(unloaded_at__isnull=True) | Q(unloaded_at__gte=F("loaded_at")),
                name="pallet_unloaded_after_loaded",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.pallet_number} @ {self.location.code} ({self.status})"

    @property
    def is_in_stock(self) -> bool:
        return self.status == PalletStatus.IN_STOCK


class MovementType(models.TextChoices):
    LOAD = "LOAD", "Load (A1 to storage)"
    UNLOAD = "UNLOAD", "Unload (storage to A1)"


class AppendOnlyError(Exception):
    """Raised on any attempt to change or delete an audit-log entry."""


class StockMovementQuerySet(models.QuerySet):
    # Bulk operations skip save()/delete() on the model, so block them here too.
    def update(self, **kwargs):
        raise AppendOnlyError("stock movements cannot be updated")

    def delete(self):
        raise AppendOnlyError("stock movements cannot be deleted")


class StockMovement(models.Model):
    """
    Append-only audit log: one row per load or unload.

    The location is not stored here: it is the pallet's location, which never
    changes during a stay. A pallet has exactly one LOAD and at most one UNLOAD.
    """

    movement_type = models.CharField(max_length=10, choices=MovementType.choices)
    pallet = models.ForeignKey(Pallet, on_delete=models.PROTECT, related_name="movements")
    performed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="stock_movements",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    objects = StockMovementQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(movement_type__in=MovementType.values), name="movement_type_valid",
            ),
            # At most one LOAD and one UNLOAD per pallet stay.
            models.UniqueConstraint(fields=["pallet", "movement_type"], name="movement_one_per_type_per_pallet"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise AppendOnlyError("stock movements cannot be updated")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise AppendOnlyError("stock movements cannot be deleted")

    def __str__(self) -> str:
        return f"{self.movement_type} {self.pallet.pallet_number} by {self.performed_by} at {self.created_at:%Y-%m-%d %H:%M}"


class ShuttleStatus(models.TextChoices):
    IDLE = "IDLE", "Idle"
    BUSY = "BUSY", "Busy"
    CHARGING = "CHARGING", "Charging"
    OFFLINE = "OFFLINE", "Offline"
    ERROR = "ERROR", "Error"


class Shuttle(models.Model):
    """
    A shuttle that moves pallets between the transfer point and storage.
    The brief needs one, read-only in the app; the table allows several per warehouse.
    """

    warehouse = models.ForeignKey(Warehouse, on_delete=models.PROTECT, related_name="shuttles")
    identifier = models.CharField(max_length=20)
    status = models.CharField(max_length=10, choices=ShuttleStatus.choices, default=ShuttleStatus.IDLE)
    battery_percent = models.PositiveSmallIntegerField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["identifier"]
        constraints = [
            # Case-insensitive: "SH-01" and "sh-01" are the same shuttle.
            models.UniqueConstraint(Lower("identifier"), name="shuttle_identifier_unique"),
            models.CheckConstraint(condition=~Q(identifier=""), name="shuttle_identifier_not_blank"),
            models.CheckConstraint(condition=Q(status__in=ShuttleStatus.values), name="shuttle_status_valid"),
            models.CheckConstraint(
                condition=Q(battery_percent__gte=0) & Q(battery_percent__lte=100),
                name="shuttle_battery_0_to_100",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.identifier} ({self.status}, {self.battery_percent}%)"
