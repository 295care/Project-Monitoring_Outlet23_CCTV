from django.urls import path

from . import views

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("tv/", views.wall, name="wall"),
    path("api/status/", views.status_api, name="status_api"),
    path("api/tema/", views.theme_api, name="theme_api"),
    path("api/sites/<int:pk>/catatan/", views.offline_note_api, name="offline_note_api"),
    path("api/sites/<int:pk>/catatan/hapus/", views.offline_note_remove, name="offline_note_remove"),
    path("sites/", views.site_list, name="site_list"),
    path("sites/tambah/", views.site_create, name="site_create"),
    path("sites/<int:pk>/", views.site_detail, name="site_detail"),
    path("sites/<int:pk>/edit/", views.site_edit, name="site_edit"),
    path("sites/<int:pk>/ganti-nvr/", views.site_swap_nvr, name="site_swap_nvr"),
    path("sites/<int:pk>/maintenance/", views.site_maintenance, name="site_maintenance"),
    path("sites/<int:pk>/ambil-data-kamera/", views.site_camera_fill, name="site_camera_fill"),
    path("sites/<int:pk>/login-nvr/", views.site_nvr_login, name="site_nvr_login"),
    path("sites/<int:pk>/codec-nvr/", views.site_nvr_codec, name="site_nvr_codec"),
    path("sites/<int:pk>/nama-kanal/", views.site_channel_names, name="site_channel_names"),
    path("sites/<int:pk>/kanal/<int:ch>/foto.jpg", views.site_channel_snapshot, name="site_channel_snapshot"),
    path("kamera/<int:pk>/", views.site_cameras, name="site_cameras"),
    path("live/auth/", views.live_auth, name="live_auth"),
    path("history/", views.history, name="history"),
    path("history/kamera/", views.history_cameras, name="history_cameras"),
    path("history/<int:pk>/", views.history_site, name="history_site"),
    path("sites/<int:pk>/tutup/", views.site_close, name="site_close"),
    path("sites/<int:pk>/pulihkan/", views.site_restore, name="site_restore"),
    path("sites/<int:pk>/hapus/", views.site_delete, name="site_delete"),
    path("laporan/", views.reports_page, name="reports"),
    path("pengaturan/", views.settings_reasons, name="settings_reasons"),
    path("pengaturan/pengguna/", views.settings_users, name="settings_users"),
]
