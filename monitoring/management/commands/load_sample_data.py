"""
Data contoh FIKTIF untuk pengembangan lokal. Nama outlet, SN, dan alamat di
sini bukan data asli Outlet 23.
"""

from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from monitoring.models import AuditLog, Maintenance, NvrRecord, OfflineNote, OfflineReason, Site
from monitoring.roles import ADMIN, OPERATOR, VIEWER

NAMES = [
    "Mawar", "Melati", "Kenanga", "Anggrek", "Cempaka", "Dahlia", "Flamboyan", "Kamboja",
    "Teratai", "Tulip", "Seroja", "Bougenville", "Asoka", "Lavender", "Sakura", "Matahari",
    "Gardenia", "Kenanga", "Alamanda", "Edelweis", "Kemuning", "Soka", "Lili", "Aster",
    "Krisan", "Peony", "Azalea", "Begonia", "Camelia", "Iris", "Magnolia", "Nusa Indah",
    "Palem", "Cendana", "Jati", "Mahoni", "Beringin", "Cemara", "Akasia", "Trembesi",
]


def fake_sn(i):
    return f"DEMO{100000 + i * 7919 % 900000:06d}"


class Command(BaseCommand):
    help = "Isi database dengan site contoh fiktif (dan akun demo jika DEBUG)."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Hapus semua site dulu.")
        parser.add_argument("--demo-users", action="store_true",
                            help="Buat akun demo viewer/operator/admin (hanya saat DJANGO_DEBUG=1).")

    @transaction.atomic
    def handle(self, *args, **opts):
        if opts["reset"]:
            AuditLog.objects.all().delete()
            Site.objects.all().delete()
        if Site.objects.exists():
            raise CommandError("Database sudah berisi site. Pakai --reset untuk mengganti dengan data contoh.")

        for i, name in enumerate(NAMES, start=1):
            router = i if i < 38 else 155 + (i - 37)  # tiga site terakhir: router 156+ (jaringan kelas B)
            host = f"192.168.{30 + router}.100" if router < 156 else f"172.16.{router - 155}.100"
            cap = 16 if i % 13 == 0 else 8 if i % 6 == 0 else 4
            cams = cap if i % 7 == 0 else max(1, cap - 1 - i % 2)
            sn = "" if i % 11 == 0 else fake_sn(i)
            if router >= 157:  # site baru: data kamera/SN belum lengkap
                cams, sn = None, ""
            active = i != 17
            site = Site.objects.create(
                site_id=f"S23-{router:03d}", name=name, router_number=router,
                nvr_host=host, nvr_port=80 if i % 10 else 8080, nvr_sn=sn,
                probe_target="" if router >= 157 else f"203.0.113.10:{3880 + router}",
                channel_capacity=cap, camera_count=cams, is_active=active,
                inactive_reason="" if active else "Unit hilang (contoh)",
            )
            NvrRecord.objects.create(site=site, sn=sn, channel_capacity=cap, camera_count=cams, reason="awal")
        # Contoh masalah data untuk demo "Perlu dicek": SN kembar (merah) dan kamera melebihi kanal (kuning).
        twin = Site.objects.get(router_number=8)
        Site.objects.filter(router_number=12).update(nvr_sn=twin.nvr_sn)
        Site.objects.filter(router_number=25).update(camera_count=6, channel_capacity=4)
        # Contoh catatan offline pada beberapa site yang offline di data contoh (router % 9 == 4).
        today = timezone.localdate()
        samples = [("internet", "Menunggu pemasangan internet dari ISP", 5), ("teknisi", "", 2),
                   ("segel", "Toko disegel sementara", -1)]
        offline_sites = [s for s in Site.objects.order_by("router_number") if s.router_number % 9 == 4 and s.is_active]
        for site, (code, text, days) in zip(offline_sites[1:], samples):
            reason = OfflineReason.objects.filter(code=code).first()
            if reason:
                OfflineNote.objects.create(site=site, reason=reason, note=text, review_on=today + timedelta(days=days),
                                           created_at=timezone.now() - timedelta(hours=3))
        # Contoh catatan maintenance (menu History).
        jobs = [("perbaikan", "Ganti adaptor NVR, kabel LAN dirapikan", "Rudi"),
                ("cek_rutin", "Cek HDD, rekaman 14 hari OK", "Agus"),
                ("kamera", "Tambah 1 kamera area kasir", "Rudi"),
                ("jaringan", "Ganti konektor RJ45 di router", "Dedi"),
                ("ganti_hdd", "HDD 1 TB diganti 2 TB", "Agus")]
        now = timezone.now()
        for n, site in enumerate(Site.objects.filter(is_active=True).order_by("router_number")[::4]):
            kind, note, tech = jobs[n % len(jobs)]
            Maintenance.objects.create(site=site, kind=kind, note=note, technician=tech,
                                       done_at=now - timedelta(days=(n * 3) % 20, hours=n % 7 + 1))
        # Anggap site contoh sudah lama terdaftar supaya tidak tampil sebagai site baru.
        Site.objects.update(created_at=timezone.now() - timedelta(days=30))
        # Site contoh sudah pernah online, kecuali site baru (router 157+) yang tampil Belum terpasang.
        Site.objects.filter(router_number__lt=157).update(first_online_at=timezone.now() - timedelta(days=30))
        self.stdout.write(self.style.SUCCESS(f"{len(NAMES)} site contoh dibuat."))

        if opts["demo_users"]:
            if not settings.DEBUG:
                raise CommandError("Akun demo hanya boleh dibuat saat DJANGO_DEBUG=1.")
            groups = {n: Group.objects.get_or_create(name=n)[0] for n in (VIEWER, OPERATOR, ADMIN)}
            for username, group in (("viewer", VIEWER), ("operator", OPERATOR), ("admin", ADMIN)):
                user, _ = User.objects.get_or_create(username=username)
                user.set_password("demo-" + username + "-23")
                user.save()
                user.groups.set([groups[group]])
                self.stdout.write(f"Akun demo {username} / demo-{username}-23 ({group})")
