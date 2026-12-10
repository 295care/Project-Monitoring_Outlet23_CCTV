"""
Impor inventaris dari CSV (hasil ekspor sheet Data CCTV Outlet 23).

Data asli tidak disimpan di repository. Simpan CSV di komputer/VPS lalu
jalankan perintah ini. Default-nya hanya simulasi (dry run); tambahkan
--commit untuk benar-benar menyimpan.

Kolom yang dikenali (huruf besar/kecil bebas):
  router, nama | outlet, ip, port, kamera, kanal, sn, site_id, aktif, keterangan
Kolom lain (termasuk password/username) diabaikan dan tidak pernah dibaca.

Pencocokan baris dengan data yang sudah ada memakai ID site, lalu alamat
NVR (ip:port). Nama outlet tidak dipakai untuk mencocokkan karena ada nama
yang sama di beberapa router.
"""

import csv

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from monitoring.models import NvrRecord, Site, normalize_sn
from monitoring.services import record_audit

ALIASES = {
    "router": ["router", "no router", "nomor router", "no"],
    "name": ["nama", "outlet", "nama outlet", "name"],
    "ip": ["ip", "ip nvr", "ip address", "alamat nvr"],
    "port": ["port", "port nvr"],
    "cams": ["kamera", "jumlah kamera", "cam", "cams"],
    "cap": ["kanal", "kapasitas", "kapasitas kanal", "channel"],
    "sn": ["sn", "sn nvr", "serial", "serial number"],
    "site_id": ["site_id", "id site", "site id"],
    "active": ["aktif", "active", "status"],
    "notes": ["keterangan", "ket", "catatan", "notes"],
}
INACTIVE_WORDS = ("0", "tidak", "no", "false", "nonaktif", "hilang")


def to_int(value):
    value = (value or "").strip()
    return int(value) if value.isdigit() else None


class Command(BaseCommand):
    help = "Impor inventaris site dari CSV. Tanpa --commit hanya simulasi."

    def add_arguments(self, parser):
        parser.add_argument("csv_path")
        parser.add_argument("--commit", action="store_true", help="Simpan ke database.")
        parser.add_argument("--delimiter", default=",")

    def handle(self, csv_path, commit=False, delimiter=",", **opts):
        try:
            fh = open(csv_path, newline="", encoding="utf-8-sig")
        except OSError as exc:
            raise CommandError(str(exc))
        with fh:
            reader = csv.DictReader(fh, delimiter=delimiter)
            headers = {h.strip().lower(): h for h in (reader.fieldnames or [])}
            cols = {}
            for key, names in ALIASES.items():
                for n in names:
                    if n in headers:
                        cols[key] = headers[n]
                        break
            missing = [k for k in ("router", "ip") if k not in cols]
            if missing:
                raise CommandError(f"Kolom wajib tidak ditemukan: {', '.join(missing)}")
            rows = list(reader)

        stats = {"baru": 0, "diperbarui": 0, "dilewati": 0}
        with transaction.atomic():
            for lineno, raw in enumerate(rows, start=2):
                get = lambda k: (raw.get(cols[k]) or "").strip() if k in cols else ""
                router = to_int(get("router"))
                if router is None:
                    self.stdout.write(f"baris {lineno}: dilewati, nomor router kosong")
                    stats["dilewati"] += 1
                    continue
                site_id = (get("site_id") or f"S23-{router:03d}").upper()
                host, port = get("ip"), to_int(get("port")) or 80
                site = Site.objects.filter(site_id=site_id).first() or \
                    Site.objects.filter(nvr_host=host, nvr_port=port).first()
                is_new = site is None
                site = site or Site(site_id=site_id)
                active_raw = get("active").lower()
                site.name = get("name") or site.name
                site.router_number = router
                site.nvr_host, site.nvr_port = host, port
                site.camera_count = to_int(get("cams")) if "cams" in cols else site.camera_count
                site.channel_capacity = to_int(get("cap")) if "cap" in cols else site.channel_capacity
                if is_new:
                    site.nvr_sn = normalize_sn(get("sn"))
                site.notes = get("notes")[:200] or site.notes
                if "active" in cols and active_raw:
                    site.is_active = not any(w in active_raw for w in INACTIVE_WORDS)
                    if not site.is_active and not site.inactive_reason:
                        site.inactive_reason = (get("notes") or get("active"))[:120]
                try:
                    site.full_clean()
                except ValidationError as exc:
                    if "nvr_sn" in exc.message_dict and len(exc.message_dict) == 1:
                        self.stdout.write(f"baris {lineno} R{router}: SN dikosongkan, {exc.message_dict['nvr_sn'][0]}")
                        site.nvr_sn = ""
                    else:
                        msgs = "; ".join(f"{k}: {' '.join(v)}" for k, v in exc.message_dict.items())
                        self.stdout.write(f"baris {lineno} R{router}: dilewati, {msgs}")
                        stats["dilewati"] += 1
                        continue
                site.save()
                if is_new:
                    NvrRecord.objects.create(site=site, sn=site.nvr_sn, channel_capacity=site.channel_capacity,
                                             camera_count=site.camera_count, reason="awal")
                stats["baru" if is_new else "diperbarui"] += 1

            summary = f"Impor CSV: {stats['baru']} baru, {stats['diperbarui']} diperbarui, {stats['dilewati']} dilewati"
            if commit:
                record_audit(None, "import", None, summary, stats)
            else:
                transaction.set_rollback(True)
        self.stdout.write(self.style.SUCCESS(summary + ("" if commit else " (SIMULASI, belum disimpan; pakai --commit)")))
