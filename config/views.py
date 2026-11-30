"""Project-level views that don't belong to a feature app."""

from django.db import connection
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe


@never_cache   # proxies and browsers must not cache a readiness answer
@require_safe  # GET and HEAD only; anything else gets 405
def health(request):
    """
    Public readiness check, used by the evaluator (`ready_path`) and hosting providers.

    Returns 200 only when the app can actually reach its database.
    Returns 503 if it can't, so "ready" means usable, not just "process is running".
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        return JsonResponse({"status": "error", "database": "unavailable"}, status=503)

    return JsonResponse({"status": "ok", "database": "ok"})
