"""
Request body size limit for every endpoint.

Django checks DATA_UPLOAD_MAX_MEMORY_SIZE only when `request.body` or
`request.POST` is used. DRF reads the request stream directly instead, so
without this check any endpoint (even login, without a token) would read and
parse a body of any size.

The check uses the declared Content-Length, which is enough: Django never reads
more than that many bytes from the connection, and reads nothing when it is
missing or invalid. It runs before authentication, the login rate limit and
JSON parsing, so a refused request costs almost nothing.
"""

from django.conf import settings
from django.http import JsonResponse


def too_large_response(limit: int) -> JsonResponse:
    # Same shape as config/api_errors.py, so the UI shows `detail` as usual.
    # KB only when exact, so the stated limit is never more than the real one.
    size = f"{limit // 1024} KB" if limit % 1024 == 0 else f"{limit} bytes"
    message = f"The request body is too large (at most {size})."
    return JsonResponse({"detail": message, "code": "too_large", "field": None, "errors": {}}, status=413)


class BodySizeLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Read per request (not once at startup), so tests can change it.
        limit = settings.DATA_UPLOAD_MAX_MEMORY_SIZE  # None = no limit (Django's meaning)
        if limit is not None and self.declared_length(request) > limit:
            return too_large_response(limit)
        return self.get_response(request)

    @staticmethod
    def declared_length(request) -> int:
        # Invalid or missing: Django reads no body, so there is nothing to limit.
        try:
            return int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            return 0
