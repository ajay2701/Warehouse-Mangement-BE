from django.contrib import admin

from warehouse.models import Location, Pallet, Shuttle, StockMovement, Warehouse


@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ("name", "rows", "columns", "created_at")
    # Resizing must go through services.grid.resize_warehouse so cells stay consistent.
    readonly_fields = ("rows", "columns", "created_at")


@admin.register(Location)
class LocationAdmin(admin.ModelAdmin):
    list_display = ("code", "warehouse", "row", "column", "is_transfer_point", "active_from", "retired_at")
    list_filter = ("warehouse", "is_transfer_point")
    search_fields = ("code",)

    # Cells are created and retired only by the grid service.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Pallet)
class PalletAdmin(admin.ModelAdmin):
    list_display = ("pallet_number", "barcode", "product_name", "quantity", "location", "status", "loaded_at", "unloaded_at")
    list_filter = ("status",)
    search_fields = ("pallet_number", "barcode", "product_name")

    # Stock changes only through the load/unload services, which also write the audit log.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ("created_at", "movement_type", "pallet", "performed_by")
    list_filter = ("movement_type",)
    search_fields = ("pallet__pallet_number", "performed_by__username")

    # Append-only audit log.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Shuttle)
class ShuttleAdmin(admin.ModelAdmin):
    # Editable here so demo values can be changed; the app itself only reads them.
    list_display = ("identifier", "warehouse", "status", "battery_percent", "updated_at")
    list_filter = ("status", "warehouse")
