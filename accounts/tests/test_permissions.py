"""
Tests for accounts/permissions.py.

There are no warehouse endpoints yet, so this module defines tiny test-only
views (one per permission class) and routes them with ROOT_URLCONF.
"""

from django.contrib.auth.models import AnonymousUser
from django.test import override_settings
from django.urls import path
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, APITestCase
from rest_framework.views import APIView

from accounts.models import Role, User
from accounts.permissions import (
    CanManageUsers,
    CanOperateStock,
    CanViewDashboard,
    _CapabilityPermission,
)


def make_view(permission):
    class ProbeView(APIView):
        permission_classes = [permission]

        def get(self, request):
            return Response({"ok": True})

    return ProbeView.as_view()


urlpatterns = [
    path("probe/stock/", make_view(CanOperateStock)),
    path("probe/dashboard/", make_view(CanViewDashboard)),
    path("probe/users/", make_view(CanManageUsers)),
]

STOCK, DASHBOARD, USERS = "/probe/stock/", "/probe/dashboard/", "/probe/users/"

# The brief's role rules, written out as data. Each row: role → status per endpoint.
MATRIX = {
    Role.ADMIN: {STOCK: 200, DASHBOARD: 200, USERS: 200},
    Role.TECHNICIAN: {STOCK: 200, DASHBOARD: 403, USERS: 403},
    Role.AUDITOR: {STOCK: 403, DASHBOARD: 200, USERS: 403},
}

MESSAGES = {
    STOCK: CanOperateStock.message,
    DASHBOARD: CanViewDashboard.message,
    USERS: CanManageUsers.message,
}


@override_settings(ROOT_URLCONF=__name__)
class RoleMatrixTests(APITestCase):
    """Real requests through token authentication, for every role × endpoint."""

    def client_for(self, role):
        from rest_framework.authtoken.models import Token

        user = User.objects.create_user(username=f"u_{role}", password="x", role=role)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}")

    def test_matrix_covers_every_role(self):
        self.assertEqual(set(MATRIX), set(Role.values))

    def test_role_endpoint_matrix(self):
        for role, expected in MATRIX.items():
            self.client_for(role)
            for url, status in expected.items():
                with self.subTest(role=role, url=url):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, status)
                    if status == 403:
                        self.assertEqual(response.json(), {"detail": MESSAGES[url]})
                    else:
                        self.assertEqual(response.json(), {"ok": True})

    def test_no_token_is_401_not_403(self):
        for url in MESSAGES:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response["WWW-Authenticate"], "Token")

    def test_invalid_token_is_401(self):
        self.client.credentials(HTTP_AUTHORIZATION="Token not-a-real-token")
        for url in MESSAGES:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 401)

    def test_deactivated_admin_with_token_is_401(self):
        # Token auth rejects inactive users before permissions run.
        self.client_for(Role.ADMIN)
        User.objects.filter(role=Role.ADMIN).update(is_active=False)
        for url in MESSAGES:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 401)

    def test_role_change_takes_effect_on_next_request(self):
        # The role is read from the DB on each request, not stored in the token.
        self.client_for(Role.TECHNICIAN)
        self.assertEqual(self.client.get(USERS).status_code, 403)
        User.objects.filter(username=f"u_{Role.TECHNICIAN}").update(role=Role.ADMIN)
        self.assertEqual(self.client.get(USERS).status_code, 200)


class PermissionUnitTests(APITestCase):
    """Call has_permission directly, for cases real requests can't produce."""

    ALL = (CanOperateStock, CanViewDashboard, CanManageUsers)

    def check(self, permission_class, user):
        request = APIRequestFactory().get("/")
        request.user = user
        return permission_class().has_permission(request, view=None)

    def test_anonymous_user_denied(self):
        for cls in self.ALL:
            with self.subTest(cls=cls.__name__):
                self.assertFalse(self.check(cls, AnonymousUser()))

    def test_missing_user_denied(self):
        for cls in self.ALL:
            with self.subTest(cls=cls.__name__):
                self.assertFalse(self.check(cls, None))

    def test_inactive_admin_denied_even_if_authenticated(self):
        # Defence in depth: if some other auth path ever let an inactive user through.
        admin = User(username="a", role=Role.ADMIN, is_active=False)
        for cls in self.ALL:
            with self.subTest(cls=cls.__name__):
                self.assertFalse(self.check(cls, admin))

    def test_unknown_role_denied(self):
        # The DB constraint forbids saving this; an unsaved object can still hold it.
        user = User(username="x", role="superhero")
        for cls in self.ALL:
            with self.subTest(cls=cls.__name__):
                self.assertFalse(self.check(cls, user))

    def test_base_class_without_capability_denies(self):
        admin = User(username="a", role=Role.ADMIN)
        self.assertFalse(self.check(_CapabilityPermission, admin))

    def test_misspelled_capability_denies(self):
        class Typo(_CapabilityPermission):
            capability = "can_operate_stok"

        self.assertFalse(self.check(Typo, User(username="a", role=Role.ADMIN)))

    def test_truthy_non_bool_capability_denies(self):
        # `is True` means only a real boolean grants access, not e.g. a method object.
        class PointsAtMethod(_CapabilityPermission):
            capability = "get_username"

        self.assertFalse(self.check(PointsAtMethod, User(username="a", role=Role.ADMIN)))

    def test_each_class_matches_its_user_capability(self):
        pairs = {
            CanOperateStock: "can_operate_stock",
            CanViewDashboard: "can_view_dashboard",
            CanManageUsers: "can_manage_users",
        }
        for cls, prop in pairs.items():
            for role in Role.values:
                user = User(username="u", role=role)
                with self.subTest(cls=cls.__name__, role=role):
                    self.assertEqual(self.check(cls, user), getattr(user, prop))
