"""
Gambar terakhir dan rekaman 30 detik terakhir sebelum kamera mati (baca-saja ke NVR).

1. Gambar terakhir: setiap cek_kanal (tiap 5 menit) server mengambil foto sub-stream kanal yang
   hidup kalau foto tersimpannya sudah lebih dari SNAP_EVERY. Hanya satu foto per kanal disimpan
   (ditimpa yang terbaru), sekitar 20-80 KB per kamera per 10 menit. Saat kamera mati, foto ini
   tampil di kartu kanal beserta jamnya supaya teknisi tahu titik mana yang mati.

2. Rekaman 30 detik terakhir: hanya saat tombol "Putar 30 detik terakhir" diklik. Server mencari
   rekaman kanal itu di HDD NVR (POST /ISAPI/ContentMgmt/search) di sekitar waktu kamera putus,
   mengunduh 30 detik terakhirnya (GET /ISAPI/ContentMgmt/download), lalu mengubahnya jadi MP4
   kecil (ffmpeg, H.264 480p) yang bisa diputar semua browser. Hasilnya disimpan supaya klik
   berikutnya tidak mengunduh ulang; dibuang setelah CLIP_KEEP.

Tidak ada perintah yang mengubah pengaturan NVR.
"""

import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as dt_timezone
from pathlib import Path
from xml.sax.saxutils import escape

from django.utils import timezone

from . import channels
from .models import ChannelClip, ChannelPoll, ChannelSnapshot, ChannelStatus

SNAP_EVERY = timedelta(minutes=10)
# Foto yang diambil saat halaman detail dibuka juga disimpan, paling sering sekali per menit.
SNAP_SAVE_GAP = timedelta(minutes=1)

CLIP_SECONDS = 30
CLIP_MAX = 40_000_000          # batas unduhan dari NVR (main stream 30 detik biasanya 2-10 MB)
CLIP_DEADLINE = 35             # detik; unduhan dari NVR (gunicorn/nginx memutus di 60 detik)
FFMPEG_TIMEOUT = 20
CLIP_KEEP = timedelta(days=30)
# Tombol rekaman sebelum NVR offline masih tampil sekian lama setelah NVR online lagi.
OUTAGE_SHOW = timedelta(days=3)
# Kalau waktu kamera terakhir hidup tidak diketahui, cari rekaman sejauh ini sebelum kamera tercatat mati.
SEARCH_BACK = timedelta(minutes=10)

SEARCH_PATH = "/ISAPI/ContentMgmt/search"
DOWNLOAD_PATH = "/ISAPI/ContentMgmt/download"
TIME_PATH = "/ISAPI/System/time"


class ClipError(Exception):
    """Pesan untuk teknisi. keep=True: hasilnya tidak akan berubah kalau dicoba lagi (mis. rekaman sudah tertimpa)."""

    def __init__(self, message, status=502, keep=False):
        super().__init__(message)
        self.status = status
        self.keep = keep


# --- Gambar terakhir ---------------------------------------------------------------

def store(site, channel, data, now=None):
    now = now or timezone.now()
    ChannelSnapshot.objects.update_or_create(site=site, channel=channel, defaults={"image": data, "taken_at": now})


def store_from_view(site, channel, data, now=None):
    """Simpan foto yang baru saja diambil untuk halaman detail (gratis, sudah diunduh)."""
    now = now or timezone.now()
    if not ChannelStatus.objects.filter(site=site, channel=channel, online=True).exists():
        return False  # jangan menimpa gambar terakhir dengan layar "No video" dari NVR
    if ChannelSnapshot.objects.filter(site=site, channel=channel, taken_at__gt=now - SNAP_SAVE_GAP).exists():
        return False
    store(site, channel, data, now)
    return True


def due_channels(site, now):
    """Kanal hidup yang fotonya belum ada atau sudah lebih lama dari SNAP_EVERY."""
    taken = dict(ChannelSnapshot.objects.filter(site=site).values_list("channel", "taken_at"))
    return [ch for ch in ChannelStatus.objects.filter(site=site, online=True).values_list("channel", flat=True)
            if ch not in taken or now - taken[ch] >= SNAP_EVERY - timedelta(seconds=30)]


def _grab(site, chans, creds, fetch):
    """Ambil foto kanal satu NVR satu per satu. Berhenti kalau login ditolak (supaya IP server tidak dikunci)."""
    out, rejected = [], False
    for ch in chans:
        try:
            out.append((ch, fetch(site.probe_target, ch, creds)))
        except channels.SnapshotError as e:
            if e.status == 401:
                rejected = True
                break
            if "tidak bisa dihubungi" in str(e):
                break
    return out, rejected


def capture_all(creds, fetch=channels.fetch_snapshot, now=None, workers=6):
    """Dipanggil cek_kanal setelah status kanal dibaca. Mengembalikan jumlah foto yang disimpan."""
    from . import nvr_login

    now = now or timezone.now()
    jobs = []
    for site in channels.pilot_sites().select_related("channel_poll"):
        p = getattr(site, "channel_poll", None)
        if not p or not p.ok or now - p.checked_at > channels.FRESH_FOR:
            continue
        if p.retry_after and p.retry_after > now:
            continue
        chans = due_channels(site, now)
        if chans:
            jobs.append((site, chans, nvr_login.creds_for(site, creds)))
    if not jobs:
        return 0
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(jobs)))) as ex:
        results = list(ex.map(lambda j: _grab(j[0], j[1], j[2], fetch), jobs))
    saved = 0
    for (site, _, _), (got, rejected) in zip(jobs, results):
        for ch, data in got:
            store(site, ch, data, now)
            saved += 1
        if rejected:
            ChannelPoll.objects.filter(site=site).update(retry_after=now + channels.AUTH_PAUSE)
    return saved


def last_snapshots(site):
    """{kanal: taken_at} foto terakhir yang tersimpan (tanpa isi fotonya)."""
    return dict(ChannelSnapshot.objects.filter(site=site).values_list("channel", "taken_at"))


# --- Rekaman 30 detik terakhir ---------------------------------------------------------

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child_text(node, name):
    for n in node.iter():
        if _local(n.tag) == name:
            return (n.text or "").strip()
    return ""


def device_offset(opener, base, now=None):
    """Selisih jam NVR terhadap UTC (zona waktu + jam NVR yang melenceng), dari /ISAPI/System/time.

    Kalau tidak terbaca, dianggap WIB (UTC+7) tanpa selisih jam.
    """
    now = now or timezone.now()
    try:
        with opener.open(base + TIME_PATH, timeout=channels.TIMEOUT) as r:
            local = _child_text(ET.fromstring(r.read(50_000)), "localTime")
        dev = datetime.strptime(local[:19], "%Y-%m-%dT%H:%M:%S")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise ClipError("Login akun monitor ditolak NVR", 401) from e
        return timedelta(hours=7)
    except (urllib.error.URLError, OSError) as e:
        raise ClipError("NVR tidak bisa dihubungi") from e
    except (ET.ParseError, ValueError):
        return timedelta(hours=7)
    secs = (dev - now.astimezone(dt_timezone.utc).replace(tzinfo=None)).total_seconds()
    # Jam NVR hanya sampai detik dan ada jeda jaringan: selisih beberapa detik dari zona waktu dibulatkan.
    whole = round(secs / 60) * 60
    return timedelta(seconds=whole if abs(secs - whole) <= 5 else round(secs))


def _iso(t, offset):
    """Waktu untuk permintaan search: jam NVR, ditulis dengan akhiran Z seperti yang diminta Hikvision."""
    return (t.astimezone(dt_timezone.utc).replace(tzinfo=None) + offset).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compact(t, offset):
    """Waktu di playbackURI: 20261213T135530Z (jam NVR)."""
    return (t.astimezone(dt_timezone.utc).replace(tzinfo=None) + offset).strftime("%Y%m%dT%H%M%SZ")


def parse_time(text, offset):
    """Waktu dari jawaban NVR -> UTC. Tanpa zona (atau akhiran Z) = jam NVR, dikurangi offset."""
    text = (text or "").strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", text)
    if not m:
        raise ValueError(text)
    naive = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    tz = m.group(2)
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        hh, mm = int(tz[1:3]), int(tz[-2:])
        return (naive - sign * timedelta(hours=hh, minutes=mm)).replace(tzinfo=dt_timezone.utc)
    return (naive - offset).replace(tzinfo=dt_timezone.utc)


def search_body(track, start, end, offset):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<CMSearchDescription version="1.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
        f"<searchID>{uuid.uuid4()}</searchID>"
        f"<trackList><trackID>{track}</trackID></trackList>"
        f"<timeSpanList><timeSpan><startTime>{_iso(start, offset)}</startTime>"
        f"<endTime>{_iso(end, offset)}</endTime></timeSpan></timeSpanList>"
        "<maxResults>50</maxResults><searchResultPostion>0</searchResultPostion>"
        "<metadataList><metadataDescriptor>//recordType.meta.std-cgi.com</metadataDescriptor></metadataList>"
        "</CMSearchDescription>"
    ).encode()


def parse_search(xml_bytes, offset):
    """[(mulai UTC, selesai UTC, playbackURI)] dari jawaban search."""
    root = ET.fromstring(xml_bytes)
    out = []
    for item in root.iter():
        if _local(item.tag) != "searchMatchItem":
            continue
        uri = _child_text(item, "playbackURI")
        try:
            start = parse_time(_child_text(item, "startTime"), offset)
            end = parse_time(_child_text(item, "endTime"), offset)
        except ValueError:
            continue
        if uri and end > start:
            out.append((start, end, uri))
    return sorted(out)


def _request(opener, url, body, method, deadline=None):
    req = urllib.request.Request(url, data=body, method=method, headers={"Content-Type": "application/xml"})
    try:
        return opener.open(req, timeout=channels.TIMEOUT if deadline is None else deadline)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise ClipError("Login akun monitor ditolak NVR", 401) from e
        if e.code == 403:
            raise ClipError("Akun monitor belum punya izin Playback di NVR ini. Beri izin Playback "
                            "untuk akun monitor di NVR (Konfigurasi → Pengguna).", 403, keep=True) from e
        raise ClipError(f"NVR menjawab HTTP {e.code}") from e
    except (urllib.error.URLError, OSError) as e:
        raise ClipError("NVR tidak bisa dihubungi") from e


def choose_clip(segments, window_end, seconds=CLIP_SECONDS):
    """(mulai, selesai, uri) 30 detik terakhir rekaman sebelum window_end, atau None.

    Rekaman berhenti saat kamera putus, jadi akhir segmen terakhir = saat kamera mati.
    """
    usable = [(s, min(e, window_end), u) for s, e, u in segments if s < window_end]
    if not usable:
        return None
    start, end, uri = max(usable, key=lambda x: x[1])
    return max(start, end - timedelta(seconds=seconds)), end, uri


def find_clip(opener, base, channel, since, until, now=None):
    """Cari rekaman kanal di HDD NVR antara since dan until. Mengembalikan (mulai, selesai, uri, offset)."""
    # Hikvision membaca waktu search sebagai jam NVR (walau berakhiran Z), jadi dikirim dalam jam NVR.
    offset = device_offset(opener, base, now)
    found = []
    for track in (channel * 100 + 1, channel * 100 + 2):   # main stream, lalu sub-stream
        with _request(opener, base + SEARCH_PATH, search_body(track, since, until, offset), "POST") as r:
            raw = r.read(2_000_000)
        try:
            found = parse_search(raw, offset)
        except ET.ParseError as e:
            raise ClipError("Jawaban pencarian rekaman NVR tidak dikenali") from e
        if found:
            break
    pick = choose_clip([f for f in found if f[1] > since], until)
    if pick:
        return pick + (offset,)
    raise ClipError("Rekaman sebelum kamera mati tidak ditemukan di NVR. Mungkin sudah tertimpa "
                    "rekaman baru (HDD penuh) atau kanal ini tidak diatur merekam terus.", 404, keep=True)


def playback_uri(uri, start, end, offset):
    """Ganti starttime/endtime di playbackURI dengan rentang 30 detik yang diminta."""
    for key, t in (("starttime", start), ("endtime", end)):
        val = _compact(t, offset)
        if re.search(rf"{key}=[^&]*", uri, re.I):
            uri = re.sub(rf"({key}=)[^&]*", lambda m: m.group(1) + val, uri, count=1, flags=re.I)
        else:
            uri += ("&" if "?" in uri else "?") + f"{key}={val}"
    return uri


def download(opener, base, uri, limit=CLIP_MAX, deadline=CLIP_DEADLINE):
    body = ('<?xml version="1.0" encoding="UTF-8"?><downloadRequest version="1.0" '
            'xmlns="http://www.isapi.org/ver20/XMLSchema">'
            f"<playbackURI>{escape(uri)}</playbackURI></downloadRequest>").encode()
    stop = time.monotonic() + deadline
    chunks, size = [], 0
    with _request(opener, base + DOWNLOAD_PATH, body, "GET", deadline=channels.TIMEOUT * 2) as r:
        while True:
            if time.monotonic() > stop:
                if size:
                    break  # internet outlet lambat: pakai bagian yang sudah terunduh
                raise ClipError("Unduhan rekaman dari NVR terlalu lambat, coba lagi nanti")
            try:
                part = r.read(256_000)
            except (OSError, urllib.error.URLError) as e:
                if size:
                    break
                raise ClipError("Unduhan rekaman dari NVR terputus") from e
            if not part:
                break
            chunks.append(part)
            size += len(part)
            if size > limit:
                break  # cukup untuk 30 detik; NVR yang mengabaikan rentang waktu mengirim file utuh
    data = b"".join(chunks)
    if len(data) < 1000 or data.lstrip()[:1] == b"<":
        raise ClipError("NVR tidak mengirim rekaman")
    return data


def to_mp4(data, seconds=CLIP_SECONDS, ffmpeg=None):
    """Rekaman NVR (MPEG-PS H.264/H.265) -> MP4 H.264 480p tanpa suara, bisa diputar semua browser."""
    ffmpeg = ffmpeg or shutil.which("ffmpeg")
    if not ffmpeg:
        raise ClipError("ffmpeg belum terpasang di server (sudo apt install ffmpeg)", 503, keep=True)
    if data[:4] == b"IMKH":   # header file Hikvision 40 byte
        data = data[40:]
    with tempfile.TemporaryDirectory(prefix="klip-") as tmp:
        src, dst = Path(tmp) / "in.ps", Path(tmp) / "out.mp4"
        src.write_bytes(data)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-t", str(seconds + 1),
               "-an", "-vf", "scale=-2:480", "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)]
        try:
            subprocess.run(cmd, capture_output=True, timeout=FFMPEG_TIMEOUT, check=True)
        except subprocess.TimeoutExpired as e:
            raise ClipError("Mengubah rekaman terlalu lama") from e
        except subprocess.CalledProcessError as e:
            raise ClipError("Rekaman dari NVR tidak bisa dibaca") from e
        out = dst.read_bytes() if dst.exists() else b""
    if len(out) < 1000:
        raise ClipError("Rekaman dari NVR tidak bisa dibaca")
    return out


def search_window(event):
    """Rentang pencarian: dari sebelum kamera terakhir terlihat hidup sampai kamera tercatat mati."""
    since = (event.last_seen_at or event.started_at - SEARCH_BACK) - timedelta(minutes=2)
    return since, event.started_at + timedelta(minutes=1)


class OutageChannel:
    """Satu kanal saat NVR offline; bentuknya sama dengan ChannelEvent untuk pencarian rekaman."""

    def __init__(self, outage, channel):
        self.outage, self.channel = outage, channel
        self.started_at, self.last_seen_at = outage.started_at, outage.last_seen_at


def _clip_filter(target):
    if isinstance(target, OutageChannel):
        return {"outage": target.outage, "channel": target.channel}
    return {"event": target}


def _key(target):
    if isinstance(target, OutageChannel):
        return f"o{target.outage.pk}c{target.channel}"
    return f"e{target.pk}"


def fetch_clip(site, event, creds, now=None):
    """Unduh dan ubah rekaman 30 detik terakhir sebelum event (ChannelEvent atau OutageChannel).

    Mengembalikan (mp4, mulai, selesai).
    """
    base = f"http://{site.probe_target}"
    opener = channels._opener(base, creds)
    since, until = search_window(event)
    start, end, uri, off = find_clip(opener, base, event.channel, since, until, now)
    raw = download(opener, base, playback_uri(uri, start, end, off))
    return to_mp4(raw), start, end


def clip_for(site, event, creds, fetch=None):
    """ChannelClip untuk event; diambil dari NVR kalau belum ada. Melempar ClipError."""
    from django.core.cache import cache

    clip = ChannelClip.objects.filter(**_clip_filter(event)).first()
    if clip:
        return clip
    key = _key(event)
    err = cache.get(f"clip-err:{key}")
    if err:
        raise ClipError(err, 404, keep=True)
    now = timezone.now()
    poll = ChannelPoll.objects.filter(site=site).first()
    if poll and poll.retry_after and poll.retry_after > now:
        raise ClipError("Login akun monitor ditolak NVR, dicoba lagi nanti", 401)
    lock = f"clip-lock:{key}"
    if not cache.add(lock, 1, CLIP_DEADLINE + FFMPEG_TIMEOUT + 15):
        raise ClipError("Rekaman sedang diambil dari NVR, tunggu sebentar", 409)
    try:
        try:
            video, start, end = (fetch or fetch_clip)(site, event, creds)
        except ClipError as e:
            if e.status == 401 and poll:
                ChannelPoll.objects.filter(pk=poll.pk).update(retry_after=now + channels.AUTH_PAUSE)
            if e.keep:
                cache.set(f"clip-err:{key}", str(e), 600)
            raise
        clip, _ = ChannelClip.objects.update_or_create(
            **_clip_filter(event), defaults={"video": video, "clip_start": start, "clip_end": end, "created_at": now})
        return clip
    finally:
        cache.delete(lock)


def prune(now=None):
    now = now or timezone.now()
    return ChannelClip.objects.filter(created_at__lt=now - CLIP_KEEP).delete()[0]
