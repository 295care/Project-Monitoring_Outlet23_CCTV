from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from monitoring.models import UserSecurity
from monitoring.services import record_audit


class Command(BaseCommand):
    help = "Buka kunci akun yang terkunci karena salah password. Password tidak berubah."

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, *args, username, **opts):
        user = get_user_model().objects.filter(username__iexact=username.strip()).order_by("pk").first()
        if user is None:
            raise CommandError(f"Akun {username} tidak ditemukan.")
        sec = UserSecurity.for_user(user)
        was_locked = sec.is_locked()
        sec.locked_until, sec.failed_logins = None, 0
        sec.save(update_fields=["locked_until", "failed_logins"])
        if was_locked:
            record_audit(None, "user", None, f"Buka kunci {user.get_username()} lewat VPS")
            self.stdout.write(f"Kunci {user.get_username()} dibuka. Silakan login lagi.")
        else:
            self.stdout.write(f"{user.get_username()} tidak sedang terkunci.")
