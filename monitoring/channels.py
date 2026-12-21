"""
Uji coba status kamera per kanal dari NVR Hikvision (ISAPI, baca-saja).

Server memanggil beberapa alamat di tiap NVR lewat IP publik:port (alamat publik):
  GET /ISAPI/ContentMgmt/InputProxy/channels/status  -> online/offline tiap kanal IP
  GET /ISAPI/ContentMgmt/InputProxy/channels         -> nama kanal
  GET /ISAPI/System/deviceInfo                       -> SN NVR
  GET /ISAPI/System/Network/EZVIZ                    -> status Hik-Connect (lihat hikconnect.py)
  GET info kamera lewat NVR (CAMERA_INFO_PATHS)      -> model, SN, firmware kamera;
      hanya untuk kanal yang datanya belum ada atau sudah lebih dari sehari.

Login memakai akun lihat-saja di NVR (NVR_MONITOR_USER / NVR_MONITOR_PASSWORD) yang
dibaca dari /etc/outlet23/nvr-monitor.env oleh layanan outlet23-kanal saja.
Password tidak pernah disimpan di database dan tidak ditampilkan di website.
Tidak ada perintah yang mengubah pengaturan NVR.
"""

import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from . import hikconnect
from .models import CHANNEL_CHOICES, ChannelAlias, ChannelEvent, ChannelPoll, ChannelStatus, Site

STATUS_PATH = "/ISAPI/ContentMgmt/InputProxy/channels/status"
NAMES_PATH = "/ISAPI/ContentMgmt/InputProxy/channels"
DEVICE_PATH = "/ISAPI/System/deviceInfo"
# Info kamera (model, SN, firmware) dibaca lewat NVR. Alamatnya berbeda antar firmware NVR,
# jadi dicoba berurutan dan yang berhasil diingat per NVR.
CAMERA_INFO_PATHS = (
    "/ISAPI/ContentMgmt/InputProxy/channels/{ch}/portal/ISAPI/System/deviceInfo",
    "/ISAPI/ContentMgmt/InputProxy/channels/{ch}/deviceInfo",
)
NO_INFO_PATH = "-"
CAMERA_INFO_AGE = timedelta(hours=24)
TIMEOUT = 10
AUTH_PAUSE = timedelta(minutes=60)
# Hasil baca kanal lebih tua dari ini tidak dipakai untuk status "Kamera bermasalah"
# (cek_kanal jalan tiap 5 menit; 20 menit = beberapa kali gagal jalan berturut-turut).
FRESH_FOR = timedelta(minutes=20)

DETAIL_TEXT = {
    "connect": "Normal",
    "offline": "Kamera tidak terhubung",
    "netunreachable": "Jaringan kamera putus",
    "ipcstreamfail": "Stream kamera gagal",
    "passworderror": "Login kamera ditolak",
    "usernameerror": "Login kamera ditolak",
    "ipcconflict": "IP kamera bentrok",
    "notexist": "Kamera tidak ditemukan",
    "overSysBandwidth".lower(): "Bandwidth NVR penuh",
}


class AuthRejected(Exception):
    pass


@dataclass
class Channel:
    channel: int
    online: bool
    detail: str = ""
    camera_ip: str = ""
    protocol: str = ""
    name: str = ""
    serial: str = ""
    model: str = ""
    firmware: str = ""
    info_read: bool = False   # True kalau info kamera berhasil dibaca pada pembacaan ini


@dataclass
class PollResult:
    ok: bool
    channels: list = field(default_factory=list)
    error: str = ""
    auth_rejected: bool = False
    serial: str = ""   # serialNumber lengkap dari NVR
    model: str = ""
    info_path: str = None  # alamat info kamera yang dipakai (None = tidak dicoba)
    hik: tuple = None  # (status, server) Hik-Connect, None = tidak terbaca


def credentials():
    user = os.environ.get("NVR_MONITOR_USER", "").strip()
    pw = os.environ.get("NVR_MONITOR_PASSWORD", "")
    return (user, pw) if user and pw else None


def detail_text(code):
    return DETAIL_TEXT.get((code or "").lower(), code or "")


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _find(node, name):
    for child in node.iter():
        if _local(child.tag) == name:
            return child
    return None


def _text(node, name):
    n = _find(node, name)
    return (n.text or "").strip() if n is not None and n.text else ""


def parse_status(xml_text):
    root = ET.fromstring(xml_text)
    out = []
    for node in root.iter():
        if _local(node.tag) != "InputProxyChannelStatus":
            continue
        try:
            ch = int(_text(node, "id"))
        except ValueError:
            continue
        out.append(Channel(
            channel=ch,
            online=_text(node, "online").lower() == "true",
            detail=_text(node, "chanDetectResult"),
            camera_ip=_text(node, "ipAddress") or _text(node, "hostName"),
            protocol=_text(node, "proxyProtocol"),
            serial=_text(node, "serialNumber")[:80],
            model=_text(node, "model")[:60],
            firmware=_text(node, "firmwareVersion")[:60],
        ))
    return sorted(out, key=lambda c: c.channel)


def parse_channels(xml_text):
    """{kanal: {name, serial, model, firmware}} dari daftar kanal IP di NVR."""
    root = ET.fromstring(xml_text)
    out = {}
    for node in root.iter():
        if _local(node.tag) != "InputProxyChannel":
            continue
        try:
            ch = int(_text(node, "id"))
        except ValueError:
            continue
        out[ch] = {"name": _text(node, "name")[:80], "serial": _text(node, "serialNumber")[:80],
                   "model": _text(node, "model")[:60], "firmware": _text(node, "firmwareVersion")[:60]}
    return out


def parse_names(xml_text):
    return {ch: d["name"] for ch, d in parse_channels(xml_text).items()}


def parse_camera_info(xml_text):
    """(serial, model, firmware) dari deviceInfo kamera, atau None kalau tidak ada SN."""
    root = ET.fromstring(xml_text)
    serial = _text(root, "serialNumber")[:80]
    if not serial:
        return None
    return serial, _text(root, "model")[:60], _text(root, "firmwareVersion")[:60]


class OneShotDigest(urllib.request.HTTPDigestAuthHandler):
    """Digest auth yang hanya mencoba password SEKALI per permintaan.

    Bawaan urllib mencoba ulang sampai 6 kali; NVR Hikvision mengunci IP setelah
    beberapa kali login gagal, jadi password salah harus langsung berhenti.
    """

    def http_error_auth_reqed(self, auth_header, host, req, headers):
        if self.retried >= 1:
            self.reset_retry_count()
            raise urllib.error.HTTPError(req.full_url, 401, "digest auth failed", headers, None)
        return super().http_error_auth_reqed(auth_header, host, req, headers)

    def http_error_401(self, req, fp, code, msg, headers):
        # Hitungan percobaan direset per permintaan, juga kalau permintaan ulang
        # berakhir dengan error lain (mis. 404), supaya URL berikutnya tidak dianggap gagal login.
        try:
            return super().http_error_401(req, fp, code, msg, headers)
        finally:
            self.reset_retry_count()


def _opener(base, creds):
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, base, creds[0], creds[1])
    # Tanpa proxy: NVR dihubungi langsung dari server.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), OneShotDigest(mgr))


def parse_device(xml_text):
    """(serialNumber, model) dari /ISAPI/System/deviceInfo."""
    root = ET.fromstring(xml_text)
    return _text(root, "serialNumber")[:80], _text(root, "model")[:60]


# Serial Hikvision: <model><kode><YYYYMMDD><4 huruf><SN stiker 9 karakter><huruf penutup>,
# mis. DS-7608NI-K2/8P0820200101CCRRD94609125WCVU -> D94609125 (SN yang tertulis di stiker dan di CMS).
_SHORT_SN = re.compile(r"\d{8}[A-Z]{4}([A-Z]{1,2}\d{7,8})[A-Z]{2,5}$")


# Model NVR Hikvision: DS-7608NI-K2 -> 8 kanal, DS-7732NI -> 32, DS-7104NI -> 4, DS-9616NI -> 16.
# HiLook: NVR-108MH-C -> 8, NVR-216MH-C -> 16.
_MODEL_CH = (re.compile(r"^I?DS-[79]\d(\d{2})", re.I), re.compile(r"^NVR-\d(\d{2})", re.I))


def capacity_from_model(model):
    """Jumlah kanal maksimal NVR dari nama modelnya, atau None kalau tidak dikenali."""
    for rx in _MODEL_CH:
        m = rx.match((model or "").strip())
        if m:
            n = int(m.group(1))
            return n if n in dict(CHANNEL_CHOICES) else None
    return None


def short_serial(serial):
    """SN pendek (seperti di stiker) dari serial lengkap, atau "" kalau formatnya tidak dikenali."""
    m = _SHORT_SN.search((serial or "").strip().upper())
    if not m or len(m.group(1)) != 9:
        return ""
    return m.group(1)


# SN kamera Hikvision: <model><YYYYMMDD><4 huruf><SN stiker 9 karakter>[huruf penutup].
_CAM_SN = re.compile(r"\d{8}[A-Z]{4}([A-Z]{1,2}\d{7,8})[A-Z]{0,5}$")


def camera_short(serial):
    """SN kamera seperti di stiker, atau serial lengkap kalau formatnya tidak dikenali."""
    s = (serial or "").strip()
    m = _CAM_SN.search(s.upper())
    return m.group(1) if m and len(m.group(1)) == 9 else s


def same_nvr(stored_sn, serial):
    """True kalau SN di CMS menunjuk NVR yang sama dengan serial dari NVR."""
    a = re.sub(r"[^A-Z0-9]", "", (stored_sn or "").upper())
    b = re.sub(r"[^A-Z0-9]", "", (serial or "").upper())
    return bool(a) and bool(b) and (a == b or a in b)


def _get(opener, url):
    try:
        with opener.open(url, timeout=TIMEOUT) as r:
            return r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise AuthRejected() from e
        if e.code == 403:
            raise RuntimeError("Akun monitor tidak punya izin membaca status (403)") from e
        raise RuntimeError(f"NVR menjawab HTTP {e.code}") from e


def _get_info(opener, url):
    """GET info kamera; semua kegagalan dianggap 'tidak tersedia' (tidak memicu jeda login)."""
    try:
        with opener.open(url, timeout=TIMEOUT) as r:
            return parse_camera_info(r.read(200_000).decode("utf-8", "replace"))
    except (urllib.error.URLError, OSError, ET.ParseError, ValueError):
        return None


def read_camera_info(opener, base, channels, skip=(), path=""):
    """Isi serial/model/firmware kanal online lewat NVR. Mengembalikan alamat yang dipakai.

    path: alamat yang sudah diketahui berhasil untuk NVR ini, "" = coba semua,
    NO_INFO_PATH = lewati (tidak ada alamat yang berhasil).
    """
    if path == NO_INFO_PATH:
        return None
    todo = [c for c in channels if c.online and c.channel not in skip]
    for c in channels:
        if c.serial:  # sudah ada di jawaban status/daftar kanal
            c.info_read = True
    todo = [c for c in todo if not c.info_read]
    if not todo:
        return None
    paths = [path] if path else list(CAMERA_INFO_PATHS)
    for c in todo:
        for p in paths:
            info = _get_info(opener, base + p.format(ch=c.channel))
            if info:
                c.serial, c.model, c.firmware = info
                c.info_read = True
                paths = [p]  # kanal berikutnya cukup memakai alamat yang berhasil
                break
        else:
            if len(paths) > 1:
                return NO_INFO_PATH  # NVR ini tidak mendukung satu pun alamat
    return paths[0] if len(paths) == 1 else None


def poll_nvr(address, creds, skip_info=(), info_path=""):
    """Baca status kanal satu NVR. address = 'ip:port' (alamat publik).

    skip_info: kanal yang info kameranya masih baru (tidak perlu dibaca ulang).
    """
    base = f"http://{address}"
    opener = _opener(base, creds)
    try:
        channels = parse_status(_get(opener, base + STATUS_PATH))
        try:
            listed = parse_channels(_get(opener, base + NAMES_PATH))
        except Exception:  # nama kanal hanya pelengkap
            listed = {}
        for c in channels:
            d = listed.get(c.channel, {})
            c.name = d.get("name", "")
            if not c.serial and d.get("serial"):
                c.serial, c.model, c.firmware = d["serial"], d.get("model", ""), d.get("firmware", "")
        try:
            serial, model = parse_device(_get(opener, base + DEVICE_PATH))
        except Exception:  # SN hanya pelengkap; status kanal tetap disimpan
            serial, model = "", ""
        try:
            used = read_camera_info(opener, base, channels, skip_info, info_path)
        except Exception:  # info kamera hanya pelengkap
            used = None
        try:
            hik = hikconnect.read(opener, base)
        except Exception:  # status Hik-Connect hanya pelengkap
            hik = None
        return PollResult(ok=True, channels=channels, serial=serial, model=model, info_path=used, hik=hik)
    except AuthRejected:
        return PollResult(ok=False, error="Login akun monitor ditolak NVR", auth_rejected=True)
    except ET.ParseError:
        return PollResult(ok=False, error="Jawaban NVR bukan XML yang dikenali")
    except (urllib.error.URLError, OSError) as e:
        reason = getattr(e, "reason", e)
        return PollResult(ok=False, error=f"NVR tidak bisa dihubungi: {reason}"[:200])
    except RuntimeError as e:
        return PollResult(ok=False, error=str(e)[:200])


def save_result(site, result, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        poll, _ = ChannelPoll.objects.get_or_create(site=site, defaults={"checked_at": now})
        poll.checked_at, poll.ok, poll.error = now, result.ok, result.error
        poll.retry_after = now + AUTH_PAUSE if result.auth_rejected else None
        poll.save()
        track_outage(site, result, now)
        if not result.ok:
            return poll
        if result.serial:
            sync_serial(site, poll, result.serial, result.model, now)
        sync_capacity(site, result.model or poll.nvr_model, len(result.channels))
        if result.hik:
            hikconnect.save(site, result.hik[0], result.hik[1], now)
        if result.info_path is not None:
            ChannelPoll.objects.filter(pk=poll.pk).update(camera_info_path=result.info_path, camera_info_at=now)
        current = {c.channel: c for c in ChannelStatus.objects.filter(site=site)}
        seen = set()
        for c in result.channels:
            seen.add(c.channel)
            row = current.get(c.channel)
            detail = detail_text(c.detail)
            if row is None:
                row = ChannelStatus(site=site, channel=c.channel, since=now)
                if not c.online:
                    ChannelEvent.objects.create(site=site, channel=c.channel, name=c.name, detail=detail, started_at=now)
            elif row.online != c.online:
                row.since = now
                if c.online:
                    ChannelEvent.objects.filter(site=site, channel=c.channel, ended_at__isnull=True).update(ended_at=now)
                else:
                    ChannelEvent.objects.create(site=site, channel=c.channel, name=c.name, detail=detail,
                                                started_at=now, last_seen_at=row.checked_at)
            row.name, row.camera_ip, row.protocol = c.name, c.camera_ip[:60], c.protocol[:20]
            row.online, row.detail, row.checked_at = c.online, detail[:40], now
            if c.serial and c.info_read:
                sync_camera(site, row, c, now)
            row.save()
        # Kanal yang dihapus dari NVR: buang dan tutup riwayatnya.
        gone = [ch for ch in current if ch not in seen]
        if gone:
            ChannelEvent.objects.filter(site=site, channel__in=gone, ended_at__isnull=True).update(ended_at=now)
            ChannelStatus.objects.filter(site=site, channel__in=gone).delete()
    return poll


def track_outage(site, result, now):
    """Catat NVR offline (tidak bisa dihubungi) dan tutup lagi begitu NVR terbaca."""
    from .models import NvrOutage

    if result.ok:
        NvrOutage.objects.filter(site=site, ended_at__isnull=True).update(ended_at=now)
        return
    if not (result.error or "").startswith("NVR tidak bisa dihubungi"):
        return  # login ditolak, jawaban aneh: NVR masih hidup
    if NvrOutage.objects.filter(site=site, ended_at__isnull=True).exists():
        return
    seen = ChannelStatus.objects.filter(site=site).order_by("-checked_at").values_list("checked_at", flat=True).first()
    if seen is None:
        return  # belum pernah terbaca, tidak ada kamera yang bisa ditampilkan
    NvrOutage.objects.create(site=site, started_at=now, last_seen_at=seen)


def open_outage(site):
    from .models import NvrOutage

    return NvrOutage.objects.filter(site=site, ended_at__isnull=True).first()


def sync_serial(site, poll, serial, model, now):
    """Samakan SN NVR di CMS dengan yang dibaca dari NVR.

    - SN di CMS kosong: diisi otomatis.
    - SN berbeda: dicatat sebagai pergantian NVR, tapi baru setelah SN baru yang sama
      terbaca dua kali berturut-turut (menghindari salah baca sesaat).
    - Serial yang formatnya tidak dikenali hanya disimpan untuk ditampilkan, tidak mengubah SN.
    """
    from .models import NvrRecord
    from .services import record_audit, swap_nvr

    poll.nvr_serial, poll.nvr_model, poll.serial_at = serial, model, now
    short = short_serial(serial)
    if same_nvr(site.nvr_sn, serial) or not short:
        poll.pending_serial = ""
    elif not site.nvr_sn:
        site.nvr_sn = short
        site.save(update_fields=["nvr_sn", "updated_at"])
        rec = NvrRecord.objects.filter(site=site, removed_at__isnull=True).order_by("-installed_at").first()
        if rec and not rec.sn:
            rec.sn = short
            rec.save(update_fields=["sn"])
        record_audit(None, "nvr_sn", site, f"SN NVR {site} diisi otomatis dari NVR: {short}",
                     {"after": short, "serial": serial, "model": model})
        poll.pending_serial = ""
    elif poll.pending_serial != short:
        poll.pending_serial = short  # tunggu satu kali baca lagi
    else:
        swap_nvr(site, None, short, site.channel_capacity, site.camera_count, NvrRecord.REASON_AUTO,
                 f"Terdeteksi otomatis dari NVR{' (' + model + ')' if model else ''}")
        poll.pending_serial = ""
    poll.save(update_fields=["nvr_serial", "nvr_model", "serial_at", "pending_serial"])


def sync_capacity(site, model, used):
    """Isi kapasitas kanal dari model NVR dan jumlah kamera dari kanal yang terpakai di NVR.

    Contoh: NVR DS-7608NI dengan 6 kamera -> kapasitas 8 kanal, 6 kamera (2 kanal kosong).
    Kanal kosong tidak dihitung sebagai kamera mati. Setiap perubahan dicatat di audit log.
    """
    from .services import record_audit

    cap = capacity_from_model(model)
    if cap is not None and cap < used:
        cap = None  # model tidak cocok dengan isi NVR, jangan dipakai
    before = {"cap": site.channel_capacity, "cams": site.camera_count}
    fields, parts = [], []
    if cap and cap != site.channel_capacity:
        site.channel_capacity = cap
        fields.append("channel_capacity")
        parts.append(f"kapasitas {before['cap'] or '—'} → {cap} kanal (model {model})")
    limit = site.channel_capacity
    if used and used != site.camera_count and (limit is None or used <= limit):
        site.camera_count = used
        fields.append("camera_count")
        parts.append(f"kamera terpakai {before['cams'] if before['cams'] is not None else '—'} → {used}")
    if not fields:
        return False
    site.save(update_fields=fields + ["updated_at"])
    record_audit(None, "channel_auto", site, f"Data kanal {site} diperbarui otomatis dari NVR: {', '.join(parts)}",
                 {"before": before, "after": {"cap": site.channel_capacity, "cams": site.camera_count},
                  "model": model})
    return True


def sync_camera(site, row, c, now):
    """Simpan identitas kamera di satu kanal; catat Ganti kamera kalau SN berubah.

    SN baru baru dianggap pergantian setelah terbaca dua kali berturut-turut.
    Dipanggil sebelum row.save().
    """
    from .models import CameraRecord
    from .services import record_audit

    row.camera_info_at = now
    if not row.camera_serial or row.camera_serial == c.serial:
        first = not row.camera_serial
        row.camera_serial, row.camera_model, row.camera_firmware = c.serial, c.model, c.firmware
        row.pending_serial = ""
        if first and not CameraRecord.objects.filter(site=site, channel=c.channel, removed_at__isnull=True).exists():
            CameraRecord.objects.create(site=site, channel=c.channel, serial=c.serial, model=c.model, installed_at=now)
        return
    if row.pending_serial != c.serial:
        row.pending_serial = c.serial  # tunggu satu kali baca lagi
        return
    old = row.camera_serial
    CameraRecord.objects.filter(site=site, channel=c.channel, removed_at__isnull=True).update(removed_at=now)
    CameraRecord.objects.create(site=site, channel=c.channel, serial=c.serial, model=c.model,
                                previous_serial=old, installed_at=now, is_swap=True)
    row.camera_serial, row.camera_model, row.camera_firmware = c.serial, c.model, c.firmware
    row.pending_serial = ""
    record_audit(None, "camera_swap", site,
                 f"Ganti kamera {site} CH{c.channel}: {camera_short(old)} → {camera_short(c.serial)}"
                 f"{' (' + c.model + ')' if c.model else ''} · terdeteksi otomatis",
                 {"channel": c.channel, "before": old, "after": c.serial, "model": c.model})


def info_plan(site, now):
    """(kanal yang tidak perlu dibaca info kameranya, alamat info yang diingat) untuk satu site."""
    skip = set()
    for r in ChannelStatus.objects.filter(site=site):
        fresh = r.camera_info_at and now - r.camera_info_at < CAMERA_INFO_AGE
        if r.online and r.camera_serial and fresh and not r.pending_serial:
            skip.add(r.channel)
    p = getattr(site, "channel_poll", None)
    path = p.camera_info_path if p else ""
    if path == NO_INFO_PATH and (not p.camera_info_at or now - p.camera_info_at >= CAMERA_INFO_AGE):
        path = ""  # coba lagi sekali sehari, mungkin firmware NVR sudah diperbarui
    return skip, path


def pilot_sites():
    return Site.objects.filter(channel_check=True, is_active=True, closed_on__isnull=True).exclude(probe_target="")


def check_all(creds, poll=poll_nvr, workers=8):
    now = timezone.now()
    sites = []
    for site in pilot_sites().select_related("channel_poll"):
        p = getattr(site, "channel_poll", None)
        if p and p.retry_after and p.retry_after > now:
            continue
        sites.append(site)
    from . import nvr_login

    # Akun yang dicoba per site: akun monitor, atau akun sementara dari "Login ulang NVR".
    logins = {s.pk: nvr_login.plan(s, creds, now) for s in sites}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(sites) or 1))) as ex:
        plans = {s.pk: info_plan(s, now) for s in sites}
        results = list(ex.map(
            lambda s: nvr_login.poll_plan(s.probe_target, logins[s.pk], poll,
                                          skip_info=plans[s.pk][0], info_path=plans[s.pk][1]), sites))
    summary = []
    for site, (kind, res, tried) in zip(sites, results):
        res = nvr_login.settle(site, kind, res, tried, now)
        save_result(site, res)
        summary.append((site, res))
    return summary


def login_failed(poll):
    """True kalau pembacaan terakhir gagal karena login ditolak NVR (perlu Login ulang NVR)."""
    return bool(poll and not poll.ok and poll.retry_after is not None)


def site_summary(site, capacity=None, now=None):
    """Ringkasan untuk dashboard; None jika site bukan uji coba atau belum pernah dibaca.

    total = kamera terpakai (kanal yang diisi kamera di NVR), capacity = kanal maksimal NVR,
    empty = kanal kosong (tidak dihitung sebagai kamera mati).
    """
    from .models import NvrTempLogin

    if not site.channel_check:
        return None
    poll = ChannelPoll.objects.filter(site=site).first()
    if poll is None:
        return None
    temp = NvrTempLogin.objects.filter(site=site).values_list("username", flat=True).first()
    now = now or timezone.now()
    rows = list(site.channels.all())
    alias = aliases(site)
    up = sum(1 for r in rows if r.online)
    down = [r for r in rows if not r.online]
    cap = max(capacity or 0, len(rows))
    return {
        "ok": poll.ok,
        "error": poll.error,
        "login_failed": login_failed(poll),
        "temp_user": temp or "",
        "fresh": now - poll.checked_at <= FRESH_FOR,
        "checked_label": timezone.localtime(poll.checked_at).strftime("%H.%M"),
        "up": up,
        "total": len(rows),
        "capacity": cap if capacity else None,
        "empty": cap - len(rows) if capacity else 0,
        "down": [{"ch": r.channel, "name": alias.get(r.channel) or r.name, "detail": r.detail,
                  "since": r.since.isoformat(),
                  "since_label": timezone.localtime(r.since).strftime("%d-%m %H.%M")} for r in down],
    }


def camera_issue(chan):
    """{"down", "total", "text", "since"} jika ada kamera terpakai yang mati, selain itu None.

    chan = hasil site_summary. Hanya dari hasil baca yang berhasil dan masih baru.
    """
    if not chan or not chan["ok"] or not chan["fresh"] or not chan["down"]:
        return None
    n, total = len(chan["down"]), chan["total"]
    return {
        "down": n, "total": total,
        "text": f"{n} dari {total} kamera mati",
        "since": min(d["since"] for d in chan["down"]),
        "channels": ", ".join(f"CH{d['ch']}" + (f" {d['name']}" if d["name"] else "") for d in chan["down"]),
    }


def aliases(site):
    return dict(ChannelAlias.objects.filter(site=site).values_list("channel", "name"))


def channel_numbers(site):
    """Nomor kanal yang bisa diberi nama: yang terbaca dari NVR, plus kapasitas kanal di CMS."""
    nums = set(site.channels.values_list("channel", flat=True))
    nums |= set(range(1, (site.channel_capacity or 0) + 1))
    nums |= set(ChannelAlias.objects.filter(site=site).values_list("channel", flat=True))
    return sorted(nums)


def save_aliases(site, user, names):
    """names: {channel: teks}. Teks kosong = hapus nama CMS (kembali ke nama dari NVR).

    Hanya menyimpan di CMS. Mengembalikan daftar perubahan untuk audit log.
    """
    from .services import record_audit

    current = aliases(site)
    changes = {}
    for ch, raw in names.items():
        new = " ".join((raw or "").split())[:40]
        old = current.get(ch, "")
        if new == old:
            continue
        changes[f"CH{ch}"] = [old, new]
        if new:
            ChannelAlias.objects.update_or_create(site=site, channel=ch, defaults={"name": new})
        else:
            ChannelAlias.objects.filter(site=site, channel=ch).delete()
    if changes:
        desc = ", ".join(f"{k} {v[1] or '(nama NVR)'}" for k, v in changes.items())
        record_audit(user, "channel", site, f"Nama kanal {site}: {desc}", changes)
    return changes


# --- Foto cuplikan (snapshot) per kanal ------------------------------------------
# Diambil hanya saat halaman detail dibuka, lewat server (bukan langsung dari browser),
# disimpan sebentar di cache memori lalu dibuang. Tidak ada foto yang disimpan permanen.

SNAP_TTL = 15          # detik; permintaan berulang dalam rentang ini memakai foto yang sama
LIVE_TTL = 0.15        # mode live lewat port web: 2 permintaan bergantian, sekitar 4-5 foto per detik
SNAP_MAX = 3_000_000   # batas ukuran foto


class SnapshotError(Exception):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


def _snap_paths(channel, hd=False):
    # Sub-stream (x02) lebih kecil dan ringan untuk internet outlet; main stream (x01) sebagai cadangan.
    # hd=True (foto diperbesar): main stream dulu supaya gambarnya tajam.
    sub, main = f"/ISAPI/Streaming/channels/{channel}02/picture", f"/ISAPI/Streaming/channels/{channel}01/picture"
    return [main, sub] if hd else [sub, main]


def fetch_snapshot(address, channel, creds, hd=False):
    base = f"http://{address}"
    opener = _opener(base, creds)
    last = None
    for path in _snap_paths(channel, hd):
        try:
            with opener.open(base + path, timeout=TIMEOUT) as r:
                data = r.read(SNAP_MAX + 1)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise SnapshotError("Login akun monitor ditolak NVR", 401) from e
            if e.code == 403:
                raise SnapshotError("Akun monitor belum punya izin Live View", 403) from e
            last = SnapshotError(f"NVR menjawab HTTP {e.code}")
            continue
        except (urllib.error.URLError, OSError) as e:
            raise SnapshotError("NVR tidak bisa dihubungi") from e
        if len(data) > SNAP_MAX:
            raise SnapshotError("Foto terlalu besar")
        if not data.startswith(b"\xff\xd8"):
            last = SnapshotError("Jawaban NVR bukan foto JPEG")
            continue
        return data
    raise last or SnapshotError("Foto tidak tersedia")


def snapshot(site, channel, creds, fetch=fetch_snapshot, hd=False, live=False):
    """Foto JPEG satu kanal, dengan cache singkat dan jeda setelah login ditolak.

    Jeda login memakai ChannelPoll.retry_after yang sama dengan cek_kanal, jadi
    berlaku untuk semua worker web dan timer sekaligus (IP server tidak dikunci NVR).
    """
    from django.core.cache import cache

    now = timezone.now()
    poll = ChannelPoll.objects.filter(site=site).first()
    if poll and poll.retry_after and poll.retry_after > now:
        raise SnapshotError("Login akun monitor ditolak NVR, dicoba lagi nanti", 401)
    hd = hd and not live
    key = f"snap:{site.pk}:{channel}{':hd' if hd else ''}{':live' if live else ''}"
    data = cache.get(key)
    if data is not None:
        return data
    try:
        data = fetch(site.probe_target, channel, creds, hd=hd) if hd else fetch(site.probe_target, channel, creds)
    except SnapshotError as e:
        if e.status == 401:
            if poll:
                ChannelPoll.objects.filter(pk=poll.pk).update(retry_after=now + AUTH_PAUSE)
            else:
                ChannelPoll.objects.create(site=site, checked_at=now, ok=False,
                                           error=str(e)[:200], retry_after=now + AUTH_PAUSE)
        raise
    cache.set(key, data, LIVE_TTL if live else SNAP_TTL)
    return data
