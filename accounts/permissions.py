"""
Role-based permission classes for API views.

Authentication answers "who are you?" (401 if unknown).
These classes answer "may you do this?" (403 if not).

Each class asks a capability question on the User model instead of comparing
role names, so the role-to-feature mapping lives in one place (accounts/models.py).

Usage in a view:
    permission_classes = [CanOperateStock]
"""

from rest_framework.permissions import BasePermission


class _CapabilityPermission(BasePermission):
    """Allow active, authenticated users whose `capability` property is True."""

    capability: str = ""  # name of a boolean property on User, set by subclasses

    def has_permission(self, request, view) -> bool:
        user = request.user
        # Anonymous → False. DRF then answers 401 (not 403), because the view's
        # authentication class supplies a WWW-Authenticate header.
        if not (user and user.is_authenticated and user.is_active):
            return False
        # Unknown capability or a missing attribute → deny (fail closed).
        return getattr(user, self.capability, False) is True


class CanOperateStock(_CapabilityPermission):
    """Load and unload pallets: technicians and admins."""

    capability = "can_operate_stock"
    message = "Your role is not allowed to load or unload pallets."


class CanViewDashboard(_CapabilityPermission):
    """Dashboard and history: auditors and admins."""

    capability = "can_view_dashboard"
    message = "Your role is not allowed to view the dashboard."


class CanManageUsers(_CapabilityPermission):
    """User administration: admins only."""

    capability = "can_manage_users"
    message = "Only admins can manage users."
