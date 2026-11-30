from django.urls import path

from warehouse import views

urlpatterns = [
    path("locations/", views.LocationMapView.as_view(), name="location-map"),
    path("locations/<str:code>/", views.LocationDetailView.as_view(), name="location-detail"),
    path("dashboard/", views.DashboardView.as_view(), name="dashboard"),
    path("movements/", views.MovementListView.as_view(), name="movement-list"),
    path("shuttles/", views.ShuttleListView.as_view(), name="shuttle-list"),
    path("pallets/", views.LoadPalletView.as_view(), name="pallet-load"),
    path("pallets/<int:pallet_id>/unload/", views.UnloadPalletView.as_view(), name="pallet-unload"),
]
