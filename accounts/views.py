"""Authentication endpoints (login, logout, current user) and user administration."""

from django.contrib.auth import authenticate
from django.contrib.auth.models import update_last_login
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from accounts.authentication import is_token_expired, token_expires_at
from accounts.models import User
from accounts.permissions import CanManageUsers
from accounts.serializers import (
    CurrentUserSerializer,
    LoginSerializer,
    SetPasswordSerializer,
    UserCreateSerializer,
    UserSerializer,
    UserUpdateSerializer,
)
from accounts.services import UserAdminError, set_password, update_user
from config.api_errors import error_response, validation_error_response

# Same message for unknown user, wrong password and deactivated account, so the
# response never reveals which usernames exist.
INVALID_CREDENTIALS = "Invalid username or password."


class LoginView(APIView):
    """POST {username, password} -> {token, expires_at, user}."""

    permission_classes = [AllowAny]
    # No authentication here: a stale or garbage token in the header must not
    # stop someone from logging in again.
    authentication_classes = []
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "login"

    def get_authenticate_header(self, request):
        # A 401 must carry a WWW-Authenticate header. DRF takes it from the view's
        # authentication classes; with none, it silently turns 401 into 403.
        # Name the scheme explicitly so bad credentials stay a 401.
        return "Token"

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)  # 400 if fields are missing

        # authenticate() checks the password hash and returns None for
        # inactive users (Django's ModelBackend).
        user = authenticate(
            request,
            username=serializer.validated_data["username"],
            password=serializer.validated_data["password"],
        )
        if user is None:
            raise AuthenticationFailed(INVALID_CREDENTIALS)  # 401

        token = self.token_for_login(user)
        update_last_login(None, user)

        return Response(
            {
                "token": token.key,
                "expires_at": token_expires_at(token),
                "user": CurrentUserSerializer(user).data,
            }
        )

    @staticmethod
    def token_for_login(user) -> Token:
        """
        The user's one token (shared by their devices), good for a full
        TOKEN_TTL_HOURS from this login.

        - None yet: create it.
        - Still valid: renew it in place (same key), so the user's other devices
          keep working. Only a correct password gets here; using the token
          never extends it.
        - Expired: delete it and make a new key, so a leaked old one stays dead.

        Races: a logout on another device can delete the token between our read
        and our renewal. Updating with a query (not save()) tells us so (0 rows)
        instead of raising, and we fall back to a fresh token. get_or_create
        itself copes with two logins creating at once (the second one finds the
        first one's row), so the user never ends up with two tokens or a 500.
        """
        token, created = Token.objects.get_or_create(user=user)
        if created:
            return token
        if is_token_expired(token):
            Token.objects.filter(pk=token.pk).delete()
        else:
            now = timezone.now()
            if Token.objects.filter(pk=token.pk).update(created=now):
                token.created = now
                return token
        # Expired, or deleted by a logout meanwhile: start a new one.
        token, _ = Token.objects.get_or_create(user=user)
        return token


class LogoutView(APIView):
    """POST -> deletes the caller's token. 204 No Content."""

    def post(self, request):
        # request.auth is the Token object found by our authentication class.
        request.auth.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(APIView):
    """GET -> the logged-in user."""

    def get(self, request):
        return Response(CurrentUserSerializer(request.user).data)


# --- User administration (admins only) ---------------------------------------

class UserListView(APIView):
    """
    GET  /api/users/ -> {"users": [...]}, every user (inactive ones too), by username.
    POST /api/users/ {username, password, role} -> 201 with the new user.
    """

    permission_classes = [CanManageUsers]

    def get(self, request):
        return Response({"users": UserSerializer(User.objects.order_by("username"), many=True).data})

    def post(self, request):
        serializer = UserCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return validation_error_response(serializer.errors)
        data = serializer.validated_data
        try:
            # Savepoint: if another request created the same name between our
            # check and this INSERT, the unique constraint fails here. Report it
            # like the normal duplicate instead of a 500.
            with transaction.atomic():
                user = User.objects.create_user(username=data["username"], password=data["password"], role=data["role"])
        except IntegrityError:
            if not User.objects.filter(username__iexact=data["username"]).exists():
                raise
            return error_response(
                status.HTTP_400_BAD_REQUEST, "username: A user with that username already exists.",
                code="invalid", field="username",
                errors={"username": ["A user with that username already exists."]},
            )
        return Response(UserSerializer(user).data, status=status.HTTP_201_CREATED)


def user_admin_error_response(exc: UserAdminError):
    errors = {exc.field: exc.messages} if exc.field else {}
    return error_response(exc.status, exc.message, code=exc.code, field=exc.field, errors=errors)


class UserDetailView(APIView):
    """
    GET   /api/users/<id>/ -> the user.
    PATCH /api/users/<id>/ {role?, is_active?} -> the updated user.
    There is no DELETE: users are deactivated, never deleted, so the audit log
    keeps pointing at real people (StockMovement.performed_by is PROTECT).
    """

    permission_classes = [CanManageUsers]

    def get(self, request, user_id: int):
        user = User.objects.filter(pk=user_id).first()
        if user is None:
            return error_response(status.HTTP_404_NOT_FOUND, f"User {user_id} does not exist.", code="not_found", field="user")
        return Response(UserSerializer(user).data)

    def patch(self, request, user_id: int):
        serializer = UserUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return validation_error_response(serializer.errors)
        try:
            user = update_user(actor=request.user, user_id=user_id, **serializer.validated_data)
        except UserAdminError as exc:
            return user_admin_error_response(exc)
        return Response(UserSerializer(user).data)


class UserPasswordView(APIView):
    """
    POST /api/users/<id>/password/ {password, current_password?} -> 204.
    `current_password` is required only when changing your own password.
    The user's tokens are revoked, so they log in again with the new one.
    """

    permission_classes = [CanManageUsers]

    def post(self, request, user_id: int):
        serializer = SetPasswordSerializer(data=request.data)
        if not serializer.is_valid():
            return validation_error_response(serializer.errors)
        try:
            set_password(actor=request.user, user_id=user_id, **serializer.validated_data)
        except UserAdminError as exc:
            return user_admin_error_response(exc)
        return Response(status=status.HTTP_204_NO_CONTENT)
