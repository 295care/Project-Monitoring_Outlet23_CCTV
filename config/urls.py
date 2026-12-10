from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

admin.site.site_header = "CMS Outlet 23 · Administrasi akun"
admin.site.site_title = "CMS Outlet 23"

urlpatterns = [
    path("masuk/", auth_views.LoginView.as_view(template_name="monitoring/login.html",
                                                redirect_authenticated_user=True), name="login"),
    path("keluar/", auth_views.LogoutView.as_view(), name="logout"),
    path("kelola-akun/", admin.site.urls),
    path("", include("monitoring.urls")),
]
