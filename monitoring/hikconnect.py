"""
Status Hik-Connect (Akses Platform) tiap NVR, baca-saja.

Dibaca oleh cek_kanal (tiap 5 menit) pada koneksi yang sama dengan status kamera:
  GET /ISAPI/System/Network/EZVIZ -> enabled, registerStatus, alamat server

Sama dengan menu web NVR Konfigurasi > Jaringan > Pengaturan Lanjut > Akses Platform
("Status Registrasi: Online/Offline"). Tidak ada pengaturan NVR yang diubah, dan kode
verifikasi Hik-Connect di jawaban NVR diabaikan (tidak disimpan, tidak ditampilkan).
"""

import re
import urllib.error
from datetime import timedelta
import xml.etree.ElementTree as ET

from django.utils import timezone

from .models import HikConnectEvent, HikConnectStatus

PATH = "/ISAPI/System/Network/EZVIZ"
TIMEOUT = 10
S = HikConnectStatus


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _first(root, name):
    for n in root.iter():
        if _local(n.tag) == name:
            return (n.text or "").strip()
    return ""


def parse(xml_text):
    """(state, server) dari jawaban /ISAPI/System/Network/EZVIZ."""
    root = ET.fromstring(xml_text)
    enabled = _first(root, "enabled").lower() == "true"
    server = (_first(root, "hostName") or _first(root, "ipAddress") or _first(root, "serverAddress"))[:120]
    if not enabled:
        return S.DISABLED, server
    reg = _first(root, "registerStatus").lower()
    return (S.ONLINE if reg in ("true", "online", "1") else S.OFFLINE), server


def read(opener, base):
    """(state, server), atau None kalau tidak terbaca (NVR putus di tengah jalan, jawaban aneh).

    Semua kegagalan di sini tidak menggagalkan pembacaan kamera dan tidak memicu jeda login:
    akun monitor yang bisa membaca kamera tapi ditolak di alamat ini berarti tidak punya izin.
    """
    try:
        with opener.open(base + PATH, timeout=TIMEOUT) as r:
            return parse(r.read(200_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return S.NO_ACCESS, ""
        if e.code in (404, 405, 501):
            return S.UNSUPPORTED, ""
        return None
    except (urllib.error.URLError, OSError, ET.ParseError, ValueError):
        return None


def save(site, state, server, now=None):
    """Simpan status terbaru; buka/tutup riwayat offline saat berubah."""
    now = now or timezone.now()
    row = S.objects.filter(site=site).first()
    was_offline = bool(row and row.state == S.OFFLINE)
    if row is None:
        row = S(site=site, state=state, since=now)
    elif row.state != state:
        row.state, row.since = state, now
    row.server, row.checked_at = server, now
    row.save()
    if state == S.OFFLINE and not was_offline:
        if not HikConnectEvent.objects.filter(site=site, ended_at__isnull=True).exists():
            HikConnectEvent.objects.create(site=site, started_at=now)
    elif state != S.OFFLINE:
        HikConnectEvent.objects.filter(site=site, ended_at__isnull=True).update(ended_at=now)
    return row


# --- Halaman Platform Access ---------------------------------------------------------

FRESH_FOR = timedelta(minutes=20)  # sama dengan status kamera
RECENT_DAYS = 30
FILTERS = [("semua", "Semua"), ("offline", "Offline"), ("online", "Online"), ("lain", "Lainnya")]


def _key(site, row, nvr_status, now):
    """Kategori satu baris: online, offline, atau lain (dengan teks penjelasnya)."""
    if not site.channel_check:
        return "lain", "Belum dicek (cek kamera belum aktif)"
    if row is None:
        return "lain", "Belum terbaca"
    if nvr_status == "offline":
        return "lain", "NVR offline"
    if now - row.checked_at > FRESH_FOR:
        return "lain", "Data lama, NVR tidak terbaca"
    if row.state in (S.ONLINE, S.OFFLINE):
        return row.state, row.get_state_display()
    return "lain", row.get_state_display()


def overview(sites, snap, now=None):
    """Baris tabel Platform Access dan jumlah per kategori."""
    from django.db.models import Count, Q

    now = now or timezone.now()
    rows_by_site = {r.site_id: r for r in S.objects.filter(site__in=sites)}
    since = now - timedelta(days=RECENT_DAYS)
    counts30 = dict(HikConnectEvent.objects.filter(site__in=sites)
                    .filter(Q(started_at__gte=since) | Q(ended_at__isnull=True) | Q(ended_at__gte=since))
                    .values_list("site").annotate(n=Count("id")))
    out = []
    for site in sorted(sites, key=lambda s: s.router_number):
        row = rows_by_site.get(site.pk)
        st = snap.statuses.get(site.pk) if snap else None
        nvr = st.status if st else ""
        key, text = _key(site, row, nvr, now)
        out.append({
            "site": site, "row": row, "nvr": nvr, "key": key, "text": text,
            "since": row.since if row and key in ("online", "offline") else None,
            "offline_30": counts30.get(site.pk, 0),
        })
    counts = {k: sum(1 for r in out if r["key"] == k) for k in ("online", "offline", "lain")}
    counts["semua"] = len(out)
    # Offline paling lama di atas, supaya yang perlu ditangani terlihat lebih dulu.
    out.sort(key=lambda r: ({"offline": 0, "online": 2}.get(r["key"], 1),
                            r["since"] or now if r["key"] == "offline" else now, r["site"].router_number))
    return out, counts


def site_events(site, limit=10):
    return list(HikConnectEvent.objects.filter(site=site)[:limit])


# --- Kode verifikasi Hik-Connect (Admin) -----------------------------------------------
# Kode verifikasi = "Kata Sandi Enkripsi" di menu Akses Platform NVR. Dibaca langsung dari NVR
# saat Admin menekan tombol, tidak pernah disimpan di database, log, atau audit log.



_CODE_TAG = re.compile(r"(<verificationCode>)([^<]*)(</verificationCode>)")
CODE_RULE = "6 sampai 12 karakter, hanya huruf dan angka, minimal satu huruf besar, satu huruf kecil, dan satu angka"


class CodeError(Exception):
    def __init__(self, message, rejected=False):
        super().__init__(message)
        self.rejected = rejected


def code_from_xml(xml_text):
    """Kode verifikasi dari jawaban EZVIZ, atau "" kalau tidak dikirim NVR atau tersamar (****)."""
    root = ET.fromstring(xml_text)
    code = _first(root, "verificationCode")
    if not code or set(code) <= {"*"}:
        return ""
    return code


def valid_code(code):
    return bool(re.fullmatch(r"[A-Za-z0-9]{6,12}", code or "") and re.search(r"[A-Z]", code)
                and re.search(r"[a-z]", code) and re.search(r"\d", code))


def _nvr(address, creds):
    from .nvr_admin import AdminRejected, NvrError, _request

    base = f"http://{address}"
    opener = _opener_for(base, creds)

    def call(method="GET", body=None):
        try:
            return _request(opener, base + PATH, method, body)
        except AdminRejected as e:
            raise CodeError("Username atau password ditolak NVR (login dicoba satu kali saja).", rejected=True) from e
        except NvrError as e:
            raise CodeError(f"NVR menolak permintaan ({e}).") from e
        except OSError as e:
            raise CodeError("NVR tidak bisa dihubungi.") from e
    return call


def _opener_for(base, creds):
    from .channels import _opener

    return _opener(base, creds)


def read_code(address, creds):
    """Kode verifikasi saat ini, atau "" kalau akun ini tidak diberi kodenya. CodeError kalau gagal."""
    call = _nvr(address, creds)
    try:
        return code_from_xml(call())
    except ET.ParseError as e:
        raise CodeError("Jawaban NVR bukan XML yang dikenali.") from e


def change_code(address, admin_creds, new_code):
    """Ganti kode verifikasi di NVR (akun admin). Mengembalikan True kalau terbaca ulang sama."""
    from xml.sax.saxutils import escape

    if not valid_code(new_code):
        raise CodeError(f"Kode baru harus {CODE_RULE}.")
    call = _nvr(address, admin_creds)
    xml = call()
    tag = f"<verificationCode>{escape(new_code)}</verificationCode>"
    if _CODE_TAG.search(xml):
        body = _CODE_TAG.sub(lambda m: tag, xml, count=1)
    elif "</EZVIZ>" in xml:
        body = xml.replace("</EZVIZ>", tag + "</EZVIZ>", 1)
    else:
        raise CodeError("Pengaturan Hik-Connect NVR ini tidak dikenali.")
    call("PUT", body)
    try:
        return code_from_xml(call()) == new_code
    except (CodeError, ET.ParseError):
        return False


def _rejected_audit(site, user, username, what):
    from .services import record_audit

    record_audit(user, "nvr_login", site, f"{what} {site} ditolak: username atau password {username} salah",
                 {"event": "rejected", "login_user": username})


def show_code(site, user, admin_creds=None, monitor_creds=None):
    """(kode, cara) untuk Admin. Kode "" = akun monitor tidak diberi kode, perlu akun admin NVR."""
    from . import nvr_login
    from .services import record_audit

    if admin_creds:
        if nvr_login.recent_rejects(site) >= nvr_login.MAX_REJECTS:
            raise CodeError("Login ke NVR ini sudah ditolak beberapa kali dalam 30 menit terakhir. Tunggu dulu.")
        try:
            code = read_code(site.probe_target, admin_creds)
        except CodeError as e:
            if e.rejected:
                _rejected_audit(site, user, admin_creds[0], "Lihat kode Hik-Connect")
            raise
        how = f"akun {admin_creds[0]}"
    else:
        if not monitor_creds:
            raise CodeError("Akun monitor NVR belum diatur di server.")
        code = read_code(site.probe_target, nvr_login.creds_for(site, monitor_creds))
        how = "akun monitor"
    if code:
        record_audit(user, "hik_code", site, f"Kode verifikasi Hik-Connect {site} dilihat (dibaca lewat {how})")
    return code


def set_code(site, user, admin_creds, new_code):
    from . import nvr_login
    from .services import record_audit

    if nvr_login.recent_rejects(site) >= nvr_login.MAX_REJECTS:
        raise CodeError("Login ke NVR ini sudah ditolak beberapa kali dalam 30 menit terakhir. Tunggu dulu.")
    try:
        verified = change_code(site.probe_target, admin_creds, new_code)
    except CodeError as e:
        if e.rejected:
            _rejected_audit(site, user, admin_creds[0], "Ganti kode Hik-Connect")
        raise
    record_audit(user, "hik_code", site, f"Kode verifikasi Hik-Connect {site} diganti lewat website ({admin_creds[0]})",
                 {"verified": verified})
    return verified
