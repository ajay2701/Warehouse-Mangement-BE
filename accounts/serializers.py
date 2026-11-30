"""Converting users to and from JSON."""

from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from accounts.models import Role, User

USERNAME_MAX_LENGTH = User._meta.get_field("username").max_length  # 150, from the model


def check_password_strength(password: str, user: User) -> None:
    """
    Run AUTH_PASSWORD_VALIDATORS (settings) and report every failure at once.
    `user` lets the similarity check compare against the username.
    """
    try:
        validate_password(password, user=user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({"password": list(exc.messages)})


class UserSerializer(serializers.ModelSerializer):
    """A user as admins see it in user administration. Never includes the password."""

    role_label = serializers.CharField(source="get_role_display", read_only=True)

    class Meta:
        model = User
        fields = ["id", "username", "role", "role_label", "is_active", "last_login", "date_joined"]
        read_only_fields = fields


class UserCreateSerializer(serializers.Serializer):
    """
    Input for creating a user. A plain Serializer with exactly three fields, so
    nothing else (is_superuser, is_staff, ...) can be set through the API.
    """

    # Same rules as Django's own username field: letters, digits and @ . + - _
    username = serializers.CharField(max_length=USERNAME_MAX_LENGTH, validators=[UnicodeUsernameValidator()])
    password = serializers.CharField(max_length=128, trim_whitespace=False, write_only=True)
    role = serializers.ChoiceField(choices=Role.choices)  # required: the admin chooses explicitly

    def validate_username(self, value):
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("A user with that username already exists.")
        return value

    def validate(self, attrs):
        check_password_strength(attrs["password"], User(username=attrs["username"], role=attrs["role"]))
        return attrs


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    # trim_whitespace=False: a password's spaces are part of the password.
    password = serializers.CharField(max_length=128, trim_whitespace=False, write_only=True)


class CurrentUserSerializer(serializers.ModelSerializer):
    """What the UI needs to know about the logged-in user."""

    capabilities = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "username", "role", "capabilities"]
        read_only_fields = fields

    def get_capabilities(self, user: User) -> dict:
        # The UI shows or hides features from these flags. The API enforces
        # the same rules on its own; hiding a button is never the protection.
        return {
            "operate_stock": user.can_operate_stock,
            "view_dashboard": user.can_view_dashboard,
            "manage_users": user.can_manage_users,
        }


class UserUpdateSerializer(serializers.Serializer):
    """
    Input for PATCH /api/users/<id>/. Both fields optional, at least one needed.
    Username and password can't be changed here (the password has its own route).
    """

    role = serializers.ChoiceField(choices=Role.choices, required=False)
    is_active = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if not attrs:
            raise serializers.ValidationError({"non_field_errors": ["Send role and/or is_active."]})
        return attrs


class SetPasswordSerializer(serializers.Serializer):
    """Input for POST /api/users/<id>/password/. Spaces are part of a password, so never trimmed."""

    password = serializers.CharField(max_length=128, trim_whitespace=False, write_only=True)
    # Blank allowed here so missing, blank and wrong all get the service's one
    # clear message ("Enter your current password") instead of three different ones.
    current_password = serializers.CharField(
        max_length=128, trim_whitespace=False, write_only=True, required=False, allow_blank=True,
    )
