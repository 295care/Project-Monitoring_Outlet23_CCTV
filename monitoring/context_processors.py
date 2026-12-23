from . import backup
from .roles import is_admin, is_operator, role_of


def roles(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {"user_is_admin": False, "user_is_operator": False, "user_role_label": "", "user_theme": ""}
    sec = getattr(user, "security", None)  # belum ada baris = ikut perangkat
    admin = is_admin(user)
    return {
        # Peringatan di semua halaman Admin jika backup gagal atau terlambat.
        "backup_alert": backup.state()["alert"] if admin else "",
        "user_theme": getattr(sec, "theme", "") if sec else "",
        "user_is_admin": admin,
        "user_is_operator": is_operator(user),
        "user_role_label": role_of(user) or "Tanpa peran",
    }
