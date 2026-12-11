from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand

from monitoring.roles import RANK


class Command(BaseCommand):
    help = "Buat grup Viewer, Operator, dan Admin."

    def handle(self, *args, **opts):
        for name in RANK:
            _, created = Group.objects.get_or_create(name=name)
            self.stdout.write(f"Grup {name}: {'dibuat' if created else 'sudah ada'}")
        self.stdout.write("Kelola akun lewat menu Pengaturan → Pengguna (login sebagai Admin).")
