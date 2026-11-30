"""
Warehouse API views.

Views are thin: parse the request, call a service, turn the result or the
domain error into an HTTP response. No business rules live here.

Errors (400/404/409) use the shared shape in config/api_errors.py.
"""

from django.utils import timezone
from rest_framework import status
from rest_framework.pagination import CursorPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.permissions import CanOperateStock, CanViewDashboard
from config.api_errors import error_response, validation_error_response
from warehouse.exceptions import InvalidStockRequest, StockConflict, StockError, StockPermissionError
from warehouse.models import Warehouse
from warehouse.selectors import (
    in_stock_pallets,
    map_cell,
    map_cells,
    movement_counts,
    movements,
    occupancy_history,
    window_start,
)
from warehouse.serializers import (
    CellSerializer,
    DashboardPalletSerializer,
    LoadPalletSerializer,
    MovementFilterSerializer,
    MovementSerializer,
    PalletSerializer,
    ShuttleSerializer,
    WarehouseSummarySerializer,
)
from warehouse.services.stock import load_pallet, unload_pallet


def stock_error_response(exc: StockError):
    """Map each domain error class to its HTTP status."""
    if isinstance(exc, StockPermissionError):
        http_status = status.HTTP_403_FORBIDDEN
    elif isinstance(exc, StockConflict):
        http_status = status.HTTP_409_CONFLICT
    elif isinstance(exc, InvalidStockRequest) and exc.field == "pallet" and exc.code in ("not_found", "invalid"):
        # The pallet id comes from the URL: unknown or impossible (e.g. beyond the
        # id column's range) both mean "no such resource".
        http_status = status.HTTP_404_NOT_FOUND
    else:
        http_status = status.HTTP_400_BAD_REQUEST
    return error_response(http_status, exc.message, code=exc.code, field=exc.field)


def resolve_warehouse(warehouse_id):
    """
    The warehouse to load into. Optional while there is only one, so the UI
    doesn't need to know ids; required once there are several (no guessing).
    Returns (warehouse, None) or (None, error_response).
    """
    if warehouse_id is not None:
        warehouse = Warehouse.objects.filter(pk=warehouse_id).first()
        if warehouse is None:
            return None, error_response(
                status.HTTP_400_BAD_REQUEST, f"Warehouse {warehouse_id} does not exist.", code="not_found", field="warehouse",
            )
        return warehouse, None
    warehouses = list(Warehouse.objects.all()[:2])
    if len(warehouses) == 1:
        return warehouses[0], None
    if not warehouses:
        return None, error_response(status.HTTP_400_BAD_REQUEST, "No warehouse has been set up yet.", code="no_warehouse", field="warehouse")
    return None, error_response(
        status.HTTP_400_BAD_REQUEST, "Several warehouses exist; say which one.", code="required", field="warehouse",
    )


class LoadPalletView(APIView):
    """POST /api/pallets/ — load a pallet into a storage cell. 201 with the pallet."""

    permission_classes = [CanOperateStock]

    def post(self, request):
        serializer = LoadPalletSerializer(data=request.data)
        if not serializer.is_valid():
            return validation_error_response(serializer.errors)
        data = serializer.validated_data

        warehouse, error = resolve_warehouse(data.get("warehouse"))
        if error:
            return error
        try:
            pallet = load_pallet(
                user=request.user,
                warehouse=warehouse,
                location_code=data["location"],
                pallet_number=data["pallet_number"],
                barcode=data["barcode"],
                product_name=data["product_name"],
                quantity=data["quantity"],
            )
        except StockError as exc:
            return stock_error_response(exc)
        return Response(PalletSerializer(pallet).data, status=status.HTTP_201_CREATED)


class UnloadPalletView(APIView):
    """POST /api/pallets/<id>/unload/ — take a pallet out of storage. 200 with the pallet."""

    permission_classes = [CanOperateStock]

    def post(self, request, pallet_id: int):
        try:
            pallet = unload_pallet(user=request.user, pallet_id=pallet_id)
        except StockError as exc:
            return stock_error_response(exc)
        return Response(PalletSerializer(pallet).data, status=status.HTTP_200_OK)


def warehouse_from_query(request):
    """Like resolve_warehouse, but reads `?warehouse=<id>` from the URL."""
    raw = request.query_params.get("warehouse")
    if raw is None:
        return resolve_warehouse(None)
    if not raw.isdigit() or int(raw) < 1:
        return None, error_response(
            status.HTTP_400_BAD_REQUEST, "warehouse must be a positive whole number.", code="invalid", field="warehouse",
        )
    return resolve_warehouse(int(raw))


class LocationMapView(APIView):
    """
    GET /api/locations/ — everything the warehouse map needs, in one response.
    Any logged-in role may read it.

    The grid size comes from the data (`rows`, `columns`), never from the UI.
    """

    def get(self, request):
        warehouse, error = warehouse_from_query(request)
        if error:
            return error
        cells = map_cells(warehouse)
        storage = [c for c in cells if not c.is_transfer_point]
        occupied = sum(1 for c in storage if c.current_pallet)
        return Response({
            "warehouse": WarehouseSummarySerializer(warehouse).data,
            "summary": {"storage_total": len(storage), "occupied": occupied, "free": len(storage) - occupied},
            "cells": CellSerializer(cells, many=True).data,
        })


class LocationDetailView(APIView):
    """GET /api/locations/<code>/ — one cell, with its pallet if occupied."""

    def get(self, request, code: str):
        warehouse, error = warehouse_from_query(request)
        if error:
            return error
        cell = map_cell(warehouse, code)
        if cell is None:
            return error_response(
                status.HTTP_404_NOT_FOUND, f"Location {code.strip().upper()} does not exist.",
                code="not_found", field="location",
            )
        return Response(CellSerializer(cell).data)


class MovementPagination(CursorPagination):
    """
    Cursor ("older than this row") pagination, not page numbers: new movements
    keep arriving at the top, and with page numbers a row would slide from page 1
    to page 2 and be shown twice. A cursor stays stable while rows are added.
    """

    ordering = ("-created_at", "-id")  # -id breaks ties between equal timestamps
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 200


class MovementListView(APIView):
    """GET /api/movements/ — the load/unload audit log. Auditors and admins (inspection)."""

    permission_classes = [CanViewDashboard]

    def get(self, request):
        filters = MovementFilterSerializer(data=request.query_params)
        if not filters.is_valid():
            return validation_error_response(filters.errors)
        f = filters.validated_data
        qs = movements(
            movement_type=f.get("type"), pallet_id=f.get("pallet"), pallet_number=f.get("pallet_number"),
            location=f.get("location"), username=f.get("user"), warehouse_id=f.get("warehouse"),
            since=f.get("since"), before=f.get("before"),
        )
        paginator = MovementPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        return paginator.get_paginated_response(MovementSerializer(page, many=True).data)


class ShuttleListView(APIView):
    """
    GET /api/shuttles/ — the warehouse's shuttles with their stored status. Any role.
    The brief shows one shuttle; returning a list means a second one needs no API change.
    """

    def get(self, request):
        warehouse, error = warehouse_from_query(request)
        if error:
            return error
        return Response({
            "warehouse": WarehouseSummarySerializer(warehouse).data,
            "shuttles": ShuttleSerializer(warehouse.shuttles.order_by("identifier"), many=True).data,
        })


DASHBOARD_DEFAULT_DAYS = 7  # the brief asks for "the past seven days"
DASHBOARD_MAX_DAYS = 90     # keeps one request bounded; still 2 queries for the history


class DashboardView(APIView):
    """
    GET /api/dashboard/ — current counts, daily history and current stock. Auditors and admins.

    Daily values are measured at the end of each day in TIME_ZONE (see
    selectors.day_measure_points). `?days=` changes the window (default 7).
    """

    permission_classes = [CanViewDashboard]

    def get(self, request):
        warehouse, error = warehouse_from_query(request)
        if error:
            return error
        raw_days = request.query_params.get("days", str(DASHBOARD_DEFAULT_DAYS))
        if not raw_days.isdigit() or not 1 <= int(raw_days) <= DASHBOARD_MAX_DAYS:
            return error_response(
                status.HTTP_400_BAD_REQUEST, f"days must be a whole number from 1 to {DASHBOARD_MAX_DAYS}.",
                code="invalid", field="days",
            )
        days = int(raw_days)

        now = timezone.now()
        history = occupancy_history(warehouse, days, now)
        pallets = in_stock_pallets(warehouse)
        capacity = history[-1]["capacity"]  # today's point is "now"
        occupied = len(pallets)
        return Response({
            "warehouse": WarehouseSummarySerializer(warehouse).data,
            "time_zone": timezone.get_current_timezone_name(),
            "generated_at": now,
            "current": {
                "capacity": capacity,
                "occupied": occupied,
                "free": capacity - occupied,
                "occupancy_percent": round(100 * occupied / capacity, 1) if capacity else 0.0,
            },
            "history": history,
            "activity": movement_counts(warehouse, since=window_start(days, now)),
            "pallets": DashboardPalletSerializer(pallets, many=True).data,
        })
