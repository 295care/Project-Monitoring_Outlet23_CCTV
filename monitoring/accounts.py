"""Login dengan kunci akun, wajib ganti password, dan password sementara."""

import secrets
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView, PasswordChangeView
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone

from . import activity
from .models import AuditLog, UserSecurity

MAX_FAILED = 5
LOCK_MINUTES = 30
PW_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"


def temp_password(length=12):
    return "".join(secrets.choice(PW_CHARS) for _ in range(length))


class LockingAuthenticationForm(AuthenticationForm):
    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": "Username atau password salah.",
        "inactive": "Akun ini nonaktif.",
    }

    def clean(self):
        username = (self.cleaned_data.get("username") or "").strip()
        # Login tidak membedakan huruf besar/kecil: "fathiakmal" = "Fathiakmal".
        user = (get_user_model().objects.filter(username__iexact=username).order_by("pk").first()
                if username else None)
        if user:
            self.cleaned_data["username"] = user.get_username()
        sec = UserSecurity.for_user(user) if user else None
        if sec and sec.is_locked():
            activity.record_failed(self.request, user.get_username(), kind="locked")
            until = timezone.localtime(sec.locked_until)
            raise forms.ValidationError(
                f"Akun terkunci sampai {until:%H.%M} WIB karena {MAX_FAILED} kali salah password. "
                "Hubungi Admin untuk membuka kunci.", code="locked")
        try:
            data = super().clean()
        except forms.ValidationError:
            if sec and user.is_active:
                sec.failed_logins += 1
                if sec.failed_logins >= MAX_FAILED:
                    sec.locked_until = timezone.now() + timedelta(minutes=LOCK_MINUTES)
                    sec.failed_logins = 0
                    AuditLog.objects.create(action="user", summary=(
                        f"{user.get_username()} terkunci {LOCK_MINUTES} menit setelah {MAX_FAILED} kali salah password"))
                sec.save()
            raise
        if sec and (sec.failed_logins or sec.locked_until):
            sec.failed_logins, sec.locked_until = 0, None
            sec.save()
        return data


class LockingAdminForm(LockingAuthenticationForm, AdminAuthenticationForm):
    """Login /kelola-akun/ dengan kunci akun yang sama seperti halaman Masuk."""


class CmsLoginView(LoginView):
    template_name = "monitoring/login.html"
    redirect_authenticated_user = True
    authentication_form = LockingAuthenticationForm


class CmsPasswordChangeView(PasswordChangeView):
    template_name = "monitoring/password_change.html"
    success_url = reverse_lazy("dashboard")

    def form_valid(self, form):
        response = super().form_valid(form)
        sec = UserSecurity.for_user(self.request.user)
        if sec.must_change_password:
            sec.must_change_password = False
            sec.save(update_fields=["must_change_password"])
        activity.record("password", self.request, self.request.user)
        messages.success(self.request, "Password berhasil diganti.")
        return response

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["forced"] = UserSecurity.for_user(self.request.user).must_change_password
        return ctx


class ForcePasswordChangeMiddleware:
    """Akun dengan password sementara hanya bisa membuka halaman ganti password."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            allowed = (reverse("password_change"), reverse("logout"))
            if not request.path.startswith(allowed) and not request.path.startswith("/static/"):
                sec = UserSecurity.objects.filter(user=user).only("must_change_password").first()
                if sec and sec.must_change_password:
                    return redirect("password_change")
        return self.get_response(request)
