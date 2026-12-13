"""
Uji coba live view: video kamera diteruskan lewat relay go2rtc di server.

Alur: browser -> nginx (/live/ws, dicek dulu ke Django lewat auth_request) -> go2rtc
(hanya mendengar di 127.0.0.1) -> RTSP sub-stream NVR lewat port publik site.live_port.
Password akun monitor hanya ada di file konfigurasi go2rtc di server (/etc/outlet23,
dibuat oleh sudo outlet23-live), tidak pernah dikirim ke browser.
"""

import json
import re
from urllib.parse import quote

from .models import ChannelStatus, Site

GO2RTC_LISTEN = "127.0.0.1:1984"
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


def live_sites():
    return (Site.objects.filter(is_active=True, closed_on__isnull=True, live_port__isnull=False)
            .exclude(probe_target="").order_by("router_number"))


def public_host(site):
    return site.probe_target.rsplit(":", 1)[0].strip()


def site_channels(site):
    nums = set(ChannelStatus.objects.filter(site=site).values_list("channel", flat=True))
    nums |= set(range(1, (site.channel_capacity or 0) + 1))
    return sorted(n for n in nums if 1 <= n <= MAX_CHANNEL)


def rtsp_url(site, channel, creds):
    user, pw = quote(creds[0], safe=""), quote(creds[1], safe="")
    # Sub-stream (x02): ringan untuk upload internet outlet.
    return f"rtsp://{user}:{pw}@{public_host(site)}:{site.live_port}/Streaming/Channels/{channel}02"


def build_config(creds):
    """Isi go2rtc.yaml. String ditulis sebagai JSON (YAML menerimanya) supaya aman dari karakter khusus."""
    lines = [
        "# Dibuat otomatis oleh: sudo outlet23-live. Jangan diedit manual.",
        "api:",
        f"  listen: {json.dumps(GO2RTC_LISTEN)}",
        "  allow_paths: [\"/api/ws\"]",
        "rtsp:",
        "  listen: \"\"",
        "webrtc:",
        "  listen: \"\"",
        "srtp:",
        "  listen: \"\"",
        "log:",
        "  level: warn",
        "streams:",
    ]
    count = 0
    for site in live_sites():
        for ch in site_channels(site):
            lines.append(f"  {stream_name(site, ch)}: {json.dumps(rtsp_url(site, ch, creds))}")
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
    site = live_sites().filter(pk=pk).first()
    return site is not None and ch in site_channels(site)
