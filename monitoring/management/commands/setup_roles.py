from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand

from monitoring.roles import ADMIN, OPERATOR


class Command(BaseCommand):
    help = "Buat grup Operator (lihat dashboard) dan Admin (kelola site)."

    def handle(self, *args, **opts):
        for name in (OPERATOR, ADMIN):
            _, created = Group.objects.get_or_create(name=name)
            self.stdout.write(f"Grup {name}: {'dibuat' if created else 'sudah ada'}")
        self.stdout.write("Tambahkan akun ke grup lewat /kelola-akun/ (Django admin).")
