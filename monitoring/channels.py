"""
Uji coba status kamera per kanal dari NVR Hikvision (ISAPI, baca-saja).

Server memanggil dua alamat di tiap NVR lewat IP publik:port (alamat probe):
  GET /ISAPI/ContentMgmt/InputProxy/channels/status  -> online/offline tiap kanal IP
  GET /ISAPI/ContentMgmt/InputProxy/channels         -> nama kanal

Login memakai akun lihat-saja di NVR (NVR_MONITOR_USER / NVR_MONITOR_PASSWORD) yang
dibaca dari /etc/outlet23/nvr-monitor.env oleh layanan outlet23-kanal saja.
Password tidak pernah disimpan di database dan tidak ditampilkan di website.
Tidak ada perintah yang mengubah pengaturan NVR.
"""

import os
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import ChannelEvent, ChannelPoll, ChannelStatus, Site

STATUS_PATH = "/ISAPI/ContentMgmt/InputProxy/channels/status"
NAMES_PATH = "/ISAPI/ContentMgmt/InputProxy/channels"
TIMEOUT = 10
AUTH_PAUSE = timedelta(minutes=60)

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


@dataclass
class PollResult:
    ok: bool
    channels: list = field(default_factory=list)
    error: str = ""
    auth_rejected: bool = False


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
        ))
    return sorted(out, key=lambda c: c.channel)


def parse_names(xml_text):
    root = ET.fromstring(xml_text)
    names = {}
    for node in root.iter():
        if _local(node.tag) != "InputProxyChannel":
            continue
        try:
            names[int(_text(node, "id"))] = _text(node, "name")[:80]
        except ValueError:
            continue
    return names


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


def _opener(base, creds):
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, base, creds[0], creds[1])
    # Tanpa proxy: NVR dihubungi langsung dari server.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), OneShotDigest(mgr))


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


def poll_nvr(address, creds):
    """Baca status kanal satu NVR. address = 'ip:port' (alamat probe)."""
    base = f"http://{address}"
    opener = _opener(base, creds)
    try:
        channels = parse_status(_get(opener, base + STATUS_PATH))
        try:
            names = parse_names(_get(opener, base + NAMES_PATH))
        except Exception:  # nama kanal hanya pelengkap
            names = {}
        for c in channels:
            c.name = names.get(c.channel, "")
        return PollResult(ok=True, channels=channels)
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
        if not result.ok:
            return poll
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
                    ChannelEvent.objects.create(site=site, channel=c.channel, name=c.name, detail=detail, started_at=now)
            row.name, row.camera_ip, row.protocol = c.name, c.camera_ip[:60], c.protocol[:20]
            row.online, row.detail, row.checked_at = c.online, detail[:40], now
            row.save()
        # Kanal yang dihapus dari NVR: buang dan tutup riwayatnya.
        gone = [ch for ch in current if ch not in seen]
        if gone:
            ChannelEvent.objects.filter(site=site, channel__in=gone, ended_at__isnull=True).update(ended_at=now)
            ChannelStatus.objects.filter(site=site, channel__in=gone).delete()
    return poll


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
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(sites) or 1))) as ex:
        results = list(ex.map(lambda s: poll(s.probe_target, creds), sites))
    summary = []
    for site, res in zip(sites, results):
        save_result(site, res)
        summary.append((site, res))
    return summary


def site_summary(site, capacity=None):
    """Ringkasan untuk dashboard; None jika site bukan uji coba atau belum pernah dibaca."""
    if not site.channel_check:
        return None
    poll = ChannelPoll.objects.filter(site=site).first()
    if poll is None:
        return None
    rows = list(site.channels.all())
    up = sum(1 for r in rows if r.online)
    down = [r for r in rows if not r.online]
    return {
        "ok": poll.ok,
        "error": poll.error,
        "checked_label": timezone.localtime(poll.checked_at).strftime("%H.%M"),
        "up": up,
        "total": len(rows),
        "empty": max(0, (capacity or 0) - len(rows)),
        "down": [{"ch": r.channel, "name": r.name, "detail": r.detail,
                  "since_label": timezone.localtime(r.since).strftime("%d-%m %H.%M")} for r in down],
    }
