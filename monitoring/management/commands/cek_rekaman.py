"""
Cek kondisi hardisk NVR dan status rekam tiap kamera (baca-saja, tidak mengubah NVR).

Di VPS dijalankan lewat: sudo bash /srv/outlet23/deploy/outlet23-rekaman ...

    cek_rekaman 12                  # uji baca router 12 sekarang; hasilnya hanya ditampilkan, tidak disimpan
    cek_rekaman 12 --mentah         # sekalian tampilkan jawaban asli NVR (untuk memeriksa firmware yang berbeda)
    cek_rekaman --aktifkan 12       # tampilkan router 12 di website (ikut dicek tiap 5 menit)
    cek_rekaman --aktifkan semua    # semua site, termasuk site baru nanti
    cek_rekaman --matikan           # berhenti mengecek
"""

from django.core.management.base import BaseCommand, CommandError

from monitoring import channels, nvr_login, rekaman
from monitoring.models import RecordingStatus, Site


class Command(BaseCommand):
    help = "Cek kondisi hardisk NVR dan status rekam tiap kamera (baca-saja)."

    def add_arguments(self, parser):
        parser.add_argument("router", nargs="*", type=int)
        parser.add_argument("--mentah", action="store_true", help="Tampilkan jawaban asli NVR.")
        parser.add_argument("--aktifkan", nargs="+", metavar="ROUTER", help="Nomor router, atau: semua")
        parser.add_argument("--matikan", action="store_true")

    def handle(self, *args, **o):
        if o["matikan"]:
            rekaman.set_scope(set())
            self.stdout.write("Pengecekan hardisk dan rekaman dimatikan.")
            return
        if o["aktifkan"]:
            return self._enable(o["aktifkan"])
        if not o["router"]:
            now = rekaman.scope()
            text = "semua site" if now == rekaman.ALL else ", ".join(map(str, sorted(now))) or "belum ada"
            self.stdout.write(f"Aktif untuk router: {text}")
            return
        creds = channels.credentials()
        if creds is None:
            raise CommandError("Akun monitor NVR belum diatur. Jalankan: sudo outlet23-nvr-monitor")
        for site in self._sites(o["router"]):
            self._show(site, nvr_login.creds_for(site, creds), o["mentah"])

    def _sites(self, routers):
        sites = list(Site.objects.filter(router_number__in=routers, closed_on__isnull=True))
        missing = set(routers) - {s.router_number for s in sites}
        if missing:
            raise CommandError(f"Router tidak ditemukan: {', '.join(map(str, sorted(missing)))}")
        return sites

    def _enable(self, values):
        if values == [rekaman.ALL]:
            rekaman.set_scope(rekaman.ALL)
            self.stdout.write("Aktif untuk semua site. Hasil pertama tampil di website sekitar 5 menit lagi.")
            return
        try:
            routers = {int(v) for v in values}
        except ValueError:
            raise CommandError("Isi nomor router, atau: semua") from None
        self._sites(routers)
        now = rekaman.scope()
        rekaman.set_scope(routers | (set() if now == rekaman.ALL else now))
        self.stdout.write(f"Aktif untuk router: {', '.join(map(str, sorted(rekaman.scope())))}. "
                          "Hasil pertama tampil di website sekitar 5 menit lagi.")

    def _show(self, site, creds, raw):
        self.stdout.write(f"== {site} ==")
        if not site.probe_target:
            self.stdout.write("  alamat publik belum diisi")
            return
        poll = channels.poll_nvr(site.probe_target, creds)
        if not poll.ok:
            self.stdout.write(self.style.ERROR(f"  {poll.error}"))
            return
        online = {c.channel: c.online for c in poll.channels}
        names = {c.channel: c.name for c in poll.channels}
        res = rekaman.read(site.probe_target, creds, online)
        self.stdout.write(f"  Hardisk: {dict(RecordingStatus.STATES).get(res.state, 'NVR putus di tengah pengecekan')}")
        for h in res.hdds:
            self.stdout.write(f"    HDD {h['id']}: status NVR \"{h['status']}\", {rekaman.size_text(h['capacity_mb']) or '?'}")
        for ch, (state, mode) in (res.channels or {}).items():
            title, note, _ = rekaman.REC_TEXT[state]
            self.stdout.write(f"  CH{ch:<2} {names.get(ch) or '-'}: {title}"
                              + (f" ({mode if state in rekaman.REC_OK and mode else note})" if mode or note else ""))
        if res.channels is None:
            self.stdout.write("  Status rekam tidak terbaca.")
        for n in res.notes:
            self.stdout.write(f"  catatan: {n}")
        if raw:
            for key, text in res.raw.items():
                self.stdout.write(f"--- jawaban NVR: {key} ---\n{text}")
