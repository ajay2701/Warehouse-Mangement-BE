"""User administration routes, mounted at /api/users/."""

from django.urls import path

from accounts import views

urlpatterns = [
    path("", views.UserListView.as_view(), name="user-list"),
    path("<int:user_id>/", views.UserDetailView.as_view(), name="user-detail"),
    path("<int:user_id>/password/", views.UserPasswordView.as_view(), name="user-password"),
]
