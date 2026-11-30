"""
Token authentication with expiry.

DRF's built-in TokenAuthentication never expires tokens. This subclass rejects
(and deletes) tokens older than settings.TOKEN_TTL_HOURS.
"""

from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import AuthenticationFailed


def token_expires_at(token):
    return token.created + timedelta(hours=settings.TOKEN_TTL_HOURS)


def is_token_expired(token) -> bool:
    return timezone.now() >= token_expires_at(token)


class ExpiringTokenAuthentication(TokenAuthentication):
    # Header format: "Authorization: Token <key>" (DRF default keyword).

    def authenticate_credentials(self, key):
        # The parent class finds the token and rejects inactive users.
        user, token = super().authenticate_credentials(key)
        if is_token_expired(token):
            token.delete()
            raise AuthenticationFailed("Token has expired. Please log in again.")
        return user, token
