"""
Uji coba: baca status kamera per kanal dari NVR Hikvision (baca-saja).

Dijalankan otomatis tiap 5 menit oleh outlet23-kanal.timer. Akun NVR dibaca dari
/etc/outlet23/nvr-monitor.env (dibuat dengan: sudo outlet23-nvr-monitor).

    python manage.py cek_kanal                   # baca semua site uji coba
    python manage.py cek_kanal --aktifkan 1 2    # jadikan router 1 dan 2 site uji coba
    python manage.py cek_kanal --nonaktifkan 2
    python manage.py cek_kanal --daftar          # lihat site uji coba dan hasil terakhir
"""

from django.core.management.base import BaseCommand, CommandError

from monitoring import channels
from monitoring.models import Site


class Command(BaseCommand):
    help = "Baca status kamera per kanal dari NVR Hikvision untuk site uji coba (baca-saja)."

    def add_arguments(self, parser):
        parser.add_argument("--aktifkan", nargs="+", type=int, metavar="ROUTER")
        parser.add_argument("--nonaktifkan", nargs="+", type=int, metavar="ROUTER")
        parser.add_argument("--daftar", action="store_true")
        parser.add_argument("--quiet", action="store_true")

    def _toggle(self, routers, value):
        sites = list(Site.objects.filter(router_number__in=routers, closed_on__isnull=True))
        missing = set(routers) - {s.router_number for s in sites}
        if missing:
            raise CommandError(f"Router tidak ditemukan: {', '.join(map(str, sorted(missing)))}")
        for s in sites:
            if value and not s.probe_target:
                raise CommandError(f"{s} belum punya alamat probe (IP publik:port).")
            s.channel_check = value
            s.save(update_fields=["channel_check", "updated_at"])
            self.stdout.write(f"{'Aktif' if value else 'Nonaktif'}: {s} ({s.probe_target})")

    def handle(self, *args, **o):
        if o["aktifkan"]:
            self._toggle(o["aktifkan"], True)
        if o["nonaktifkan"]:
            self._toggle(o["nonaktifkan"], False)
        if o["aktifkan"] or o["nonaktifkan"]:
            return
        if o["daftar"]:
            for s in channels.pilot_sites().select_related("channel_poll"):
                info = channels.site_summary(s, s.channel_capacity)
                if info is None:
                    self.stdout.write(f"{s}: belum pernah dibaca")
                elif not info["ok"]:
                    self.stdout.write(f"{s}: GAGAL {info['error']} (dicek {info['checked_label']})")
                else:
                    self.stdout.write(f"{s}: {info['up']}/{info['total']} kamera aktif (dicek {info['checked_label']})")
            return

        creds = channels.credentials()
        if creds is None:
            if not o["quiet"]:
                self.stdout.write("Akun monitor NVR belum diatur. Jalankan: sudo outlet23-nvr-monitor")
            return
        for site, res in channels.check_all(creds):
            if o["quiet"]:
                continue
            if res.ok:
                up = sum(1 for c in res.channels if c.online)
                self.stdout.write(self.style.SUCCESS(f"{site}: {up}/{len(res.channels)} kamera aktif"))
                for c in res.channels:
                    mark = "OK  " if c.online else "MATI"
                    self.stdout.write(f"   CH{c.channel:<2} {mark} {c.name or '-'} · {channels.detail_text(c.detail)} · {c.protocol}"
                                      + (f" · SN {channels.camera_short(c.serial)}" if c.serial else ""))
            else:
                self.stdout.write(self.style.ERROR(f"{site}: {res.error}"))
