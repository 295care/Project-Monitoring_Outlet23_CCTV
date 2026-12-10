from .roles import is_admin


def roles(request):
    user = getattr(request, "user", None)
    admin = bool(user and is_admin(user))
    return {
        "user_is_admin": admin,
        "user_role_label": "Admin" if admin else "Operator",
    }
