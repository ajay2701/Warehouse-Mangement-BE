"""
python manage.py seed_demo — prepare demo data on a fresh or existing database.

Safe to run any number of times:
  - Warehouse "Main" (5×5, A1 transfer point): created if missing, never resized
    or replaced if it already exists.
  - Shuttle SH-01: created if missing; an existing one is left as it is.
  - The three demo users, from the six EVAL_* variables: created, or updated to
    the given role and password and reactivated. A changed password also revokes
    that user's tokens. Passwords are never printed.
  - Sample history: added only when the warehouse has no pallets at all, so it
    is never duplicated and never mixed into real data. Nothing is deleted.

The sample history is a fixed plan (SAMPLE_PLAN) of loads and unloads at local
clock times on the previous six days. It runs through the real load/unload
services with back-dated times, so it obeys every rule and writes real
movements, and the dashboard's seven-day chart has the same shape whenever the
seed runs. Pallets still in stock at the end become the current stock.
"""

import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from rest_framework.authtoken.models import Token

from accounts.models import Role, User
from warehouse.exceptions import StockError
from warehouse.models import Pallet, Shuttle, ShuttleStatus, Warehouse
from warehouse.services.grid import create_warehouse
from warehouse.services.stock import load_pallet, unload_pallet

WAREHOUSE_NAME = "Main"
ROWS = COLUMNS = 5
SHUTTLE_ID = "SH-01"

# Role -> the EVAL_* prefix the brief defines for it.
DEMO_USERS = {
    Role.ADMIN: "EVAL_ADMIN",
    Role.AUDITOR: "EVAL_AUDITOR",
    Role.TECHNICIAN: "EVAL_TECHNICIAN",
}


@dataclass(frozen=True)
class SamplePallet:
    cell: str
    number: str
    product: str
    quantity: int
    loaded: tuple[int, str]                 # (days ago, local "HH:MM")
    unloaded: tuple[int, str] | None = None  # None: still in stock


# Days are counted back from today in TIME_ZONE. Times avoid 00:00–03:59, so
# daylight-saving changes (which skip or repeat an hour at night) never hit them.
SAMPLE_PLAN = [
    SamplePallet("B1", "DEMO-001", "Steel bolts M8", 120, (6, "08:00")),
    SamplePallet("C2", "DEMO-002", "Copper wire 2.5 mm", 40, (6, "10:30"), (3, "15:00")),
    SamplePallet("D3", "DEMO-003", "Packing tape", 200, (5, "09:15")),
    SamplePallet("E4", "DEMO-004", "Safety gloves", 60, (5, "11:00"), (1, "09:00")),
    SamplePallet("B5", "DEMO-005", "Hydraulic oil 5 L", 24, (4, "14:00"), (4, "17:30")),  # in and out the same day
    SamplePallet("C4", "DEMO-006", "LED panels", 30, (4, "16:00")),
    SamplePallet("B3", "DEMO-010", "Cable ties", 500, (3, "09:00")),
    SamplePallet("C2", "DEMO-007", "Stretch film", 18, (2, "08:30")),  # C2 reused after DEMO-002 left
    SamplePallet("D5", "DEMO-008", "Fuse boxes", 12, (2, "13:00"), (1, "16:45")),
    SamplePallet("E2", "DEMO-009", "Cardboard boxes", 300, (1, "10:00")),
]
# Occupied at the end of each day, oldest first, today last: 2, 4, 5, 5, 7, 6, 6.
# Six pallets remain in stock; the window has 10 loads and 4 unloads.


def local_time(days_ago: int, hhmm: str, now) -> datetime:
    """A wall-clock time in TIME_ZONE on the day `days_ago` days before today."""
    day = timezone.localdate(now) - timedelta(days=days_ago)
    clock = time.fromisoformat(hhmm)
    return timezone.make_aware(datetime.combine(day, clock), timezone.get_current_timezone())


def read_demo_credentials(environ=None) -> dict:
    """{role: (username, password)} from the six EVAL_* variables; all required."""
    environ = os.environ if environ is None else environ
    names = [f"{prefix}_{part}" for prefix in DEMO_USERS.values() for part in ("USERNAME", "PASSWORD")]
    missing = [name for name in names if not environ.get(name, "").strip()]
    if missing:
        raise CommandError(
            "Missing environment variables: " + ", ".join(missing)
            + ". Set all six EVAL_* values (see .env.example)."
        )
    credentials = {}
    for role, prefix in DEMO_USERS.items():
        username = environ[f"{prefix}_USERNAME"].strip()
        try:
            UnicodeUsernameValidator()(username)
        except ValidationError:
            raise CommandError(f"{prefix}_USERNAME is not a valid username (letters, digits and @.+-_ only).")
        credentials[role] = (username, environ[f"{prefix}_PASSWORD"])  # passwords are never trimmed
    lowered = [username.lower() for username, _ in credentials.values()]
    if len(set(lowered)) != len(lowered):
        raise CommandError("The three EVAL_*_USERNAME values must be different.")
    return credentials


class Command(BaseCommand):
    help = "Create or update the demo warehouse, shuttle, users and sample history (idempotent, non-destructive)."

    def handle(self, *args, **options):
        credentials = read_demo_credentials()  # before any write: fail with nothing half-done
        now = timezone.now()
        with transaction.atomic():
            warehouse = self.seed_warehouse(now)
            self.seed_shuttle(warehouse)
            users = {role: self.seed_user(role, *credentials[role]) for role in DEMO_USERS}
            self.seed_history(warehouse, users, now)
        self.stdout.write(self.style.SUCCESS("Demo data ready."))

    def seed_warehouse(self, now) -> Warehouse:
        warehouse = Warehouse.objects.filter(name=WAREHOUSE_NAME).first()
        if warehouse:
            self.stdout.write(f"Warehouse {WAREHOUSE_NAME}: exists ({warehouse.rows}×{warehouse.columns}), left unchanged.")
            return warehouse
        # Cells must be in use before the first sample load (6 days ago).
        active_from = local_time(7, "00:00", now)
        warehouse = create_warehouse(WAREHOUSE_NAME, rows=ROWS, columns=COLUMNS, now=active_from)
        self.stdout.write(f"Warehouse {WAREHOUSE_NAME}: created ({ROWS}×{COLUMNS}, transfer point A1).")
        return warehouse

    def seed_shuttle(self, warehouse):
        _, created = Shuttle.objects.get_or_create(
            warehouse=warehouse, identifier=SHUTTLE_ID,
            defaults={"status": ShuttleStatus.IDLE, "battery_percent": 87},
        )
        self.stdout.write(f"Shuttle {SHUTTLE_ID}: {'created' if created else 'exists, left unchanged'}.")

    def seed_user(self, role, username, password) -> User:
        user = User.objects.filter(username__iexact=username).first()
        if user is None:
            user = User.objects.create_user(username=username, password=password, role=role)
            self.stdout.write(f"User {username} ({role}): created.")
            return user
        changes = []
        if user.username != username:  # login is case-sensitive: use the exact configured name
            user.username = username
            changes.append("username")
        if user.role != role:
            user.role = role
            changes.append("role")
        if not user.is_active:
            user.is_active = True
            changes.append("reactivated")
        password_changed = not user.check_password(password)
        if password_changed:
            user.set_password(password)
            changes.append("password")
        user.save()
        if password_changed:
            Token.objects.filter(user=user).delete()  # old sessions end, as with a reset
        self.stdout.write(f"User {username} ({role}): {'updated: ' + ', '.join(changes) if changes else 'up to date'}.")
        return user

    def seed_history(self, warehouse, users, now):
        if Pallet.objects.filter(location__warehouse=warehouse).exists():
            self.stdout.write("Sample history: skipped (the warehouse already has pallets).")
            return
        # Every load and unload, in time order, so each step sees the right state.
        events = []
        for sample in SAMPLE_PLAN:
            events.append((local_time(*sample.loaded, now), "load", sample))
            if sample.unloaded:
                events.append((local_time(*sample.unloaded, now), "unload", sample))
        events.sort(key=lambda event: event[0])

        in_stock = {}
        try:
            # A savepoint: if the plan doesn't fit an existing warehouse (e.g. its
            # cells were added recently, or it is smaller), only the history is
            # dropped. The users and the rest still get set up.
            with transaction.atomic():
                self._apply(events, warehouse, users, in_stock)
        except StockError as exc:
            self.stderr.write(self.style.WARNING(f"Sample history: skipped, it doesn't fit this warehouse ({exc.message})"))
            return
        self.stdout.write(
            f"Sample history: {len(SAMPLE_PLAN)} pallets over the past 6 days, {len(in_stock)} still in stock."
        )

    def _apply(self, events, warehouse, users, in_stock):
        for at, action, sample in events:
            if action == "load":
                in_stock[sample.number] = load_pallet(
                    user=users[Role.TECHNICIAN], warehouse=warehouse, location_code=sample.cell,
                    pallet_number=sample.number, barcode=f"{sample.number}-BC", product_name=sample.product,
                    quantity=sample.quantity, now=at,
                )
            else:
                unload_pallet(user=users[Role.ADMIN], pallet_id=in_stock.pop(sample.number).pk, now=at)
