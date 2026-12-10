"""Peran akun: Operator (lihat dashboard) dan Admin (kelola site)."""

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied

OPERATOR = "Operator"
ADMIN = "Admin"


def is_admin(user):
    return user.is_authenticated and (
        user.is_superuser or user.groups.filter(name=ADMIN).exists()
    )


def is_viewer(user):
    return user.is_authenticated and (
        is_admin(user) or user.groups.filter(name=OPERATOR).exists()
    )


def _require(check):
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if not check(request.user):
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return wrapped
    return decorator


viewer_required = _require(is_viewer)
admin_required = _require(is_admin)
