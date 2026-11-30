"""
User accounts.

Django's built-in user already has username, password hashing, is_active,
last_login and date_joined. We extend it with a single `role` field, which is
the source of truth for what a user may do in this application.
"""

from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower


class Role(models.TextChoices):
    # value stored in DB, human-readable label
    ADMIN = "admin", "Admin"
    AUDITOR = "auditor", "Auditor"
    TECHNICIAN = "technician", "Technician"


class WarehouseUserManager(UserManager):
    """`createsuperuser` must produce an app admin, not a default auditor."""

    def create_superuser(self, username, email=None, password=None, **extra_fields):
        extra_fields.setdefault("role", Role.ADMIN)
        return super().create_superuser(username, email, password, **extra_fields)


class User(AbstractUser):
    # Least privilege by default: a user created without an explicit role is read-only.
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.AUDITOR)

    objects = WarehouseUserManager()

    class Meta:
        constraints = [
            # `choices` is only checked by forms and serializers. This makes the
            # database itself reject any role outside the three allowed values.
            models.CheckConstraint(
                condition=Q(role__in=Role.values),
                name="accounts_user_role_valid",
            ),
            # Django's own unique index on username is case-sensitive, so "Tech" and
            # "tech" could both exist and be confused. This makes the database
            # reject the second one, even if two admins create them at once.
            models.UniqueConstraint(
                Lower("username"),
                name="accounts_user_username_ci_unique",
                violation_error_message="A user with that username already exists.",
            ),
        ]

    def __str__(self) -> str:
        return self.username

    # --- Role checks --------------------------------------------------------

    @property
    def is_admin(self) -> bool:
        return self.role == Role.ADMIN

    @property
    def is_auditor(self) -> bool:
        return self.role == Role.AUDITOR

    @property
    def is_technician(self) -> bool:
        return self.role == Role.TECHNICIAN

    # --- Capabilities (what the brief allows each role to do) --------------
    # Permission classes and the UI ask these questions, so the role-to-feature
    # mapping lives in exactly one place.

    @property
    def can_operate_stock(self) -> bool:
        """Load and unload pallets: technicians and admins."""
        return self.role in (Role.TECHNICIAN, Role.ADMIN)

    @property
    def can_view_dashboard(self) -> bool:
        """Auditor dashboard: auditors and admins."""
        return self.role in (Role.AUDITOR, Role.ADMIN)

    @property
    def can_manage_users(self) -> bool:
        """User administration: admins only."""
        return self.role == Role.ADMIN
