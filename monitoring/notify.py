"""
Notifikasi Telegram untuk kamera mati, ke grup tim CMS23.

Dijalankan oleh cek_kanal (tiap 5 menit) setelah status kanal dibaca:

* Kamera mati: dikirim jika kamera terpakai mati paling tidak CAMERA_ALERT_MINUTES (bawaan 10 menit)
  dan NVR-nya masih bisa dibaca. Kedipan sesaat tidak dikirim. Satu pesan per site, berisi semua
  kamera yang mati di site itu.
* Kamera pulih: dikirim jika kamera yang sudah dikabarkan mati kembali normal.
* NVR yang offline seluruhnya tidak dikirim dari sini (sudah ditangani alert Offline NVR).

Token bot dan ID grup dibaca dari /etc/outlet23/telegram.env (dibuat dengan: sudo outlet23-telegram)
oleh layanan outlet23-kanal saja. Token tidak disimpan di database dan tidak tampil di website.
"""

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from . import channels
from .history import fmt_duration
from .models import ChannelEvent, ChannelPoll, ChannelStatus

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/sendMessage"
TIMEOUT = 15
MAX_PER_RUN = 15          # batas pesan sekali jalan (batas Telegram ~20 pesan/menit per grup)
MAX_TEXT = 3800           # batas panjang pesan Telegram 4096 karakter


class SendError(Exception):
    pass


def config():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return (token, chat) if token and chat else None


def send_message(cfg, text):
    """Kirim satu pesan teks biasa. Melempar SendError jika gagal."""
    token, chat = cfg
    body = urllib.parse.urlencode({"chat_id": chat, "text": text[:4000],
                                   "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(API.format(token=token), data=body, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read(200_000).decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            desc = json.loads(e.read(20_000).decode("utf-8", "replace")).get("description", "")
        except Exception:
            desc = ""
        raise SendError(f"Telegram menjawab HTTP {e.code}{': ' + desc if desc else ''}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SendError(f"Telegram tidak bisa dihubungi: {getattr(e, 'reason', e)}") from None
    if not data.get("ok"):
        raise SendError(f"Telegram menolak pesan: {data.get('description', 'tanpa keterangan')}")
    return data


def _clock(dt):
    return timezone.localtime(dt).strftime("%H.%M")


def _when(dt, now):
    local, today = timezone.localtime(dt), timezone.localtime(now)
    return local.strftime("%H.%M") if local.date() == today.date() else local.strftime("%d/%m %H.%M")


def _site_link(site):
    if not settings.PUBLIC_URL:
        return ""
    return f"{settings.PUBLIC_URL}/kamera/{site.pk}/"


def _label(ev, alias):
    name = alias.get(ev.channel) or ev.name
    return f"CH{ev.channel}" + (f" {name}" if name else "")


def threshold():
    return timedelta(minutes=settings.CAMERA_ALERT_MINUTES)


def _watched(qs):
    """Hanya site aktif, belum diarsip, dan masih dipantau per kanal."""
    return qs.filter(site__is_active=True, site__closed_on__isnull=True, site__channel_check=True)


def down_message(site, events, rows, now):
    alias = channels.aliases(site)
    total = len(rows)
    down = sum(1 for r in rows if not r.online)
    lines = [f"🟡 KAMERA MATI · R{site.router_number} {site.name}",
             f"{down} dari {total} kamera mati (NVR online)" if total else "Kamera mati (NVR online)"]
    for ev in sorted(events, key=lambda e: e.channel):
        lines.append(f"• {_label(ev, alias)} · {ev.detail or 'tidak terhubung'} · sejak {_when(ev.started_at, now)}"
                     f" ({fmt_duration(now - ev.started_at)})")
    link = _site_link(site)
    if link:
        lines.append(f"Lihat kamera: {link}")
    return "\n".join(lines)


def up_message(site, events, rows, now):
    alias = channels.aliases(site)
    total = len(rows)
    down = sum(1 for r in rows if not r.online)
    lines = [f"🟢 KAMERA PULIH · R{site.router_number} {site.name}"]
    for ev in sorted(events, key=lambda e: e.channel):
        lines.append(f"• {_label(ev, alias)} normal lagi {_when(ev.ended_at, now)}, mati selama "
                     f"{fmt_duration(ev.ended_at - ev.started_at)}")
    if total:
        lines.append(f"Sekarang {total - down}/{total} kamera normal" + (f", {down} masih mati" if down else ""))
    return "\n".join(lines)


@dataclass
class Result:
    configured: bool
    sent: int = 0
    skipped: int = 0
    errors: list = field(default_factory=list)


def _fresh_ok_sites(site_ids, now):
    """Site yang hasil baca kanal terakhirnya berhasil dan masih baru (NVR online)."""
    return set(ChannelPoll.objects.filter(site_id__in=site_ids, ok=True, checked_at__gte=now - channels.FRESH_FOR)
               .values_list("site_id", flat=True))


def run(now=None, cfg=None, send=send_message):
    """Satu putaran notifikasi. Aman dijalankan berulang: setiap kejadian dikirim sekali."""
    now = now or timezone.now()
    cfg = cfg if cfg is not None else config()
    res = Result(configured=cfg is not None)

    due = list(_watched(ChannelEvent.objects.filter(
        ended_at__isnull=True, notify_skip=False, alert_sent_at__isnull=True,
        started_at__lte=now - threshold())).select_related("site"))
    recovered = list(_watched(ChannelEvent.objects.filter(
        ended_at__isnull=False, notify_skip=False, alert_sent_at__isnull=False,
        recovery_sent_at__isnull=True)).select_related("site"))

    if cfg is None:
        # Bot belum diatur: tandai supaya tidak dikirim sekaligus saat bot baru diatur nanti.
        ids = [e.pk for e in due] + [e.pk for e in recovered]
        if ids:
            ChannelEvent.objects.filter(pk__in=ids).update(notify_skip=True)
        res.skipped = len(ids)
        return res

    ok_sites = _fresh_ok_sites({e.site_id for e in due}, now)
    groups = []  # (jenis, site, [kejadian])
    by_site = {}
    for e in due:
        if e.site_id in ok_sites:  # NVR offline / gagal dibaca: tunggu sampai bisa dibaca lagi
            by_site.setdefault(e.site_id, (e.site, []))[1].append(e)
    groups += [("down", s, evs) for s, evs in by_site.values()]
    by_site = {}
    for e in recovered:
        by_site.setdefault(e.site_id, (e.site, []))[1].append(e)
    groups += [("up", s, evs) for s, evs in by_site.values()]

    for kind, site, events in groups:
        if res.sent >= MAX_PER_RUN:
            break  # sisanya dikirim di putaran berikutnya
        rows = list(ChannelStatus.objects.filter(site=site))
        text = (down_message if kind == "down" else up_message)(site, events, rows, now)[:MAX_TEXT]
        try:
            send(cfg, text)
        except SendError as e:
            res.errors.append(f"{site}: {e}")
            log.warning("Notifikasi Telegram gagal: %s", e)
            break  # jaringan/token bermasalah: coba lagi di putaran berikutnya
        field_name = "alert_sent_at" if kind == "down" else "recovery_sent_at"
        ChannelEvent.objects.filter(pk__in=[e.pk for e in events]).update(**{field_name: now})
        res.sent += 1
    return res


def summary_text(now=None):
    """Ringkasan semua kamera yang sedang mati (untuk --ringkasan dan setelah bot diatur)."""
    now = now or timezone.now()
    rows = (ChannelStatus.objects.filter(site__is_active=True, site__closed_on__isnull=True,
                                         site__channel_check=True)
            .select_related("site").order_by("site__router_number", "channel"))
    ok_sites = _fresh_ok_sites({r.site_id for r in rows}, now)
    per = {}
    for r in rows:
        per.setdefault(r.site_id, (r.site, []))[1].append(r)
    lines, n_sites, n_cams = [], 0, 0
    for site, chans in per.values():
        down = [r for r in chans if not r.online]
        if not down or site.pk not in ok_sites:
            continue
        n_sites += 1
        n_cams += len(down)
        alias = channels.aliases(site)
        names = ", ".join(f"CH{r.channel}" + (f" {alias.get(r.channel) or r.name}" if (alias.get(r.channel) or r.name) else "")
                          for r in down)
        lines.append(f"• R{site.router_number} {site.name}: {len(down)}/{len(chans)} mati ({names}), "
                     f"sejak {_when(min(r.since for r in down), now)}")
    head = f"📋 RINGKASAN KAMERA · {timezone.localtime(now):%d/%m/%Y %H.%M} WIB"
    if not lines:
        return f"{head}\nSemua kamera terpakai di NVR yang online dalam kondisi normal."
    return "\n".join([head, f"{n_cams} kamera mati di {n_sites} site (NVR online):"] + lines)


def send_long(cfg, text, send=send_message):
    """Kirim teks panjang dipecah per baris supaya tidak melewati batas Telegram."""
    chunk = ""
    for line in text.split("\n"):
        if chunk and len(chunk) + len(line) + 1 > MAX_TEXT:
            send(cfg, chunk)
            chunk = ""
        chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        send(cfg, chunk)
