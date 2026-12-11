"""
Peran akun.

* Viewer    lihat dashboard, mode TV, Live View.
* Operator  + catat alasan offline, ubah data site (kamera, kapasitas, ganti NVR).
* Admin     + tambah, tutup, pulihkan site, atur alasan offline, kelola pengguna.

Superuser Django dianggap Admin.
"""

from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied

VIEWER = "Viewer"
OPERATOR = "Operator"
ADMIN = "Admin"
ROLES = [(VIEWER, "Viewer"), (OPERATOR, "Operator"), (ADMIN, "Admin")]
RANK = {VIEWER: 1, OPERATOR: 2, ADMIN: 3}


def role_of(user):
    """Peran tertinggi akun, atau None."""
    if not user.is_authenticated:
        return None
    if user.is_superuser:
        return ADMIN
    cached = getattr(user, "_cms_role", "unset")
    if cached != "unset":
        return cached
    names = set(user.groups.values_list("name", flat=True))
    role = max((r for r in RANK if r in names), key=RANK.get, default=None)
    user._cms_role = role
    return role


def has_role(user, minimum):
    role = role_of(user)
    return role is not None and RANK[role] >= RANK[minimum]


def is_viewer(user):
    return has_role(user, VIEWER)


def is_operator(user):
    return has_role(user, OPERATOR)


def is_admin(user):
    return has_role(user, ADMIN)


def set_role(user, role):
    from django.contrib.auth.models import Group

    user.groups.remove(*Group.objects.filter(name__in=RANK))
    user.groups.add(Group.objects.get_or_create(name=role)[0])
    user._cms_role = "unset"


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
operator_required = _require(is_operator)
admin_required = _require(is_admin)
