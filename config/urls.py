from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from monitoring.accounts import CmsLoginView, CmsPasswordChangeView, LockingAdminForm

admin.site.site_header = "CMS Outlet 23 · Administrasi akun"
admin.site.site_title = "CMS Outlet 23"
admin.site.login_form = LockingAdminForm

urlpatterns = [
    path("masuk/", CmsLoginView.as_view(), name="login"),
    path("ganti-password/", CmsPasswordChangeView.as_view(), name="password_change"),
    path("keluar/", auth_views.LogoutView.as_view(), name="logout"),
    path("kelola-akun/", admin.site.urls),
    path("", include("monitoring.urls")),
]
