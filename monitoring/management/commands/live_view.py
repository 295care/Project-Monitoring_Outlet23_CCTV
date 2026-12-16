"""
Uji coba live view (dijalankan lewat: sudo outlet23-live ...).

    python manage.py live_view --aktifkan 61 102 149          # lewat port web NVR (foto ~1 detik)
    python manage.py live_view --aktifkan 61:5601 102:5642   # video asli: router:port RTSP publik
    python manage.py live_view --aktifkan 61:sdk 102:sdk     # video asli lewat port iVMS (8000 + router)
    python manage.py live_view --aktifkan-semua              # semua site aktif: RTSP port 5540 + router
    python manage.py live_view --uji 61 102 149              # cek dukungan video lewat port web (baca-saja)
    python manage.py live_view --nonaktifkan 61
    python manage.py live_view --daftar
    python manage.py live_view --config    # cetak go2rtc.yaml (butuh akun monitor di env)
"""

from django.core.management.base import BaseCommand, CommandError

from monitoring import channels, live
from monitoring.models import Site


def _pair(text):
    """(router, port, sdk) dari '61', '61:5601', '61:sdk' atau '61:sdk:8061'."""
    try:
        if ":" not in text:
            return int(text), live.WEB, False
        parts = text.split(":")
        router = int(parts[0])
        if parts[1].lower() == "sdk":
            port = int(parts[2]) if len(parts) > 2 else live.SDK_BASE_PORT + router
            if not 1 <= port <= 65535:
                raise CommandError(f"Port tidak valid: {port}")
            return router, port, True
        router, port = text.split(":")
        router, port = int(router), int(port)
    except ValueError:
        raise CommandError(f"Format salah: {text}. Contoh: 61 (lewat port web) atau 61:5601 (router:port video)")
    if not 1 <= port <= 65535:
        raise CommandError(f"Port tidak valid: {port}")
    return router, port, False


class Command(BaseCommand):
    help = "Atur outlet uji coba live view dan buat konfigurasi relay video."

    def add_arguments(self, parser):
        parser.add_argument("--aktifkan", nargs="+", metavar="ROUTER:PORT")
        parser.add_argument("--nonaktifkan", nargs="+", type=int, metavar="ROUTER")
        parser.add_argument("--aktifkan-semua", action="store_true",
                            help="Semua site aktif yang punya alamat: video RTSP di port 5540 + nomor router.")
        parser.add_argument("--daftar", action="store_true")
        parser.add_argument("--config", action="store_true")
        parser.add_argument("--uji", nargs="+", type=int, metavar="ROUTER")
        parser.add_argument("--alamat", type=int, metavar="ROUTER", help="cetak alamat publik (ip:port web)")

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
        if o["alamat"]:
            site = self._site(o["alamat"])
            if not site.probe_target:
                raise CommandError(f"{site} belum punya alamat publik.")
            self.stdout.write(site.probe_target)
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
        if o["aktifkan_semua"]:
            sites = (Site.objects.filter(is_active=True, closed_on__isnull=True)
                     .exclude(probe_target="").order_by("router_number"))
            n = 0
            for site in sites:
                port = live.RTSP_BASE_PORT + site.router_number
                if not 1 <= port <= 65535:
                    continue
                if site.live_port != port or site.live_sdk:
                    site.live_port, site.live_sdk = port, False
                    site.save(update_fields=["live_port", "live_sdk", "updated_at"])
                n += 1
            self.stdout.write(f"Live video RTSP aktif untuk {n} site (port 5540 + nomor router).")
        for item in o["aktifkan"] or []:
            router, port, sdk = _pair(item)
            site = self._site(router)
            if not site.probe_target:
                raise CommandError(f"{site} belum punya alamat publik.")
            site.live_port, site.live_sdk = port, sdk
            site.save(update_fields=["live_port", "live_sdk", "updated_at"])
            self.stdout.write(f"Live aktif: {site} · {live.mode_label(site)}")
        for router in o["nonaktifkan"] or []:
            site = self._site(router)
            site.live_port, site.live_sdk = None, False
            site.save(update_fields=["live_port", "live_sdk", "updated_at"])
            self.stdout.write(f"Live nonaktif: {site}")
        if o["daftar"] or not (o["aktifkan"] or o["nonaktifkan"] or o["aktifkan_semua"]):
            sites = list(live.live_sites())
            if not sites:
                self.stdout.write("Belum ada outlet uji coba live view.")
            for s in sites:
                self.stdout.write(f"R{s.router_number} {s.name}: {live.mode_label(s)}"
                                  + (f" · {live.public_host(s)}:{s.live_port}" if s.live_port else ""))
