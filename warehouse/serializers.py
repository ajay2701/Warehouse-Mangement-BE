"""
Serializers for the warehouse API.

Input serializers only check *shape*: required keys are present and values
have the right JSON type (e.g. "5" → 5). The business rules (trimming, blank,
length, quantity range, location, conflicts) live in the service layer, so
each rule and its message is defined once.
"""

from rest_framework import serializers

from warehouse.labels import column_label
from warehouse.models import Location, MovementType, Pallet, Shuttle, StockMovement, Warehouse


class LoadPalletSerializer(serializers.Serializer):
    # Optional: needed only when more than one warehouse exists.
    warehouse = serializers.IntegerField(required=False, min_value=1)
    location = serializers.CharField(trim_whitespace=False, allow_blank=True)
    pallet_number = serializers.CharField(trim_whitespace=False, allow_blank=True)
    barcode = serializers.CharField(trim_whitespace=False, allow_blank=True)
    product_name = serializers.CharField(trim_whitespace=False, allow_blank=True)
    # Accepts 5 and "5"; rejects "abc", 5.5 and true. Range is checked by the service.
    quantity = serializers.IntegerField()


class PalletSerializer(serializers.ModelSerializer):
    """A pallet as returned by the API."""

    location = serializers.CharField(source="location.code", read_only=True)
    warehouse = serializers.IntegerField(source="location.warehouse_id", read_only=True)

    class Meta:
        model = Pallet
        fields = [
            "id", "pallet_number", "barcode", "product_name", "quantity",
            "status", "location", "warehouse", "loaded_at", "unloaded_at",
        ]
        read_only_fields = fields


class CellPalletSerializer(serializers.ModelSerializer):
    """The pallet shown inside a map cell (pallet details panel)."""

    loaded_by = serializers.CharField(read_only=True, allow_null=True)

    class Meta:
        model = Pallet
        fields = ["id", "pallet_number", "barcode", "product_name", "quantity", "loaded_at", "loaded_by"]
        read_only_fields = fields


class CellSerializer(serializers.ModelSerializer):
    """
    One map cell. `state` is what the UI colours by:
      "transfer_point" | "occupied" | "free"
    """

    column_label = serializers.SerializerMethodField()
    state = serializers.SerializerMethodField()
    pallet = CellPalletSerializer(source="current_pallet", read_only=True, allow_null=True)

    class Meta:
        model = Location
        fields = ["code", "row", "column", "column_label", "is_transfer_point", "state", "pallet"]
        read_only_fields = fields

    def get_column_label(self, cell) -> str:
        return column_label(cell.column)

    def get_state(self, cell) -> str:
        if cell.is_transfer_point:
            return "transfer_point"
        return "occupied" if cell.current_pallet else "free"


class WarehouseSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = Warehouse
        fields = ["id", "name", "rows", "columns"]
        read_only_fields = fields


class MovementFilterSerializer(serializers.Serializer):
    """Validates the query string of GET /api/movements/. Every filter is optional."""

    type = serializers.ChoiceField(choices=MovementType.values, required=False)
    pallet = serializers.IntegerField(min_value=1, required=False)
    pallet_number = serializers.CharField(required=False)
    location = serializers.CharField(required=False)
    user = serializers.CharField(required=False)
    warehouse = serializers.IntegerField(min_value=1, required=False)
    # ISO 8601. A date alone ("2026-11-28") means midnight in TIME_ZONE.
    since = serializers.DateTimeField(required=False)
    before = serializers.DateTimeField(required=False)

    def to_internal_value(self, data):
        # Accept ?type=load as well as ?type=LOAD.
        if "type" in data:
            data = data.copy()
            data["type"] = data["type"].upper()
        return super().to_internal_value(data)

    def validate(self, attrs):
        if attrs.get("since") and attrs.get("before") and attrs["since"] >= attrs["before"]:
            raise serializers.ValidationError({"before": ["before must be later than since."]})
        return attrs


class MovementSerializer(serializers.ModelSerializer):
    type = serializers.CharField(source="movement_type", read_only=True)
    performed_by = serializers.CharField(source="performed_by.username", read_only=True)
    location = serializers.CharField(source="pallet.location.code", read_only=True)
    warehouse = serializers.IntegerField(source="pallet.location.warehouse_id", read_only=True)
    pallet = serializers.SerializerMethodField()

    class Meta:
        model = StockMovement
        fields = ["id", "type", "created_at", "performed_by", "location", "warehouse", "pallet"]
        read_only_fields = fields

    def get_pallet(self, movement) -> dict:
        p = movement.pallet
        return {
            "id": p.pk, "pallet_number": p.pallet_number, "barcode": p.barcode,
            "product_name": p.product_name, "quantity": p.quantity,
        }


class ShuttleSerializer(serializers.ModelSerializer):
    """Stored shuttle values. Read-only: the brief needs no editing or simulation."""

    status_label = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = Shuttle
        fields = ["id", "identifier", "status", "status_label", "battery_percent", "updated_at"]
        read_only_fields = fields


class DashboardPalletSerializer(serializers.ModelSerializer):
    """A row of the dashboard's in-stock table: what is where, since when, and who put it there."""

    location = serializers.CharField(source="location.code", read_only=True)
    loaded_by = serializers.CharField(read_only=True, allow_null=True)

    class Meta:
        model = Pallet
        fields = ["id", "location", "pallet_number", "barcode", "product_name", "quantity", "loaded_at", "loaded_by"]
        read_only_fields = fields
