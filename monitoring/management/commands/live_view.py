"""
Uji coba live view (dijalankan lewat: sudo outlet23-live ...).

    python manage.py live_view --aktifkan 61 102 149          # lewat port web NVR (foto ~1 detik)
    python manage.py live_view --aktifkan 61:5601 102:5642   # video asli: router:port RTSP publik
    python manage.py live_view --uji 61 102 149              # cek dukungan video lewat port web (baca-saja)
    python manage.py live_view --nonaktifkan 61
    python manage.py live_view --daftar
    python manage.py live_view --config    # cetak go2rtc.yaml (butuh akun monitor di env)
"""

from django.core.management.base import BaseCommand, CommandError

from monitoring import channels, live
from monitoring.models import Site


def _pair(text):
    try:
        if ":" not in text:
            return int(text), live.WEB
        router, port = text.split(":")
        router, port = int(router), int(port)
    except ValueError:
        raise CommandError(f"Format salah: {text}. Contoh: 61 (lewat port web) atau 61:5601 (router:port video)")
    if not 1 <= port <= 65535:
        raise CommandError(f"Port tidak valid: {port}")
    return router, port


class Command(BaseCommand):
    help = "Atur outlet uji coba live view dan buat konfigurasi relay video."

    def add_arguments(self, parser):
        parser.add_argument("--aktifkan", nargs="+", metavar="ROUTER:PORT")
        parser.add_argument("--nonaktifkan", nargs="+", type=int, metavar="ROUTER")
        parser.add_argument("--daftar", action="store_true")
        parser.add_argument("--config", action="store_true")
        parser.add_argument("--uji", nargs="+", type=int, metavar="ROUTER")

    def _site(self, router):
        site = Site.objects.filter(router_number=router, closed_on__isnull=True).first()
        if site is None:
            raise CommandError(f"Router {router} tidak ditemukan.")
        return site

    def handle(self, *args, **o):
        if o["config"]:
            creds = channels.credentials()
            if creds is None:
                raise CommandError("Akun monitor NVR belum diatur. Jalankan: sudo outlet23-nvr-monitor")
            text, _ = live.build_config(creds)
            self.stdout.write(text, ending="")
            return
        if o["uji"]:
            creds = channels.credentials()
            if creds is None:
                raise CommandError("Akun monitor NVR belum diatur. Jalankan: sudo outlet23-nvr-monitor")
            for router in o["uji"]:
                site = self._site(router)
                self.stdout.write(f"{site} ({site.probe_target}):")
                for line in live.probe_web(site, creds):
                    self.stdout.write(f"   {line}")
            return
        for item in o["aktifkan"] or []:
            router, port = _pair(item)
            site = self._site(router)
            if not site.probe_target:
                raise CommandError(f"{site} belum punya alamat publik.")
            site.live_port = port
            site.save(update_fields=["live_port", "updated_at"])
            self.stdout.write(f"Live aktif: {site} · {live.mode_label(site)}")
        for router in o["nonaktifkan"] or []:
            site = self._site(router)
            site.live_port = None
            site.save(update_fields=["live_port", "updated_at"])
            self.stdout.write(f"Live nonaktif: {site}")
        if o["daftar"] or not (o["aktifkan"] or o["nonaktifkan"]):
            sites = list(live.live_sites())
            if not sites:
                self.stdout.write("Belum ada outlet uji coba live view.")
            for s in sites:
                self.stdout.write(f"R{s.router_number} {s.name}: {live.mode_label(s)}"
                                  + (f" · {live.public_host(s)}:{s.live_port}" if s.live_port else ""))
