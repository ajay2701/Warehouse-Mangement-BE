"""Top-level URL routing. Feature apps add their own `include(...)` entries here."""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from config import views

urlpatterns = [
    path("health/", views.health, name="health"),
    path("api/auth/", include("accounts.urls")),
    path("api/users/", include("accounts.user_urls")),
    path("api/", include("warehouse.urls")),
]

# Local development only by default (see ADMIN_ENABLED in settings.py).
if settings.ADMIN_ENABLED:
    urlpatterns.append(path("admin/", admin.site.urls))
