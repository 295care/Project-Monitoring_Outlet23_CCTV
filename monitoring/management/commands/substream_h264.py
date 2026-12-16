"""
Ubah sub-stream kamera ke H.264 di banyak NVR sekaligus (untuk live video di browser).

Jalankan di VPS lewat:  sudo outlet23-h264 [--ubah] ROUTER...

    sudo outlet23-h264 102 149          # hanya lihat codec sub-stream tiap kamera (tidak mengubah NVR)
    sudo outlet23-h264 --ubah 102 149   # ubah yang masih H.265 / Smart Codec ke H.264
    sudo outlet23-h264 --ubah --beda 149 102 149   # router 149 password admin berbeda
    sudo outlet23-h264 --ubah --semua              # semua site aktif; NVR yang menolak password umum
                                                   # ditanya password khususnya di akhir (Enter = lewati)

Password admin diketik saat perintah berjalan (tidak tampil), hanya dipakai di memori.
"""

import getpass

from django.core.management.base import BaseCommand, CommandError

from monitoring import nvr_codec
from monitoring.models import Site
from monitoring.services import record_audit

STOP_AFTER_REJECTS = 3


class Command(BaseCommand):
    help = "Ubah sub-stream kamera NVR Hikvision ke H.264 lewat ISAPI (password admin diketik saat dijalankan)."

    def add_arguments(self, parser):
        parser.add_argument("router", nargs="*", type=int)
        parser.add_argument("--semua", action="store_true", help="Semua site aktif yang punya alamat.")
        parser.add_argument("--ubah", action="store_true", help="Benar-benar ubah (tanpa ini hanya cek).")
        parser.add_argument("--beda", nargs="+", type=int, default=[], metavar="N",
                            help="Router dengan password admin berbeda (ditanya terpisah).")
        parser.add_argument("--admin", default="admin", help="Nama akun admin NVR (default: admin).")

    def ask(self, prompt):
        return getpass.getpass(prompt)

    def handle(self, *args, **o):
        if not o["router"] and not o["semua"]:
            raise CommandError("Tulis nomor router (mis. 102 149) atau --semua.")
        qs = Site.objects.filter(is_active=True, closed_on__isnull=True).exclude(probe_target="")
        if not o["semua"]:
            qs = qs.filter(router_number__in=o["router"])
        sites = list(qs.order_by("router_number"))
        missing = set() if o["semua"] else set(o["router"]) - {s.router_number for s in sites}
        if missing:
            raise CommandError(f"Router tidak ditemukan atau belum punya alamat: {', '.join(map(str, sorted(missing)))}")
        mode = "UBAH ke H.264" if o["ubah"] else "CEK saja (tidak mengubah NVR)"
        self.stdout.write(f"{mode} · {len(sites)} NVR · admin '{o['admin']}'")
        default_pw = self.ask("Password admin NVR: ")
        if not default_pw:
            raise CommandError("Password kosong, dibatalkan.")
        special = {}
        for r in sorted(set(o["beda"])):
            pw = self.ask(f"Password admin khusus router {r}: ")
            if pw:
                special[r] = pw

        self.changed, self.todo, rejected, failed, rejects = [], 0, [], [], 0
        for i, site in enumerate(sites, 1):
            pw = special.get(site.router_number, default_pw)
            res = self.run_site(site, (o["admin"], pw), o["ubah"], f"[{i}/{len(sites)}] ")
            if res.admin_rejected and site.router_number not in special:
                rejected.append(site)
            elif not res.ok:
                failed.append((site, res.message))
            rejects = rejects + 1 if res.admin_rejected and site.router_number not in special else 0
            if rejects >= STOP_AFTER_REJECTS:
                self.stdout.write(self.style.ERROR(
                    f"Password admin ditolak {STOP_AFTER_REJECTS} NVR berturut-turut. Dihentikan supaya NVR "
                    "tidak mengunci IP server. Periksa password lalu jalankan lagi."))
                rejected = []
                break

        # NVR dengan password admin berbeda: tanya sekali per NVR (Enter = lewati).
        if rejected:
            self.stdout.write(f"\nPassword umum ditolak di {len(rejected)} NVR. Ketik password khususnya, "
                              "atau tekan Enter untuk melewati.")
        skipped = []
        for site in rejected:
            pw = self.ask(f"Password admin R{site.router_number} {site.name}: ")
            if not pw:
                skipped.append(site)
                continue
            res = self.run_site(site, (o["admin"], pw), o["ubah"], "")
            if not res.ok:
                failed.append((site, res.message))

        if not o["ubah"] and self.todo:
            self.stdout.write(f"\n{self.todo} sub-stream perlu diubah. Jalankan dengan --ubah untuk mengubahnya.")
        if self.changed:
            self.stdout.write(self.style.SUCCESS(f"\nDiubah ke H.264: {len(self.changed)} sub-stream"))
            record_audit(None, "stream_codec", None,
                         f"Sub-stream diubah ke H.264 lewat konsol: {len(self.changed)} kamera",
                         {"streams": self.changed})
        if failed:
            self.stdout.write(self.style.WARNING(f"\nGagal: {len(failed)} NVR"))
            for site, msg in failed:
                self.stdout.write(f"  - R{site.router_number} {site.name}: {msg}")
        if skipped:
            nums = " ".join(str(s.router_number) for s in skipped)
            self.stdout.write(self.style.WARNING(f"\nDilewati: R{', R'.join(nums.split())}. Ulangi nanti dengan: "
                                                 f"sudo outlet23-h264{' --ubah' if o['ubah'] else ''} {nums}"))
        del default_pw, special

    def run_site(self, site, creds, apply, prefix):
        res = nvr_codec.fix_substreams(site.probe_target, creds, apply=apply)
        head = f"{prefix}R{site.router_number} {site.name}"
        if not res.ok:
            self.stdout.write(self.style.ERROR(f"{head}: GAGAL, {res.message}"))
        else:
            self.stdout.write(f"{head}:")
        for row in res.rows:
            ch = f"D{row.stream // 100} (sub-stream {row.stream})"
            if row.error:
                line = f"   {ch}: {row.before} · GAGAL diubah: {row.error}"
            elif row.changed:
                line = f"   {ch}: {row.before} -> {row.after}  DIUBAH"
                self.changed.append(f"R{site.router_number}/{row.stream}")
            elif row.before.upper() == "H.264":
                line = f"   {ch}: H.264 (sudah benar)"
            else:
                line = f"   {ch}: {row.before}" + ("  belum diubah" if apply else "  perlu diubah")
                self.todo += 1
            self.stdout.write(line)
        return res
