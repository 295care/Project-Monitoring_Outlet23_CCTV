from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("tv/", views.wall, name="wall"),
    path("api/status/", views.status_api, name="status_api"),
    path("sites/", views.site_list, name="site_list"),
    path("sites/tambah/", views.site_create, name="site_create"),
    path("sites/<int:pk>/", views.site_detail, name="site_detail"),
    path("sites/<int:pk>/edit/", views.site_edit, name="site_edit"),
    path("sites/<int:pk>/ganti-nvr/", views.site_swap_nvr, name="site_swap_nvr"),
]
