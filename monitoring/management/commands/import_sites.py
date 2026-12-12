"""
Impor inventaris dari CSV (hasil ekspor sheet Data CCTV Outlet 23).

Data asli tidak disimpan di repository. Simpan CSV di komputer/VPS lalu
jalankan perintah ini. Default-nya hanya simulasi (dry run); tambahkan
--commit untuk benar-benar menyimpan.

Kolom yang dikenali (huruf besar/kecil bebas, judul boleh diawali alias, mis.
"IP Publik WAN"):
  router | nama router ("Router 12"), nama | outlet | site, ip, port, kamera,
  kanal, sn ("SN : AF147..." juga bisa), site_id, aktif, keterangan,
  alamat probe (IP:port publik), atau ip publik (boleh "IP:port") + port publik
Kolom lain (termasuk password/username, CCTV, RB) diabaikan dan tidak pernah dibaca.
Kolom kosong di kiri (sheet mulai dari kolom C) tidak masalah.

Jika tidak ada kolom aktif, keterangan yang berisi "hilang" (mis. "Unit Hilang")
membuat site nonaktif. Keterangan "Offline" tetap aktif (tetap dipantau).

Alamat probe adalah alamat yang dicek Prometheus (IP publik gateway dan port
dari ISP). Jika sheet tidak punya kolomnya, --probe-gateway dan
--probe-port-base mengisi bawaan gateway:(base + nomor router). Hasilnya wajib
dicek dengan `cek_prometheus` karena port ditetapkan ISP, bukan rumus.

Pencocokan baris dengan data yang sudah ada memakai ID site, lalu alamat
NVR (ip:port). Nama outlet tidak dipakai untuk mencocokkan karena ada nama
yang sama di beberapa router.
"""

import csv
import io
import re

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from monitoring.models import NvrRecord, Site, normalize_sn
from monitoring.services import record_audit

ALIASES = {
    "router": ["router", "nama router", "nama routerboard", "routerboard", "no router", "nomor router", "no"],
    "name": ["nama", "outlet", "nama outlet", "name", "site", "nama site"],
    "ip": ["ip", "ip nvr", "ip address", "alamat nvr"],
    "port": ["port", "port nvr"],
    "cams": ["kamera", "jumlah kamera", "cam", "cams"],
    "cap": ["kanal", "kapasitas", "kapasitas kanal", "channel"],
    "sn": ["sn", "sn nvr", "serial", "serial number"],
    "site_id": ["site_id", "id site", "site id"],
    "active": ["aktif", "active", "status"],
    "notes": ["keterangan", "ket", "catatan", "notes"],
    "probe": ["alamat probe", "probe", "target probe", "probe target"],
    "pub_ip": ["ip publik", "ip public", "public ip", "gateway"],
    "pub_port": ["port publik", "port public", "public port", "port gateway"],
}
INACTIVE_WORDS = ("0", "tidak", "no", "false", "nonaktif", "hilang")


def to_int(value):
    value = (value or "").strip()
    return int(value) if value.isdigit() else None


def router_no(value):
    """'12' atau 'Router 12' -> 12."""
    m = re.fullmatch(r"(?:router|r)?\s*(\d+)", (value or "").strip(), flags=re.I)
    return int(m.group(1)) if m else None


def find_columns(fieldnames):
    headers = {(h or "").strip().lower(): h for h in (fieldnames or []) if (h or "").strip()}
    cols = {}
    for key, names in ALIASES.items():
        for n in names:
            if n in headers:
                cols[key] = headers[n]
                break
        else:
            # Judul yang diawali alias panjang, mis. "IP Publik WAN" atau "Jumlah Kamera Terpasang".
            for n in names:
                if len(n) < 6:
                    continue
                hit = next((orig for low, orig in headers.items() if low.startswith(n + " ")), None)
                if hit and hit not in cols.values():
                    cols[key] = hit
                    break
    return cols


class Command(BaseCommand):
    help = "Impor inventaris site dari CSV. Tanpa --commit hanya simulasi."

    def add_arguments(self, parser):
        parser.add_argument("csv_path")
        parser.add_argument("--commit", action="store_true", help="Simpan ke database.")
        parser.add_argument("--delimiter", default="auto", help="Bawaan: deteksi otomatis koma atau titik koma.")
        parser.add_argument("--probe-gateway", help="IP publik gateway untuk alamat probe bawaan.")
        parser.add_argument("--probe-port-base", type=int,
                            help="Port bawaan = base + nomor router (router 1 = 3881 berarti base 3880).")

    @staticmethod
    def validate(site):
        try:
            site.full_clean()
        except ValidationError as exc:
            return exc
        return None

    def probe_for(self, get, cols, router, opts):
        if "probe" in cols and get("probe"):
            return get("probe"), "sheet"
        if "pub_ip" in cols and ":" in get("pub_ip"):
            return get("pub_ip"), "sheet"
        if "pub_ip" in cols and "pub_port" in cols and get("pub_ip") and get("pub_port"):
            return f"{get('pub_ip')}:{get('pub_port')}", "sheet"
        if opts.get("probe_gateway") and opts.get("probe_port_base") is not None:
            return f"{opts['probe_gateway']}:{opts['probe_port_base'] + router}", "bawaan"
        return None, None

    def handle(self, csv_path, commit=False, delimiter="auto", **opts):
        try:
            with open(csv_path, "rb") as raw_fh:
                data = raw_fh.read()
        except OSError as exc:
            raise CommandError(str(exc))
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252")  # CSV biasa dari Excel Windows
        if delimiter == "auto":
            first = text.splitlines()[0] if text else ""
            delimiter = ";" if first.count(";") > first.count(",") else ","
        with io.StringIO(text, newline="") as fh:
            reader = csv.DictReader(fh, delimiter=delimiter)
            cols = find_columns(reader.fieldnames)
            missing = [k for k in ("router", "ip") if k not in cols]
            if missing:
                raise CommandError(f"Kolom wajib tidak ditemukan: {', '.join(missing)}")
            rows = list(reader)

        stats = {"baru": 0, "diperbarui": 0, "dilewati": 0, "probe_bawaan": 0}
        with transaction.atomic():
            for lineno, raw in enumerate(rows, start=2):
                get = lambda k: (raw.get(cols[k]) or "").strip() if k in cols else ""
                router = router_no(get("router"))
                if router is None:
                    self.stdout.write(f"baris {lineno}: dilewati, nomor router kosong")
                    stats["dilewati"] += 1
                    continue
                site_id = (get("site_id") or f"S23-{router:03d}").upper()
                host, port = get("ip"), to_int(get("port")) or 80
                site = Site.objects.filter(site_id=site_id).first() or \
                    Site.objects.filter(nvr_host=host, nvr_port=port).first()
                is_new = site is None
                site = site or Site(site_id=site_id, source="import")
                active_raw = get("active").lower()
                site.name = get("name") or site.name
                site.router_number = router
                site.nvr_host, site.nvr_port = host, port
                site.camera_count = to_int(get("cams")) if "cams" in cols else site.camera_count
                site.channel_capacity = to_int(get("cap")) if "cap" in cols else site.channel_capacity
                if is_new:
                    site.nvr_sn = normalize_sn(get("sn"))
                notes = get("notes")
                if notes.lower() in ("aktif", "active"):
                    notes = ""
                site.notes = notes[:200] or site.notes
                probe, probe_src = self.probe_for(get, cols, router, opts)
                if probe:
                    site.probe_target = probe
                    if probe_src == "bawaan":
                        stats["probe_bawaan"] += 1
                if "active" in cols and active_raw:
                    site.is_active = not any(w in active_raw for w in INACTIVE_WORDS)
                    if not site.is_active and not site.inactive_reason:
                        site.inactive_reason = (get("notes") or get("active"))[:120]
                elif "active" not in cols and "hilang" in notes.lower():
                    site.is_active = False
                    site.inactive_reason = site.inactive_reason or notes[:120]
                problem = self.validate(site)
                if problem and "probe_target" in problem.message_dict:
                    self.stdout.write(f"baris {lineno} R{router}: alamat probe dikosongkan, "
                                      f"{problem.message_dict['probe_target'][0]}")
                    site.probe_target = ""
                    problem = self.validate(site)
                if problem:
                    exc = problem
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
            if stats["probe_bawaan"]:
                summary += (f", {stats['probe_bawaan']} alamat probe dari rumus bawaan"
                            " (cek dengan cek_prometheus)")
            if commit:
                record_audit(None, "import", None, summary, stats)
            else:
                transaction.set_rollback(True)
        self.stdout.write(self.style.SUCCESS(summary + ("" if commit else " (SIMULASI, belum disimpan; pakai --commit)")))
