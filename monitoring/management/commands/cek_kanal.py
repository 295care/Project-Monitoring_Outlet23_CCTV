"""
Uji coba: baca status kamera per kanal dari NVR Hikvision (baca-saja).

Dijalankan otomatis tiap 5 menit oleh outlet23-kanal.timer. Akun NVR dibaca dari
/etc/outlet23/nvr-monitor.env (dibuat dengan: sudo outlet23-nvr-monitor).

    python manage.py cek_kanal                   # baca semua site uji coba
    python manage.py cek_kanal --aktifkan 1 2    # jadikan router 1 dan 2 site uji coba
    python manage.py cek_kanal --nonaktifkan 2
    python manage.py cek_kanal --daftar          # lihat site uji coba dan hasil terakhir
    python manage.py cek_kanal --isi-sekarang    # ambil data kamera semua site yang belum lengkap sekarang juga

Setiap jalan juga menyimpan gambar terakhir tiap kamera yang hidup (paling sering tiap 10 menit),
yang ditampilkan di kartu kanal saat kamera mati. Lihat monitoring/kamera_terakhir.py.

Setiap jalan juga membaca kondisi hardisk NVR dan status rekam tiap kamera untuk site yang diaktifkan
(perintah cek_rekaman). Lihat monitoring/rekaman.py.

Setiap jalan juga mengisi otomatis data kamera site yang belum lengkap (NVR baru atau NVR yang
offline sejak website dibuat) begitu NVR-nya online. Lihat monitoring/autofill.py.

Setelah itu notifikasi Telegram kamera mati/pulih dikirim ke grup tim CMS23 jika bot sudah diatur
(sudo outlet23-telegram). Lihat monitoring/notify.py.
"""

from django.core.management.base import BaseCommand, CommandError

from monitoring import autofill, channels, kamera_terakhir, notify, rekaman, smart
from monitoring.models import Site


class Command(BaseCommand):
    help = "Baca status kamera per kanal dari NVR Hikvision untuk site uji coba (baca-saja)."

    def add_arguments(self, parser):
        parser.add_argument("--aktifkan", nargs="+", type=int, metavar="ROUTER")
        parser.add_argument("--nonaktifkan", nargs="+", type=int, metavar="ROUTER")
        parser.add_argument("--daftar", action="store_true")
        parser.add_argument("--quiet", action="store_true")
        parser.add_argument("--isi-sekarang", action="store_true",
                            help="Coba ambil data kamera semua site belum lengkap yang online sekarang juga.")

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
            autofill.set_opt_out(s, not value)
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
        if not o["isi_sekarang"]:
            self._check(creds, o["quiet"])
            self._recording(creds, o["quiet"])
            self._smart(creds, o["quiet"])
            self._snapshots(creds, o["quiet"])
        for site, fill in autofill.run(creds, force=o["isi_sekarang"]):
            if not o["quiet"] or fill.state == fill.DONE:
                self.stdout.write(f"Isi otomatis {site}: {fill.get_state_display()}"
                                  + (f" ({fill.last_error})" if fill.last_error else ""))
        self._notify(o["quiet"])

    def _recording(self, creds, quiet):
        """Kondisi hardisk dan status rekam tiap kamera (hanya site yang diaktifkan dengan cek_rekaman)."""
        try:
            n = rekaman.check_all(creds)
        except Exception as e:  # pelengkap, tidak boleh menggagalkan cek kanal
            self.stderr.write(f"Status hardisk dan rekaman error: {e}")
            return
        if n and not quiet:
            self.stdout.write(f"Status hardisk dan rekaman dibaca: {n} site")

    def _smart(self, creds, quiet):
        """Detail hardisk S.M.A.R.T. (tiap 6 jam, hanya site yang diaktifkan dengan cek_rekaman --smart)."""
        try:
            n = smart.check_all(creds)
        except Exception as e:  # pelengkap, tidak boleh menggagalkan cek kanal
            self.stderr.write(f"Detail hardisk error: {e}")
            return
        if n and not quiet:
            self.stdout.write(f"Detail hardisk dibaca: {n} site")

    def _snapshots(self, creds, quiet):
        """Gambar terakhir tiap kamera hidup (tiap ~10 menit), untuk ditampilkan saat kamera mati."""
        try:
            saved = kamera_terakhir.capture_all(creds)
            kamera_terakhir.prune()
        except Exception as e:  # foto hanya pelengkap, tidak boleh menggagalkan cek kanal
            self.stderr.write(f"Gambar terakhir kamera error: {e}")
            return
        if saved and not quiet:
            self.stdout.write(f"Gambar terakhir kamera diperbarui: {saved} kanal")

    def _notify(self, quiet):
        try:
            res = notify.run()
        except Exception as e:  # notifikasi tidak boleh menggagalkan cek kanal
            self.stderr.write(f"Notifikasi Telegram error: {e}")
            return
        for err in res.errors:
            self.stderr.write(f"Notifikasi Telegram gagal: {err}")
        if res.sent and not quiet:
            self.stdout.write(f"Notifikasi Telegram terkirim: {res.sent} pesan")

    def _check(self, creds, quiet):
        for site, res in channels.check_all(creds):
            if quiet:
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
