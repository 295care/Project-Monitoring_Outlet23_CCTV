"""
Buat akun lihat-saja "monitor" di banyak NVR sekaligus, lalu aktifkan cek kamera per kanal.

Jalankan di VPS lewat:  sudo outlet23-akun-monitor [pilihan]

    --coba              hanya cek login admin dan apakah akun monitor sudah ada (tidak mengubah apa pun)
    --router 1 2 3      hanya router tertentu (default: semua site aktif yang punya alamat probe)
    --beda 19           router yang password admin-nya berbeda; ditanya terpisah
    --tanpa-aktifkan    jangan aktifkan cek kamera per kanal walau berhasil

Password admin diketik saat perintah berjalan (tidak tampil), hanya dipakai di memori.
Nama dan password akun monitor diambil dari /etc/outlet23/nvr-monitor.env.
"""

import getpass
import os

from django.core.management.base import BaseCommand, CommandError

from monitoring import channels, nvr_admin, nvr_login
from monitoring.models import Site
from monitoring.services import record_audit

MONITOR_ENV = "/etc/outlet23/nvr-monitor.env"
STOP_AFTER_REJECTS = 3


def _read_env_file(path):
    vals = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" not in line or line.startswith("#"):
                    continue
                k, v = line.split("=", 1)
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                    v = v[1:-1]
                vals[k.strip()] = v
    except OSError:
        pass
    return vals


def monitor_credentials():
    creds = channels.credentials()
    if creds:
        return creds
    vals = _read_env_file(MONITOR_ENV)
    user, pw = vals.get("NVR_MONITOR_USER", "").strip(), vals.get("NVR_MONITOR_PASSWORD", "")
    return (user, pw) if user and pw else None


class Command(BaseCommand):
    help = "Buat akun lihat-saja 'monitor' di banyak NVR Hikvision sekaligus (password admin diketik saat dijalankan)."

    def add_arguments(self, parser):
        parser.add_argument("--coba", action="store_true", help="Hanya cek login admin, tidak mengubah NVR.")
        parser.add_argument("--router", nargs="+", type=int, metavar="N")
        parser.add_argument("--beda", nargs="+", type=int, default=[], metavar="N",
                            help="Router dengan password admin berbeda (ditanya terpisah).")
        parser.add_argument("--tanpa-aktifkan", action="store_true")
        parser.add_argument("--admin", default="admin", help="Nama akun admin NVR (default: admin).")

    def ask(self, prompt):
        return getpass.getpass(prompt)

    def handle(self, *args, **o):
        mon = monitor_credentials()
        if mon is None:
            raise CommandError("Akun monitor belum diatur di server. Jalankan dulu: sudo outlet23-nvr-monitor")

        sites = Site.objects.filter(is_active=True, closed_on__isnull=True).exclude(probe_target="").order_by("router_number")
        if o["router"]:
            sites = sites.filter(router_number__in=o["router"])
            missing = set(o["router"]) - set(sites.values_list("router_number", flat=True))
            if missing:
                raise CommandError(f"Router tidak ditemukan atau belum punya alamat probe: {', '.join(map(str, sorted(missing)))}")
        sites = list(sites)
        if not sites:
            raise CommandError("Tidak ada site yang cocok.")

        mode = "COBA (tidak mengubah NVR)" if o["coba"] else "BUAT/RAPIKAN akun"
        self.stdout.write(f"{mode} · akun '{mon[0]}' · {len(sites)} NVR · admin '{o['admin']}'")
        default_pw = self.ask(f"Password admin NVR (umum): ")
        if not default_pw:
            raise CommandError("Password kosong, dibatalkan.")
        special = {}
        for r in sorted(set(o["beda"])):
            pw = self.ask(f"Password admin khusus router {r}: ")
            if pw:
                special[r] = pw

        ok, failed, rejects_in_a_row, created = [], [], 0, 0
        for i, site in enumerate(sites, 1):
            pw = special.get(site.router_number, default_pw)
            res = nvr_admin.setup_monitor(site.probe_target, (o["admin"], pw), mon, dry_run=o["coba"])
            msg = res.message
            if res.ok and not o["coba"]:
                # Sekalian siapkan live video: sub-stream ke H.264 (NVR baru biasanya masih H.265/H.264+).
                msg += " · " + nvr_login.fix_codec(site, None, o["admin"], pw)
            tag = "OK   " if res.ok else "GAGAL"
            self.stdout.write(f"[{i}/{len(sites)}] {tag} R{site.router_number} {site.name}: {msg}")
            if res.ok:
                ok.append(site)
                created += int(res.created)
                rejects_in_a_row = 0
                if not o["coba"] and not o["tanpa_aktifkan"] and res.poll is not None:
                    if not site.channel_check:
                        site.channel_check = True
                        site.save(update_fields=["channel_check", "updated_at"])
                    channels.save_result(site, res.poll)
            else:
                failed.append((site, res.message))
                rejects_in_a_row = rejects_in_a_row + 1 if res.admin_rejected and site.router_number not in special else 0
                if rejects_in_a_row >= STOP_AFTER_REJECTS:
                    self.stdout.write(self.style.ERROR(
                        f"Password admin ditolak {STOP_AFTER_REJECTS} NVR berturut-turut. Dihentikan supaya NVR tidak "
                        "mengunci IP server. Periksa password lalu jalankan lagi."))
                    break

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"Berhasil: {len(ok)} NVR" + ("" if o["coba"] else f" ({created} akun baru)")))
        if failed:
            self.stdout.write(self.style.WARNING(f"Gagal: {len(failed)} NVR"))
            for site, msg in failed:
                self.stdout.write(f"  - R{site.router_number} {site.name} ({site.probe_target}): {msg}")
        if not o["coba"] and ok:
            record_audit(None, "monitor", None,
                         f"Akun monitor disiapkan lewat konsol: {len(ok)} NVR berhasil, {len(failed)} gagal",
                         {"ok": [s.router_number for s in ok], "failed": [s.router_number for s, _ in failed]})
        del default_pw, special
