"""
Cek kondisi hardisk NVR dan status rekam tiap kamera (baca-saja, tidak mengubah NVR).

Di VPS dijalankan lewat: sudo bash /srv/outlet23/deploy/outlet23-rekaman ...

    cek_rekaman 12                  # uji baca router 12 sekarang; hasilnya hanya ditampilkan, tidak disimpan
    cek_rekaman 12 --mentah         # sekalian tampilkan jawaban asli NVR (untuk memeriksa firmware yang berbeda)
    cek_rekaman --aktifkan 12       # tampilkan router 12 di website (ikut dicek tiap 5 menit)
    cek_rekaman --aktifkan semua    # semua site, termasuk site baru nanti
    cek_rekaman --matikan           # berhenti mengecek

Detail hardisk (S.M.A.R.T., persentase kesehatan) hanya diberikan NVR ke akun admin, jadi tidak dibaca otomatis.
Perintah ini membacanya untuk semua site sekaligus lalu menyimpannya di website. Password admin NVR diketik saat
perintah berjalan, tidak disimpan. Baca-saja:

    cek_rekaman --smart                 # semua site
    cek_rekaman 12 13 --smart           # site tertentu
    cek_rekaman --smart --beda 19       # router 19 password admin-nya berbeda, ditanya terpisah
    cek_rekaman 12 --smart --mentah     # sekalian jawaban asli NVR

cek_rekaman --smart --harian dijalankan tiap jam oleh outlet23-hardisk.timer (lihat deploy/outlet23-hardisk): membaca
site online yang hari ini belum terbaca, dengan password admin yang disimpan di VPS.
"""

import getpass
import json
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand, CommandError

from monitoring import channels, nvr_admin, nvr_login, rekaman, smart
from monitoring.models import HddSmart, RecordingStatus, Site

STOP_AFTER_REJECTS = 3
WORKERS = 8


class Command(BaseCommand):
    help = "Cek kondisi hardisk NVR dan status rekam tiap kamera (baca-saja)."

    def add_arguments(self, parser):
        parser.add_argument("router", nargs="*", type=int)
        parser.add_argument("--mentah", action="store_true", help="Tampilkan jawaban asli NVR.")
        parser.add_argument("--aktifkan", nargs="+", metavar="ROUTER", help="Nomor router, atau: semua")
        parser.add_argument("--matikan", action="store_true")
        parser.add_argument("--smart", action="store_true", help="Baca detail hardisk (butuh password admin NVR).")
        parser.add_argument("--beda", nargs="+", type=int, default=[], metavar="ROUTER",
                            help="Dengan --smart: router dengan password admin berbeda (ditanya terpisah).")
        parser.add_argument("--harian", action="store_true", help="Dipakai outlet23-hardisk.timer.")
        parser.add_argument("--admin", default="admin", help="Dengan --smart: nama akun admin NVR (default: admin).")

    def ask(self, prompt):
        return getpass.getpass(prompt)

    def handle(self, *args, **o):
        if o["smart"]:
            if o["aktifkan"] or o["matikan"]:
                raise CommandError("Detail hardisk tidak dibaca otomatis. Jalankan --smart saja untuk membacanya sekarang.")
            return self._daily() if o["harian"] else self._smart(o)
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

    def _smart(self, o):
        sites = self._sites(o["router"]) if o["router"] else list(channels.pilot_sites())
        jobs = []
        for site in sorted(sites, key=lambda s: s.router_number):
            disk = smart.hdd_id(site)
            if site.probe_target and disk:
                jobs.append((site, disk))
            else:
                self.stdout.write(f"DILEWATI {site}: hardisk belum pernah terbaca di NVR")
        if not jobs:
            raise CommandError("Tidak ada site yang bisa dibaca.")
        password = self.ask(f"Password {o['admin']} NVR ({len(jobs)} NVR): ")
        if not password:
            raise CommandError("Password kosong, dibatalkan.")
        special = {r: self.ask(f"Password {o['admin']} khusus router {r}: ") for r in sorted(set(o["beda"]))}
        self._read_all(jobs, o["admin"], password, special, raw=o["mentah"])

    def _daily(self):
        folder = os.environ.get("CREDENTIALS_DIRECTORY")
        try:
            saved = json.loads((Path(folder or "/") / "nvr-admin").read_text(encoding="utf-8"))
            user, password = saved["user"], saved["password"]
            special = {int(r): p for r, p in saved.get("routers", {}).items()}
        except (OSError, ValueError, KeyError) as e:
            raise CommandError(f"Password admin NVR belum disimpan ({type(e).__name__}). "
                               "Jalankan: sudo bash /srv/outlet23/deploy/outlet23-hardisk") from None
        sites = channels.pilot_sites().select_related("channel_poll", "smart").order_by("router_number")
        jobs = [(s, disk) for s in sites if s.probe_target and (disk := smart.due_today(s, password_at=saved.get("saved_at", 0)))]
        if not jobs:
            self.stdout.write("Semua NVR yang online sudah terbaca hari ini.")
            return
        self._read_all(jobs, user, password, special, daily=True)

    def _read_all(self, jobs, user, password, special, raw=False, daily=False):
        def read(job):
            site, disk = job
            try:
                return smart.read_site(site.probe_target, (user, special.get(site.router_number) or password), disk)
            except nvr_admin.AdminRejected:
                return None

        ok, failed, rejects, done = 0, [], 0, 0
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            while done < len(jobs):
                # Kelompok pertama kecil: password yang salah ketik ketahuan sebelum semua NVR dicoba.
                batch = jobs[done:done + (WORKERS if done else STOP_AFTER_REJECTS)]
                for (site, _), res in zip(batch, list(ex.map(read, batch))):
                    done += 1
                    if res is None:
                        text, good = "password admin ditolak NVR", False
                        rejects += site.router_number not in special
                        if daily:   # dicatat supaya hari ini tidak dicoba lagi
                            smart.save(site, smart.SmartResult(HddSmart.REJECTED))
                    else:
                        rejects = 0
                        text, good = self._store(site, res)
                    ok += good
                    if not good:
                        failed.append(site.router_number)
                    if good and daily:
                        continue
                    self.stdout.write(f"[{done}/{len(jobs)}] {'OK   ' if good else 'GAGAL'} {site}: {text}")
                    if raw and res is not None:
                        self.stdout.write(f"--- jawaban NVR ---\n{res.raw or '(kosong)'}")
                if rejects >= STOP_AFTER_REJECTS:
                    self.stdout.write(self.style.ERROR(
                        f"Password admin ditolak {rejects} NVR berturut-turut. Dihentikan supaya NVR tidak mengunci "
                        "IP server. Periksa password lalu jalankan lagi."))
                    break
        self.stdout.write(f"Terbaca: {ok} NVR, gagal: {len(failed)} NVR"
                          + (f" (router {', '.join(map(str, failed))})" if failed else ""))

    def _store(self, site, res):
        """Simpan hasil satu site. Mengembalikan (keterangan, berhasil)."""
        row = smart.save(site, res)
        if row.state != HddSmart.OK:
            return row.get_state_display(), False
        rec = RecordingStatus.objects.filter(site=site).first()
        score = smart.health(row, rec.hdd_state if rec else "")
        parts = [f"kesehatan {score.percent}% ({score.title})" if score else "kesehatan belum bisa dihitung"]
        parts += [f"-{points}% {why}" for points, why in score.cuts] if score else []
        if score and score.cap:
            parts.append(score.cap)
        return ", ".join(parts), True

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
