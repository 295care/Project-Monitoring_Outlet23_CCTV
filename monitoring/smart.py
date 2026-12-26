"""
Detail hardisk NVR (S.M.A.R.T.), perkiraan persentase kesehatan, dan tes hardisk.

Dijalankan cek_kanal untuk site yang diaktifkan (cek_rekaman --smart --aktifkan):
  GET /ISAPI/ContentMgmt/Storage/hdd/<id>/SMARTTest/status  -> data S.M.A.R.T. (tiap 6 jam, atau tiap
      5 menit selama tes berjalan). Baca-saja, memakai akun monitor.
Hanya lewat tombol "Mulai tes hardisk" (Admin, password admin NVR diketik tiap kali, tidak disimpan):
  PUT /ISAPI/ContentMgmt/Storage/hdd/<id>/SMARTTest/start   -> tes singkat atau lengkap. Tes hanya
      membaca hardisk; rekaman tidak dihapus dan hardisk tidak diformat.

NVR tidak memberi angka persentase. Persentase di sini perkiraan CMS (lihat health()), bukan angka
resmi pabrik hardisk. Data yang tidak terbaca tampil "-", tidak pernah dianggap sehat.
"""

import urllib.error
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import channels, nvr_admin, rekaman
from .models import HddSample, HddSmart, HddTest, RecordingStatus

S = HddSmart
R = RecordingStatus
FEATURE = "smart"
READ_EVERY = timedelta(hours=6)
RETRY = {S.FAILED: timedelta(minutes=30), S.NO_ACCESS: timedelta(hours=24), S.UNSUPPORTED: timedelta(hours=24),
         S.UNKNOWN: timedelta(hours=6)}
FRESH_FOR = timedelta(hours=24)
MANUAL_GAP = timedelta(minutes=1)            # jeda tombol "Baca ulang sekarang"
MANUAL_GAP_REJECTED = timedelta(minutes=10)  # akun ditolak: jangan sampai NVR mengunci IP server
KEEP_SAMPLES = timedelta(days=90)

# Sesudah tes dimulai, NVR bisa sebentar masih melaporkan hasil tes sebelumnya.
TEST_GRACE = timedelta(minutes=1)
TEST_LIMIT = {HddTest.SHORT: timedelta(hours=2), HddTest.EXPANDED: timedelta(hours=48)}
TEST_RESULTS = {
    "ok": HddTest.PASSED, "aborted": HddTest.ABORTED, "interrupted": HddTest.ABORTED,
    "failed": HddTest.FAILED, "electronic_element_error": HddTest.FAILED, "servo_error": HddTest.FAILED,
    "read_failed": HddTest.FAILED,
}

REALLOCATED, PENDING, UNCORRECTABLE, TEMPERATURE = 5, 197, 198, 194
ATTRIBUTES = {  # id: (arti, nama asli)
    1: ("Kesalahan baca", "Raw Read Error Rate"),
    2: ("Kecepatan baca-tulis", "Throughput Performance"),
    3: ("Waktu mulai berputar", "Spin Up Time"),
    4: ("Jumlah mulai dan berhenti", "Start/Stop Count"),
    5: ("Sektor rusak yang sudah dialihkan", "Reallocated Sector Count"),
    7: ("Kesalahan mencari posisi", "Seek Error Rate"),
    8: ("Kecepatan mencari posisi", "Seek Time Performance"),
    9: ("Lama menyala", "Power-on Hours"),
    10: ("Gagal mulai berputar", "Spin Up Retry Count"),
    11: ("Kalibrasi ulang", "Calibration Retry Count"),
    12: ("Jumlah nyala-mati", "Power Cycle Count"),
    183: ("Penurunan kecepatan SATA", "SATA Downshift Count"),
    184: ("Kesalahan data di dalam hardisk", "End-to-End Error"),
    187: ("Kesalahan yang tidak bisa diperbaiki", "Reported Uncorrectable Errors"),
    188: ("Perintah melewati batas waktu", "Command Timeout"),
    189: ("Kepala tulis terlalu tinggi", "High Fly Writes"),
    190: ("Suhu udara di hardisk", "Airflow Temperature"),
    191: ("Guncangan", "G-Sense Error Rate"),
    192: ("Mati mendadak", "Power-off Retract Count"),
    193: ("Jumlah parkir kepala baca", "Load Cycle Count"),
    194: ("Suhu", "Temperature"),
    195: ("Kesalahan baca yang diperbaiki", "Hardware ECC Recovered"),
    196: ("Kejadian pengalihan sektor", "Reallocation Event Count"),
    197: ("Sektor yang menunggu dialihkan", "Current Pending Sector"),
    198: ("Sektor yang gagal dibaca", "Offline Uncorrectable"),
    199: ("Kesalahan kabel data", "UltraDMA CRC Error Count"),
    200: ("Kesalahan tulis", "Write Error Rate"),
    240: ("Lama kepala baca bekerja", "Head Flying Hours"),
    241: ("Total data ditulis", "Total LBAs Written"),
    242: ("Total data dibaca", "Total LBAs Read"),
}
FIRST = (REALLOCATED, PENDING, UNCORRECTABLE, TEMPERATURE)   # ditampilkan paling atas


@dataclass
class SmartResult:
    state: str
    hdd_id: str = ""
    data: dict = field(default_factory=dict)
    raw: str = ""


# --- Membaca ---------------------------------------------------------------------------

def status_path(hdd_id):
    return f"{rekaman.STORAGE_PATH}/hdd/{hdd_id}/SMARTTest/status"


def start_path(hdd_id):
    return f"{rekaman.STORAGE_PATH}/hdd/{hdd_id}/SMARTTest/start"


def _direct(node, name):
    """Isi anak langsung (bukan milik TestResult di dalamnya)."""
    for c in node:
        if channels._local(c.tag).lower() == name:
            return (c.text or "").strip()
    return ""


def _int(text):
    try:
        return int(text)
    except ValueError:
        return None


def parse_status(xml_text):
    root = ET.fromstring(xml_text)
    if channels._local(root.tag).lower() != "smartteststatus":
        raise ValueError("bukan SMARTTestStatus")
    attrs = []
    for node in root.iter():
        if channels._local(node.tag).lower() != "testresult":
            continue
        aid = _int(_direct(node, "attributeid"))
        if not aid:   # NVR mengisi baris kosong dengan id 0
            continue
        attrs.append({"id": aid, "value": _int(_direct(node, "value")), "worst": _int(_direct(node, "worst")),
                      "threshold": _int(_direct(node, "thresholds")), "raw": _int(_direct(node, "rawvalue"))})
    temp, days = _int(_direct(root, "temprature") or _direct(root, "temperature")), _int(_direct(root, "poweronday"))
    return {
        "temperature": temp if temp and 0 < temp < 120 else None,
        "power_on_days": days if days is not None and days >= 0 and attrs else None,
        "self_eval": _direct(root, "selfevaluaingstatus").lower()[:20],
        "all_eval": _direct(root, "allevaluaingstatus").lower()[:20],
        "test_state": _direct(root, "selfteststatus").lower()[:30],
        "test_percent": _int(_direct(root, "selftestpercent")),
        "attributes": attrs,
    }


def read_with(opener, base, hdd_id):
    try:
        raw = rekaman._fetch(opener, base, status_path(hdd_id))
    except rekaman.ReadError as e:
        return SmartResult(e.state or S.FAILED, hdd_id)
    try:
        data = parse_status(raw)
    except (ET.ParseError, ValueError):
        return SmartResult(S.UNKNOWN, hdd_id, raw=raw)
    return SmartResult(S.OK if data["attributes"] else S.UNKNOWN, hdd_id, data, raw)


def read(address, creds, hdd_id):
    """Baca S.M.A.R.T. satu hardisk. Aman di thread (tanpa database)."""
    base = f"http://{address}"
    return read_with(channels._opener(base, creds), base, hdd_id)


# --- Persentase kesehatan -----------------------------------------------------------------

def count(attributes, aid):
    """Jumlah sektor dari angka asli atribut, None kalau NVR tidak memberikannya."""
    raw = next((a["raw"] for a in attributes if a["id"] == aid), None)
    if raw is None or raw < 0:
        return None
    # Sebagian hardisk menyimpan angka lain di bagian atas atribut 5.
    return raw & 0xFFFF if aid == REALLOCATED else raw & 0xFFFFFFFF


def _step(n, steps):
    return next((cut for limit, cut in steps if n >= limit), 0)


@dataclass
class Health:
    percent: int
    cuts: list            # [(persen, sebab)]
    cap: str = ""         # penjelasan kalau nilainya dibatasi

    @property
    def level(self):
        return "good" if self.percent >= 90 else "watch" if self.percent >= 70 else "weak" if self.percent >= 30 else "bad"

    @property
    def title(self):
        return {"good": "Kondisi baik", "watch": "Perlu dipantau", "weak": "Mulai rusak, siapkan penggantinya",
                "bad": "Segera ganti hardisk"}[self.level]

    @property
    def failing(self):
        return self.percent < 70


def _num(n):
    return f"{n:,}".replace(",", ".")


def health(row, hdd_state=""):
    """Perkiraan kesehatan 0-100 dari data S.M.A.R.T., atau None kalau datanya tidak cukup."""
    if hdd_state == R.MISSING or row is None or count(row.attributes, REALLOCATED) is None:
        return None
    cuts = []

    def cut(points, why):
        if points:
            cuts.append((points, why))

    n = count(row.attributes, REALLOCATED)
    cut(_step(n, [(1000, 60), (100, 35), (10, 20), (1, 10)]), f"{_num(n)} sektor rusak")
    for aid, what in ((PENDING, "sektor menunggu dialihkan"), (UNCORRECTABLE, "sektor gagal dibaca")):
        n = count(row.attributes, aid) or 0
        cut(_step(n, [(100, 50), (10, 30), (1, 15)]), f"{_num(n)} {what}")
    if row.temperature:
        cut(_step(row.temperature, [(60, 10), (55, 5)]), f"suhu {row.temperature}°C")
    if row.power_on_days:
        years = row.power_on_days / 365
        cut(20 if years > 5 else 10 if years > 3 else 0, f"sudah menyala {int(years)} tahun lebih")
    percent = max(0, 100 - sum(p for p, _ in cuts))
    limits = [
        (20, hdd_state == R.ERROR, "NVR melaporkan hardisk rusak (error)"),
        (20, row.self_eval == "error" or row.all_eval == "fault", "hardisk dinilai gagal"),
        (20, TEST_RESULTS.get(row.test_state) == HddTest.FAILED, "tes hardisk terakhir gagal"),
        (69, row.all_eval == "badsectors", "NVR menilai ada sektor rusak"),
    ]
    limit, why = next(((v, w) for v, on, w in limits if on), (100, ""))
    if percent > limit:
        return Health(limit, cuts, f"Dibatasi paling tinggi {limit}% karena {why}.")
    return Health(percent, cuts)


# --- Menyimpan ----------------------------------------------------------------------------

def save(site, res, now=None):
    """Simpan hasil baca. Kalau gagal, data terakhir yang berhasil dibaca tetap disimpan."""
    now = now or timezone.now()
    with transaction.atomic():
        row = S.objects.filter(site=site).first() or S(site=site)
        row.state, row.tried_at = res.state, now
        row.next_try_at = now + RETRY.get(res.state, READ_EVERY)
        if res.state == S.OK:
            old_days, new_days = row.power_on_days, res.data["power_on_days"]
            if old_days is not None and new_days is not None and new_days < old_days - 1:
                HddSample.objects.filter(site=site).delete()   # hardisk diganti: tren lama tidak berlaku
            row.hdd_id, row.read_at = res.hdd_id, now
            for k, v in res.data.items():
                setattr(row, k, v)
            sectors = count(row.attributes, REALLOCATED)
            if sectors is not None:
                HddSample.objects.update_or_create(site=site, day=timezone.localdate(now), defaults={"sectors": sectors})
            HddSample.objects.filter(site=site, day__lt=timezone.localdate(now - KEEP_SAMPLES)).delete()
        row.save()
        _settle_test(site, row if res.state == S.OK else None, now)
    return row


def _settle_test(site, row, now):
    """Perbarui tes yang sedang berjalan dari hasil baca terakhir."""
    test = running_test(site)
    if test is None:
        return
    age = now - test.started_at
    if row is not None and row.test_state == "progress":
        test.percent = row.test_percent
        test.seen_running = True
    elif row is not None and row.test_state in TEST_RESULTS and (test.seen_running or age >= TEST_GRACE):
        test.status, test.finished_at = TEST_RESULTS[row.test_state], now
    if test.status == HddTest.RUNNING and age > TEST_LIMIT[test.kind]:
        test.status, test.finished_at = HddTest.UNREAD, now
    test.save()


def running_test(site):
    return HddTest.objects.filter(site=site, status=HddTest.RUNNING).first()


# --- Aktif bertahap dan pengecekan otomatis ---------------------------------------------------

def scope():
    return rekaman.scope(FEATURE)


def set_scope(value):
    rekaman.set_scope(value, FEATURE)


def enabled(site):
    wanted = scope()
    return wanted == rekaman.ALL or site.router_number in wanted


def hdd_id(site):
    """Nomor hardisk di NVR (semua NVR memakai satu hardisk), "" kalau tidak ada yang terbaca."""
    row = R.objects.filter(site=site).first()
    ids = [str(h.get("id", "")) for h in (row.hdds if row else []) if h.get("state") != R.MISSING]
    return next((i for i in ids if i.isdigit()), "")


def check_all(creds, reader=read, now=None, workers=8):
    """Baca site yang aktif, NVR-nya baru saja terbaca, dan sudah waktunya. Mengembalikan jumlah yang berhasil."""
    from . import nvr_login

    now = now or timezone.now()
    wanted = scope()
    # Site yang sedang dites tetap dibaca walaupun pembacaan rutinnya belum diaktifkan.
    running = set(HddTest.objects.filter(status=HddTest.RUNNING).values_list("site_id", flat=True))
    if not wanted and not running:
        return 0
    jobs = []
    for site in channels.pilot_sites().select_related("channel_poll", "smart"):
        if wanted != rekaman.ALL and site.router_number not in wanted and site.pk not in running:
            continue
        poll = getattr(site, "channel_poll", None)
        if not poll or not poll.ok or now - poll.checked_at > channels.FRESH_FOR:
            if site.pk in running:
                _settle_test(site, None, now)
            continue
        row = getattr(site, "smart", None)
        testing = site.pk in running and (row is None or row.state == S.OK)
        # Jeda 1 menit: timer 5 menit tidak selalu tepat.
        if row and row.next_try_at > now + timedelta(minutes=1) and not testing:
            if site.pk in running:
                _settle_test(site, None, now)
            continue
        disk = hdd_id(site)
        if disk:
            jobs.append((site, nvr_login.creds_for(site, creds), disk))
    if not jobs:
        return 0
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as ex:
        results = list(ex.map(lambda j: reader(j[0].probe_target, j[1], j[2]), jobs))
    return sum(1 for (site, *_), res in zip(jobs, results) if save(site, res, now).state == S.OK)


# --- Tombol di halaman detail --------------------------------------------------------------------

def refresh(site, creds, reader=read, now=None):
    """"Baca ulang sekarang" dengan akun monitor. Mengembalikan (berhasil, pesan)."""
    from . import nvr_login

    now = now or timezone.now()
    disk = hdd_id(site)
    if not disk:
        return False, "Hardisk tidak terbaca di NVR, jadi datanya tidak bisa diambil."
    if not creds:
        return False, "Akun monitor NVR belum diatur di server."
    row = S.objects.filter(site=site).first()
    gap = MANUAL_GAP_REJECTED if row and row.state == S.NO_ACCESS else MANUAL_GAP
    if row and now - row.tried_at < gap:
        return False, f"Baru saja dibaca. Coba lagi {int(gap.total_seconds() // 60)} menit setelah pembacaan terakhir."
    row = save(site, reader(site.probe_target, nvr_login.creds_for(site, creds), disk), now)
    if row.state == S.OK:
        return True, "Data hardisk dibaca ulang."
    return False, f"{row.get_state_display()}."


def _start_xml(kind):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<HDDSMARTTest version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">'
            f"<testType>{kind}</testType></HDDSMARTTest>")


def start_test(site, user, username, password, kind, now=None):
    """Mulai tes hardisk dengan akun admin NVR. Login dicoba satu kali. Mengembalikan (berhasil, pesan)."""
    from . import nvr_login
    from .hikconnect import _rejected_audit
    from .services import record_audit

    now = now or timezone.now()
    disk = hdd_id(site)
    if not disk:
        return False, "Hardisk tidak terbaca di NVR, jadi tidak bisa dites."
    if running_test(site):
        return False, "Tes hardisk masih berjalan. Tunggu sampai selesai."
    if nvr_login.recent_rejects(site, now) >= nvr_login.MAX_REJECTS:
        return False, (f"Login ke NVR ini sudah {nvr_login.MAX_REJECTS} kali ditolak dalam 30 menit terakhir. "
                       "Tunggu dulu supaya NVR tidak mengunci IP server.")
    base = f"http://{site.probe_target}"
    opener = channels._opener(base, (username, password))
    try:
        answer = nvr_admin._request(opener, base + start_path(disk), "PUT", _start_xml(kind))
    except nvr_admin.AdminRejected:
        _rejected_audit(site, user, username, "Tes hardisk")
        return False, f"Username atau password {username} ditolak NVR. Periksa lagi (login dicoba satu kali saja)."
    except nvr_admin.NvrError as e:
        return False, _refused(str(e), username)
    except (urllib.error.URLError, OSError) as e:
        return False, f"NVR tidak bisa dihubungi, tes belum dipastikan mulai: {getattr(e, 'reason', e)}"[:200]
    code = nvr_status_code(answer)
    if code not in ("", "0", "1"):
        return False, _refused(nvr_admin._status_text(answer) or f"kode {code}", username)
    test = HddTest.objects.create(site=site, user=user, kind=kind, started_at=now)
    record_audit(user, "hdd_test", site, f"{test.get_kind_display()} hardisk {site} dimulai ({username})", {"kind": kind})
    # Sekalian baca datanya dengan akun yang sama; gagal di sini tidak membatalkan tes.
    res = read_with(opener, base, disk)
    if res.state == S.OK:
        save(site, res, now)
    return True, f"{test.get_kind_display()} dimulai. Hasilnya diperbarui otomatis tiap 5 menit."


def nvr_status_code(xml_text):
    try:
        return channels._text(ET.fromstring(xml_text), "statusCode")
    except ET.ParseError:
        return ""


def _refused(text, username):
    low = text.lower()
    if "busy" in low:
        return "NVR sedang sibuk atau tes lain masih berjalan. Coba lagi nanti."
    if "403" in low or "privilege" in low or "permission" in low:
        return f"Akun {username} tidak punya izin untuk tes hardisk. Pakai akun admin NVR."
    if "notsupport" in low or "404" in low:
        return "NVR ini tidak mendukung tes hardisk dari website."
    return f"NVR menolak tes hardisk: {text}"[:200]


# --- Tampilan ------------------------------------------------------------------------------------

def sector_growth(site, row):
    """Kenaikan sektor rusak dalam 7 hari terakhir, None kalau belum ada pembanding."""
    if row is None or row.read_at is None:
        return None
    day = timezone.localdate(row.read_at)
    first = HddSample.objects.filter(site=site, day__gte=day - timedelta(days=7), day__lt=day).order_by("day").first()
    now = count(row.attributes, REALLOCATED)
    if first is None or now is None:
        return None
    return {"n": max(0, now - first.sectors), "days": (day - first.day).days}


def attribute_rows(row):
    out = []
    for a in row.attributes:
        name, original = ATTRIBUTES.get(a["id"], ("Data lain dari hardisk", f"Attribute {a['id']}"))
        note, hot = "Aman", False
        if a["id"] in (REALLOCATED, PENDING, UNCORRECTABLE) and count([a], a["id"]):
            note, hot = "Perlu diperhatikan", True
        elif a["id"] == TEMPERATURE and row.temperature and row.temperature >= 55:
            note, hot = "Panas", True
        elif a["threshold"] and a["value"] is not None and a["value"] <= a["threshold"]:
            note, hot = "Melewati batas", True
        shown = count([a], a["id"]) if a["id"] in (REALLOCATED, PENDING, UNCORRECTABLE) else a["raw"]
        if a["id"] == TEMPERATURE and row.temperature:
            shown = row.temperature   # angka aslinya bisa berisi suhu terendah dan tertinggi sekaligus
        out.append({**a, "raw": shown, "name": name, "original": original, "note": note, "hot": hot})
    out.sort(key=lambda a: (FIRST.index(a["id"]) if a["id"] in FIRST else len(FIRST), a["id"]))
    return out


def summaries(sites, states, now=None):
    """{site.pk: {"health", "temperature", "sectors"}} untuk daftar. states: {site.pk: kondisi hardisk}."""
    now = now or timezone.now()
    out = {}
    for row in S.objects.filter(site__in=sites, read_at__gte=now - FRESH_FOR):
        out[row.site_id] = {"health": health(row, states.get(row.site_id, "")), "temperature": row.temperature,
                            "sectors": count(row.attributes, REALLOCATED)}
    return out
