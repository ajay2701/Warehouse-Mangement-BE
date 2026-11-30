"""
The error shape every app's views return for 400/404/409:

    {"detail": "<message to show>", "code": "<stable id>", "field": "<input or null>",
     "errors": {"<field>": ["<message>", ...]}}

401 and 403 come from DRF before the view runs and contain only "detail".
So the UI can always show `detail`, and use `errors` to highlight inputs.
Shared here so one app never imports another app's views.
"""

from rest_framework import status
from rest_framework.response import Response


def error_response(http_status, message, *, code, field=None, errors=None):
    if errors is None:
        errors = {field: [message]} if field else {}
    return Response(
        {"detail": message, "code": code, "field": field, "errors": errors},
        status=http_status,
    )


def validation_error_response(serializer_errors):
    """Serializer errors → the common shape. `detail` is the first message."""
    field, messages = next(iter(serializer_errors.items()))
    return error_response(
        status.HTTP_400_BAD_REQUEST, f"{field}: {messages[0]}",
        code="invalid", field=field, errors=serializer_errors,
    )
