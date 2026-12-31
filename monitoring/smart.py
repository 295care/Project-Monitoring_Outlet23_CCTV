"""
Detail hardisk NVR (S.M.A.R.T.), perkiraan persentase kesehatan, dan tes hardisk.

NVR hanya memberi data ini ke akun yang boleh mengubah pengaturan (akun monitor dijawab "lowPrivilege"), jadi
semuanya memakai akun admin NVR. Password yang diketik di website atau di perintah hanya dipakai di memori.
Pembacaan harian (deploy/outlet23-hardisk) memakai password yang disimpan di VPS, hanya terbaca root:
  GET /ISAPI/ContentMgmt/Storage/hdd/<id>/SMARTTest/status  -> data S.M.A.R.T. (baca-saja). Semua site sekaligus
      lewat perintah cek_rekaman --smart, atau satu site lewat tombol "Baca ulang sekarang" (Admin).
  PUT /ISAPI/ContentMgmt/Storage/hdd/<id>/SMARTTest/start   -> tes singkat atau lengkap, tombol "Mulai tes
      hardisk" (Admin). Tes hanya membaca hardisk; rekaman tidak dihapus dan hardisk tidak diformat.

NVR tidak memberi angka persentase. Persentase di sini perkiraan CMS (lihat health()), bukan angka
resmi pabrik hardisk. Data yang tidak terbaca tampil "-", tidak pernah dianggap sehat.
"""

import urllib.error
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import channels, nvr_admin, rekaman
from .models import HddSample, HddSmart, HddTest, RecordingStatus

S = HddSmart
R = RecordingStatus
OLD_AFTER = timedelta(days=14)    # lebih lama dari ini diberi tanda supaya dibaca ulang
DASHBOARD_BELOW = 50             # kesehatan di bawah ini masuk Rekaman bermasalah di dashboard
SHOW_FOR = timedelta(days=60)     # lebih lama dari ini tidak ditampilkan lagi di daftar
TREND = timedelta(days=30)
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


def read(opener, base, hdd_id):
    """Baca S.M.A.R.T. satu hardisk dengan akun admin. Login ditolak -> nvr_admin.AdminRejected. Aman di thread."""
    try:
        raw = nvr_admin._request(opener, base + status_path(hdd_id))
    except nvr_admin.NvrError as e:
        code = str(e)[5:8]
        state = {"403": S.NO_ACCESS, "400": S.UNSUPPORTED, "404": S.UNSUPPORTED, "405": S.UNSUPPORTED,
                 "501": S.UNSUPPORTED}.get(code, S.UNKNOWN)
        return SmartResult(state, hdd_id, raw=str(e))
    except (urllib.error.URLError, OSError):
        return SmartResult(S.FAILED, hdd_id)
    try:
        data = parse_status(raw)
    except (ET.ParseError, ValueError):
        return SmartResult(S.UNKNOWN, hdd_id, raw=raw)
    return SmartResult(S.OK if data["attributes"] else S.UNKNOWN, hdd_id, data, raw)


def read_site(address, creds, hdd_id):
    base = f"http://{address}"
    return read(channels._opener(base, creds), base, hdd_id)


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


# --- Dipakai tombol di halaman detail dan perintah cek_rekaman --smart ---------------------------

def hdd_id(site):
    """Nomor hardisk di NVR (semua NVR memakai satu hardisk), "" kalau tidak ada yang terbaca."""
    row = R.objects.filter(site=site).first()
    ids = [str(h.get("id", "")) for h in (row.hdds if row else []) if h.get("state") != R.MISSING]
    return next((i for i in ids if i.isdigit()), "")


def _login(site, now):
    """(nomor hardisk, "") kalau boleh mencoba login admin, selain itu ("", alasan)."""
    from . import nvr_login

    disk = hdd_id(site)
    if not disk:
        return "", "Hardisk tidak terbaca di NVR."
    if nvr_login.recent_rejects(site, now) >= nvr_login.MAX_REJECTS:
        return "", (f"Login ke NVR ini sudah {nvr_login.MAX_REJECTS} kali ditolak dalam 30 menit terakhir. "
                    "Tunggu dulu supaya NVR tidak mengunci IP server.")
    return disk, ""


def _rejected(site, user, username, what):
    from .hikconnect import _rejected_audit

    _rejected_audit(site, user, username, what)
    return False, f"Username atau password {username} ditolak NVR. Periksa lagi (login dicoba satu kali saja)."


def refresh(site, user, username, password, now=None):
    """"Baca ulang sekarang" dengan akun admin NVR. Mengembalikan (berhasil, pesan)."""
    now = now or timezone.now()
    disk, why = _login(site, now)
    if why:
        return False, why
    try:
        res = read_site(site.probe_target, (username, password), disk)
    except nvr_admin.AdminRejected:
        return _rejected(site, user, username, "Baca detail hardisk")
    row = save(site, res, now)
    return (True, "Data hardisk dibaca ulang.") if row.state == S.OK else (False, f"{row.get_state_display()}.")


def due_today(site, now=None, password_at=0):
    """Nomor hardisk kalau site ini perlu dibaca di pembacaan harian, selain itu "".

    password_at: kapan password di server disimpan (detik epoch).
    """
    now = now or timezone.now()
    poll = getattr(site, "channel_poll", None)
    if not poll or not poll.ok or now - poll.checked_at > channels.FRESH_FOR:
        return ""   # NVR offline: dicoba lagi jam berikutnya
    row = getattr(site, "smart", None)
    today = timezone.localdate(now)
    if row and row.read_at and timezone.localdate(row.read_at) >= today:
        return ""
    # Hanya koneksi putus yang boleh diulang di hari yang sama. Password ditolak cukup sekali sehari
    # supaya NVR tidak mengunci akun admin, kecuali passwordnya baru saja diganti.
    new_password = row and row.state == S.REJECTED and row.tried_at.timestamp() < password_at
    if row and row.state not in (S.OK, S.FAILED) and timezone.localdate(row.tried_at) >= today and not new_password:
        return ""
    return _login(site, now)[0]


def _start_xml(kind):
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<HDDSMARTTest version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">'
            f"<testType>{kind}</testType></HDDSMARTTest>")


def start_test(site, user, username, password, kind, now=None):
    """Mulai tes hardisk dengan akun admin NVR. Login dicoba satu kali. Mengembalikan (berhasil, pesan)."""
    from .services import record_audit

    now = now or timezone.now()
    disk, why = _login(site, now)
    if why:
        return False, why
    base = f"http://{site.probe_target}"
    opener = channels._opener(base, (username, password))
    try:
        # Baca dulu: hasil tes sebelumnya ikut tercatat, dan tes yang masih berjalan tidak diganggu.
        before = read(opener, base, disk)
        if before.state == S.OK:
            save(site, before, now)
            if before.data["test_state"] == "progress":
                return False, "Tes hardisk masih berjalan di NVR. Tunggu sampai selesai."
        answer = nvr_admin._request(opener, base + start_path(disk), "PUT", _start_xml(kind))
    except nvr_admin.AdminRejected:
        return _rejected(site, user, username, "Tes hardisk")
    except nvr_admin.NvrError as e:
        return False, _refused(str(e), username)
    except (urllib.error.URLError, OSError) as e:
        return False, f"NVR tidak bisa dihubungi, tes belum dipastikan mulai: {getattr(e, 'reason', e)}"[:200]
    code = nvr_status_code(answer)
    if code not in ("", "0", "1"):
        return False, _refused(nvr_admin._status_text(answer) or f"kode {code}", username)
    HddTest.objects.filter(site=site, status=HddTest.RUNNING).update(status=HddTest.UNREAD, finished_at=now)
    test = HddTest.objects.create(site=site, user=user, kind=kind, started_at=now)
    record_audit(user, "hdd_test", site, f"{test.get_kind_display()} hardisk {site} dimulai ({username})", {"kind": kind})
    return True, f"{test.get_kind_display()} dimulai. Setelah selesai, klik \"Baca ulang sekarang\" untuk melihat hasilnya."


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
    """Kenaikan sektor rusak dalam 30 hari terakhir, None kalau belum ada pembanding."""
    if row is None or row.read_at is None:
        return None
    day = timezone.localdate(row.read_at)
    first = HddSample.objects.filter(site=site, day__gte=day - TREND, day__lt=day).order_by("day").first()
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
    """{site.pk: {"health", "temperature", "sectors", "read_at", "old"}} untuk daftar. states: {site.pk: kondisi hardisk}."""
    now = now or timezone.now()
    out = {}
    for row in S.objects.filter(site__in=sites, read_at__gte=now - SHOW_FOR):
        out[row.site_id] = {"health": health(row, states.get(row.site_id, "")), "temperature": row.temperature,
                            "sectors": count(row.attributes, REALLOCATED), "read_at": row.read_at,
                            "old": now - row.read_at > OLD_AFTER}
    return out
