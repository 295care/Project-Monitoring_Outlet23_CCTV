"""
Uji coba live view: video kamera diteruskan lewat relay go2rtc di server.

Dua mode (Site.live_port):
  0      -> lewat port web NVR yang sudah ada: foto sub-stream diperbarui ~1 detik (tanpa ubah router).
  >0     -> video asli lewat relay go2rtc: port publik yang diteruskan router ke RTSP 554 NVR,
            atau (live_sdk) port SDK Hikvision/iVMS 8000+router lewat penghubung deploy/hik_bridge.py.
  kosong -> tidak ada live.

Alur video asli: browser -> nginx (/live/ws, dicek dulu ke Django lewat auth_request) -> go2rtc
(hanya mendengar di 127.0.0.1) -> RTSP sub-stream NVR lewat port publik site.live_port.
Password akun monitor hanya ada di file konfigurasi go2rtc di server (/etc/outlet23,
dibuat oleh sudo outlet23-live), tidak pernah dikirim ke browser.
"""

import json
import re
from urllib.parse import quote

from .models import ChannelStatus, Site

GO2RTC_LISTEN = "127.0.0.1:1984"
GO2RTC_RTSP = "127.0.0.1:8554"   # hanya lokal, tujuan keluaran penghubung SDK
BRIDGE = "/usr/bin/python3 /srv/outlet23/deploy/hik_bridge.py"
SDK_BASE_PORT = 8000
RTSP_BASE_PORT = 5540   # port RTSP publik di router ISP = 5540 + nomor router (ke NVR:554)
MAX_CHANNEL = 64
_NAME = re.compile(r"^s(\d{1,6})c(\d{1,2})$")


def stream_name(site, channel):
    return f"s{site.pk}c{channel}"


def parse_stream(name):
    m = _NAME.match(name or "")
    if not m:
        return None
    pk, ch = int(m.group(1)), int(m.group(2))
    return (pk, ch) if 1 <= ch <= MAX_CHANNEL else None


WEB = 0


def live_sites():
    return (Site.objects.filter(is_active=True, closed_on__isnull=True, live_port__isnull=False)
            .exclude(probe_target="").order_by("router_number"))


def video_sites():
    """Outlet dengan video asli lewat relay (bukan mode port web)."""
    return live_sites().filter(live_port__gt=0)


def mode_label(site):
    if site.live_port is None:
        return "tidak ada"
    if site.live_port == WEB:
        return "lewat port web (foto ~1 detik)"
    return f"video lewat port iVMS {site.live_port}" if site.live_sdk else f"video RTSP, port {site.live_port}"


def public_host(site):
    return site.probe_target.rsplit(":", 1)[0].strip()


def site_channels(site):
    nums = set(ChannelStatus.objects.filter(site=site).values_list("channel", flat=True))
    nums |= set(range(1, (site.channel_capacity or 0) + 1))
    return sorted(n for n in nums if 1 <= n <= MAX_CHANNEL)


RELAY_MIN_CHANNELS = 16


def relay_channels(site):
    """Kanal yang didaftarkan di relay: minimal 1-16 untuk tiap site.

    Relay hanya membuka kamera saat ditonton, jadi kanal ekstra tidak membebani apa pun. Dengan begitu
    kanal baru (mis. setelah ganti NVR 4 kanal ke 8 kanal) langsung bisa diputar tanpa membuat ulang
    konfigurasi relay. Siapa yang boleh menonton tetap dibatasi allowed() per kanal yang dikenal.
    """
    known = site_channels(site)
    top = max([RELAY_MIN_CHANNELS] + known)
    return list(range(1, min(top, MAX_CHANNEL) + 1))


def rtsp_url(site, channel, creds):
    user, pw = quote(creds[0], safe=""), quote(creds[1], safe="")
    # Sub-stream (x02): ringan untuk upload internet outlet.
    return f"rtsp://{user}:{pw}@{public_host(site)}:{site.live_port}/Streaming/Channels/{channel}02"


def sdk_source(site, channel):
    """Sumber go2rtc untuk mode SDK. Password tidak ditulis: penghubung membacanya dari env layanan."""
    return (f"exec:{BRIDGE} --host {public_host(site)} --port {site.live_port} "
            f"--channel {channel} --output {{output}}")


def build_config(creds):
    """Isi go2rtc.yaml. String ditulis sebagai JSON (YAML menerimanya) supaya aman dari karakter khusus."""
    lines = [
        "# Dibuat otomatis oleh: sudo outlet23-live. Jangan diedit manual.",
        "api:",
        f"  listen: {json.dumps(GO2RTC_LISTEN)}",
        "  allow_paths: [\"/api/ws\"]",
        "rtsp:",
        f"  listen: {json.dumps(GO2RTC_RTSP)}",
        "webrtc:",
        "  listen: \"\"",
        "srtp:",
        "  listen: \"\"",
        "log:",
        "  level: warn",
        "  exec: debug",  # pesan penghubung SDK masuk ke journalctl -u outlet23-live
        "streams:",
    ]
    count = 0
    for site in video_sites():
        for ch in relay_channels(site):
            src = sdk_source(site, ch) if site.live_sdk else rtsp_url(site, ch, creds)
            lines.append(f"  {stream_name(site, ch)}: {json.dumps(src)}")
            count += 1
    if not count:
        lines[-1] = "streams: {}"
    return "\n".join(lines) + "\n", count


def allowed(user, name):
    """True kalau akun boleh membuka stream ini (dipakai nginx auth_request)."""
    from .roles import is_viewer

    if not user.is_authenticated or not is_viewer(user):
        return False
    parsed = parse_stream(name)
    if not parsed:
        return False
    pk, ch = parsed
    site = video_sites().filter(pk=pk).first()
    return site is not None and ch in site_channels(site)


def probe_web(site, creds, channel=1):
    """Uji (baca-saja) apakah NVR bisa mengirim video lewat port web yang sudah ada.

    Mengembalikan baris hasil untuk ditampilkan. Berhenti di percobaan pertama yang
    ditolak login (401) supaya IP server tidak dikunci NVR.
    """
    import time
    import urllib.error
    import urllib.request

    from .channels import _opener, fetch_snapshot

    base = f"http://{site.probe_target}"
    opener = _opener(base, creds)
    out = []
    checks = [
        ("Video MJPEG lewat web (httpPreview)", f"/ISAPI/Streaming/channels/{channel}02/httpPreview", {}),
        ("RTSP lewat HTTP (tunnel)", f"/Streaming/Channels/{channel}02",
         {"Accept": "application/x-rtsp-tunnelled", "x-sessioncookie": "outlet23uji", "Pragma": "no-cache"}),
    ]
    for label, path, headers in checks:
        req = urllib.request.Request(base + path, headers=headers)
        try:
            with opener.open(req, timeout=6) as r:
                ctype = r.headers.get("Content-Type", "")
                r.read(512)
                ok = "multipart" in ctype or "rtsp" in ctype or "video" in ctype
                out.append(f"{label}: {'BISA' if ok else 'tidak'} (HTTP {r.status}, {ctype or 'tanpa jenis'})")
        except urllib.error.HTTPError as e:
            out.append(f"{label}: tidak (HTTP {e.code})")
            if e.code == 401:
                out.append("Login ditolak, uji dihentikan.")
                return out
        except Exception as e:  # waktu habis, koneksi putus
            out.append(f"{label}: tidak ({type(e).__name__})")
    # Port SDK Hikvision (dipakai iVMS): 8000 + nomor router. Hanya cek koneksi TCP, tanpa login.
    import socket
    sdk = 8000 + site.router_number
    try:
        with socket.create_connection((public_host(site), sdk), timeout=5):
            out.append(f"Port SDK iVMS {public_host(site)}:{sdk}: terbuka")
    except OSError as e:
        out.append(f"Port SDK iVMS {public_host(site)}:{sdk}: tidak terbuka ({type(e).__name__})")
    times, size = [], 0
    for _ in range(5):
        t0 = time.monotonic()
        try:
            size = len(fetch_snapshot(site.probe_target, channel, creds))
        except Exception as e:
            out.append(f"Foto cepat: gagal ({e})")
            return out
        times.append(time.monotonic() - t0)
    avg = sum(times) / len(times)
    out.append(f"Foto cepat (mode lewat port web): rata-rata {avg:.1f} dtk per foto, {size // 1024} KB"
               f" -> sekitar {min(2 / avg, 5):.1f} foto per detik")
    return out
