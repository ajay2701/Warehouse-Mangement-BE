from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from accounts.models import User


@admin.register(User)
class WarehouseUserAdmin(UserAdmin):
    """Django's standard user admin, with `role` added to the list and the forms."""

    list_display = ("username", "role", "is_active", "last_login")
    list_filter = ("role", "is_active")
    fieldsets = UserAdmin.fieldsets + (("Warehouse", {"fields": ("role",)}),)
    add_fieldsets = UserAdmin.add_fieldsets + (("Warehouse", {"fields": ("role",)}),)
