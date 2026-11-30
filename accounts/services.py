"""
User administration rules ("services"). Views only translate HTTP to these calls.

The guarantee this module protects: there is always at least one active admin.
An admin may not deactivate themselves or drop their own admin role. Because
the person making a change is always an active admin who keeps that status,
one active admin always remains, even when two admins act at the same moment
(see the row locks in update_user).
"""

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from rest_framework.authtoken.models import Token

from accounts.models import Role, User


class UserAdminError(Exception):
    """
    A refused user-administration request. `status` is the HTTP status the view
    returns; `messages` lists every problem when there are several (passwords).
    """

    def __init__(self, message: str, *, code: str, field: str | None = None, status: int = 400,
                 messages: list[str] | None = None):
        super().__init__(message)
        self.message, self.code, self.field, self.status = message, code, field, status
        self.messages = messages or [message]


NOT_ALLOWED = "Only admins can manage users."


def _lock_actor_and_target(actor: User, user_id: int) -> tuple[User, User]:
    """
    Lock the actor's and the target's rows (call inside transaction.atomic),
    always in id order so two admins changing each other can't deadlock. Then
    re-check the actor: if another admin demoted or deactivated them a moment
    ago, we see it here and refuse. That is what stops "A demotes B while B
    demotes A" from leaving no admin at all.

    Two `pk=` lookups rather than `pk__in`: Django turns an out-of-range `pk=`
    into "no rows", while `pk__in` overflows on SQLite.
    """
    locked = {
        u.pk: u for u in User.objects.select_for_update().filter(Q(pk=actor.pk) | Q(pk=user_id)).order_by("pk")
    }
    me = locked.get(actor.pk)
    if me is None or not me.is_active or not me.can_manage_users:
        raise UserAdminError(NOT_ALLOWED, code="forbidden", status=403)
    target = locked.get(user_id)
    if target is None:
        raise UserAdminError(f"User {user_id} does not exist.", code="not_found", field="user", status=404)
    return me, target


def update_user(*, actor: User, user_id: int, role: str | None = None, is_active: bool | None = None) -> User:
    """
    Change a user's role and/or active flag. None means "leave as is".

    Deactivating deletes the user's tokens, so they are logged out at once.
    A role change needs no token change: permissions are read from the
    database on every request, so the next request already uses the new role.
    """
    with transaction.atomic():
        me, target = _lock_actor_and_target(actor, user_id)

        if target.pk == me.pk:
            if is_active is False:
                raise UserAdminError("You can't deactivate your own account.", code="self_deactivate", field="is_active")
            if role is not None and role != Role.ADMIN:
                raise UserAdminError("You can't remove your own admin role.", code="self_demote", field="role")

        changed = []
        if role is not None and role != target.role:
            target.role = role
            changed.append("role")
            if role != Role.ADMIN and (target.is_staff or target.is_superuser):
                # The role is the single source of truth: a demoted admin must
                # not keep Django admin-site access through these flags.
                target.is_staff = target.is_superuser = False
                changed += ["is_staff", "is_superuser"]
        if is_active is not None and is_active != target.is_active:
            target.is_active = is_active
            changed.append("is_active")
        if changed:
            target.save(update_fields=changed)
        if not target.is_active:
            Token.objects.filter(user=target).delete()
        return target


def set_password(*, actor: User, user_id: int, password: str, current_password: str | None = None) -> User:
    """
    Set a user's password (an admin resetting it, or an admin changing their own).

    - Checked against AUTH_PASSWORD_VALIDATORS, with the target user for the
      "too similar to the username" rule; every failure is reported.
    - Changing your OWN password needs `current_password`, so a stolen token
      alone can't take over the account. A reset of someone else's can't ask
      for theirs: the admin doesn't know it.
    - All the user's tokens are deleted: every device must log in again with
      the new password (including the admin's own, after a self-change).
    - Allowed on inactive users too, e.g. before reactivating them.
    """
    with transaction.atomic():
        me, target = _lock_actor_and_target(actor, user_id)
        if target.pk == me.pk and not (current_password and target.check_password(current_password)):
            raise UserAdminError(
                "Enter your current password to change it.", code="wrong_password", field="current_password",
            )
        try:
            validate_password(password, user=target)
        except ValidationError as exc:
            raise UserAdminError(exc.messages[0], code="invalid", field="password", messages=list(exc.messages))
        target.set_password(password)
        target.save(update_fields=["password"])
        Token.objects.filter(user=target).delete()
        return target
