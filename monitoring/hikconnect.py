"""
Status Hik-Connect (Akses Platform) tiap NVR, baca-saja.

Dibaca oleh cek_kanal (tiap 5 menit) pada koneksi yang sama dengan status kamera:
  GET /ISAPI/System/Network/EZVIZ -> enabled, registerStatus, alamat server

Sama dengan menu web NVR Konfigurasi > Jaringan > Pengaturan Lanjut > Akses Platform
("Status Registrasi: Online/Offline"). Tidak ada pengaturan NVR yang diubah, dan kode
verifikasi Hik-Connect di jawaban NVR diabaikan (tidak disimpan, tidak ditampilkan).
"""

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
