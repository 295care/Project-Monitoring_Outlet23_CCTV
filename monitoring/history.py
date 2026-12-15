"""
Menu History: rekam kejadian offline dan hitung ringkasan per periode.

Kejadian offline direkam oleh perintah ``catat_offline`` (dijadwalkan cron tiap
5 menit) dari riwayat probe_success Prometheus. Setiap jalan membaca jendela
sejak jalan terakhir dikurangi tumpang tindih, jadi aman dijalankan berulang
dan kejadian yang terpotong di tengah jalan disambung di jalan berikutnya.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import status as st
from .models import CameraRecord, ChannelAlias, ChannelEvent, Maintenance, NvrRecord, OfflineEvent, RecorderRun, Site

MIN_SAMPLES = 2  # kedipan satu sampel tidak dihitung, sama dengan panel Baru Pulih
OVERLAP = timedelta(hours=1)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]
MONTHS_LONG = ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli", "Agustus",
               "September", "Oktober", "November", "Desember"]


# ---------------------------------------------------------------------------
# Rekam kejadian offline
# ---------------------------------------------------------------------------


@dataclass
class Run:
    start: datetime
    end: datetime | None  # None = masih offline di akhir jendela
    truncated: bool  # sudah offline sejak sampel pertama jendela


def down_runs(points, step, min_samples=MIN_SAMPLES):
    """
    Ubah deret (waktu, 1/0) menjadi rentang offline. Sampel hilang lebih dari
    3x step di tengah gangguan dianggap memutus gangguan (data tidak diketahui).
    """
    runs = []
    gap = timedelta(seconds=step * 3)
    start = last_zero = None
    count = 0
    truncated = False
    prev_ts = None
    for i, (ts, up) in enumerate(points):
        if start is not None and prev_ts is not None and ts - prev_ts > gap:
            if count >= min_samples:
                runs.append(Run(start, last_zero + timedelta(seconds=step), truncated))
            start, count = None, 0
        if not up:
            if start is None:
                start, truncated, count = ts, i == 0, 0
            count += 1
            last_zero = ts
        elif start is not None:
            if count >= min_samples:
                runs.append(Run(start, ts, truncated))
            start, count = None, 0
        prev_ts = ts
    if start is not None and count >= min_samples:
        runs.append(Run(start, None, truncated))
    return runs


def _align(dt, step):
    secs = int(dt.timestamp()) // step * step
    return datetime.fromtimestamp(secs, tz=dt.tzinfo or timezone.get_current_timezone())


def window_start(now, days=None):
    """Awal jendela baca: --hari jika diisi, jika tidak sejak jalan terakhir yang berhasil."""
    backfill = timedelta(days=days or settings.HISTORY_BACKFILL_DAYS)
    if days:
        return now - backfill
    last = RecorderRun.objects.filter(ok=True).first()
    if last is None:
        return now - backfill
    return max(now - backfill, min(last.at, now) - OVERLAP)


def _apply_site(site, runs, points, start, first_window):
    """Simpan rentang offline satu site. Kembalikan (baru, ditutup)."""
    created = closed = 0
    near = Q(ended_at__isnull=True) | Q(ended_at__gte=start) | Q(started_at__gte=start)
    events = list(OfflineEvent.objects.filter(site=site).filter(near).order_by("started_at"))
    touched = set()
    for run in runs:
        ev = None
        if run.truncated:
            ev = next((e for e in reversed(events) if e.started_at <= run.start), None)
        if ev is None:
            ev = next((e for e in events if e.started_at == run.start), None)
        if ev is None:
            ev = OfflineEvent.objects.create(site=site, started_at=run.start, ended_at=run.end,
                                             start_unknown=run.truncated and first_window)
            events.append(ev)
            created += 1
        elif ev.ended_at != run.end:
            if ev.ended_at is None and run.end is not None:
                closed += 1
            ev.ended_at = run.end
            ev.save(update_fields=["ended_at"])
        touched.add(ev.pk)
    # Kejadian yang masih terbuka tapi tidak ada lagi di data: site sudah online.
    for ev in events:
        if ev.ended_at is None and ev.pk not in touched:
            after = max(ev.started_at, start)
            up_at = next((ts for ts, up in points if up and ts >= after), None)
            if up_at is not None:
                ev.ended_at = up_at
                ev.save(update_fields=["ended_at"])
                closed += 1
    return created, closed


def record_offline(source=None, now=None, days=None):
    """Baca riwayat probe dan simpan kejadian offline. Kembalikan RecorderRun."""
    source = source or st.get_source()
    now = now or timezone.now()
    step = int(source.step)
    start = _align(window_start(now, days), step)
    sites = list(Site.objects.filter(closed_on__isnull=True))
    try:
        points = source.probe_points(sites, start, now)
    except st.PrometheusError as exc:
        return RecorderRun.objects.create(at=now, source=source.name, window_start=start, ok=False,
                                          error=str(exc)[:255])
    created = closed = 0
    # Awal gangguan tidak diketahui jika belum pernah ada rekaman sebelum jendela ini.
    first_window = not RecorderRun.objects.filter(ok=True, window_start__lt=start).exists()
    with transaction.atomic():
        by_pk = {s.pk: s for s in sites}
        for pk, pts in points.items():
            site = by_pk.get(pk)
            if site is None or not pts:
                continue
            c, k = _apply_site(site, down_runs(pts, step), pts, start, first_window)
            created += c
            closed += k
        # Site yang terlihat online: bukan "belum terpasang" lagi.
        from .install import mark_online

        seen = {}
        for pk, pts in points.items():
            up = next((ts for ts, v in pts if v), None)
            if up is not None:
                seen[pk] = up
        mark_online(sites, seen, now)
        run = RecorderRun.objects.create(at=now, source=source.name, window_start=start,
                                         created=created, closed=closed)
        # Simpan jejak secukupnya.
        old = RecorderRun.objects.values_list("pk", flat=True)[500:]
        RecorderRun.objects.filter(pk__in=list(old)).delete()
    return run


# ---------------------------------------------------------------------------
# Periode
# ---------------------------------------------------------------------------

KINDS = {"hari": "Harian", "minggu": "Mingguan", "bulan": "Bulanan"}


def short_date(d):
    return f"{d.day} {MONTHS[d.month - 1]}"


@dataclass
class Period:
    kind: str
    start: date
    end: date  # eksklusif

    @classmethod
    def parse(cls, kind, value, today):
        kind = kind if kind in KINDS else "bulan"
        try:
            d = date.fromisoformat(value) if value else today
        except ValueError:
            d = today
        if kind == "hari":
            return cls(kind, d, d + timedelta(days=1))
        if kind == "minggu":
            start = d - timedelta(days=d.weekday())
            return cls(kind, start, start + timedelta(days=7))
        start = d.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return cls(kind, start, nxt)

    @property
    def label(self):
        last = self.end - timedelta(days=1)
        if self.kind == "hari":
            return f"{self.start.day} {MONTHS_LONG[self.start.month - 1]} {self.start.year}"
        if self.kind == "minggu":
            return f"{short_date(self.start)} – {short_date(last)} {last.year}"
        return f"{MONTHS_LONG[self.start.month - 1]} {self.start.year}"

    @property
    def prev(self):
        return Period.parse(self.kind, (self.start - timedelta(days=1)).isoformat(), self.start)

    @property
    def next(self):
        return Period.parse(self.kind, self.end.isoformat(), self.end)

    @property
    def prev_label(self):
        return {"hari": "kemarin", "minggu": "minggu lalu", "bulan": "bulan lalu"}[self.kind]

    def bounds(self):
        tz = timezone.get_current_timezone()
        return (datetime.combine(self.start, time.min, tzinfo=tz),
                datetime.combine(self.end, time.min, tzinfo=tz))

    def days(self):
        d = self.start
        while d < self.end:
            yield d
            d += timedelta(days=1)

    def is_running(self, today):
        return self.start <= today < self.end

    def is_future(self, today):
        return self.start > today


# ---------------------------------------------------------------------------
# Ringkasan
# ---------------------------------------------------------------------------


def fmt_duration(td):
    if td is None:
        return "—"
    mins = int(td.total_seconds() // 60)
    if mins <= 0:
        return "< 1 m"
    h, m = divmod(mins, 60)
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d} hari {h} j"
    return f"{h} j {m:02d} m" if h else f"{m} m"


def overlap(ev, lo, hi, now):
    end = min(ev.ended_at or now, hi, now)
    start = max(ev.started_at, lo)
    return max(timedelta(0), end - start)


def events_in(lo, hi, sites=None):
    qs = OfflineEvent.objects.filter(started_at__lt=hi).exclude(ended_at__lt=lo).select_related("site")
    if sites is not None:
        qs = qs.filter(site__in=sites)
    return list(qs)


@dataclass
class MaintItem:
    site: Site
    at: datetime
    kind: str
    kind_label: str
    note: str
    by: str
    technician: str = ""
    obj: object = None


def maintenance_in(lo, hi, sites=None):
    """Catatan maintenance ditambah Ganti NVR (selain data awal) dan Ganti kamera."""
    from .channels import camera_short

    m = Maintenance.objects.filter(done_at__gte=lo, done_at__lt=hi).select_related("site", "recorded_by")
    n = (NvrRecord.objects.filter(installed_at__gte=lo, installed_at__lt=hi).exclude(reason="awal")
         .select_related("site", "recorded_by"))
    c = CameraRecord.objects.filter(installed_at__gte=lo, installed_at__lt=hi, is_swap=True).select_related("site")
    if sites is not None:
        m, n, c = m.filter(site__in=sites), n.filter(site__in=sites), c.filter(site__in=sites)
    items = [MaintItem(x.site, x.done_at, x.kind, x.get_kind_display(), x.note,
                       x.recorded_by.get_username() if x.recorded_by else "—", x.technician, x) for x in m]
    items += [MaintItem(x.site, x.installed_at, "nvr", "Ganti NVR",
                        f"{x.get_reason_display()} · SN {x.sn or '—'}" + (f" · {x.note}" if x.note else ""),
                        x.recorded_by.get_username() if x.recorded_by else "—", "", x) for x in n]
    items += [MaintItem(x.site, x.installed_at, "camera", "Ganti kamera",
                        f"CH{x.channel} · SN {camera_short(x.previous_serial) or '—'} → {camera_short(x.serial)}"
                        + (f" ({x.model})" if x.model else "") + " · terdeteksi otomatis", "sistem", "", x) for x in c]
    items.sort(key=lambda i: i.at, reverse=True)
    return items


@dataclass
class SiteRow:
    site: Site
    count: int = 0
    duration: timedelta = field(default_factory=timedelta)
    longest: timedelta = field(default_factory=timedelta)
    maint: int = 0
    last_offline: datetime | None = None
    ongoing: bool = False

    @property
    def duration_label(self):
        return fmt_duration(self.duration) if self.count or self.duration else "—"


def summarize(period, now, q=""):
    lo, hi = period.bounds()
    events = events_in(lo, hi)
    maint = maintenance_in(lo, hi)
    involved = {e.site_id for e in events} | {m.site.pk for m in maint}
    sites = Site.objects.filter(closed_on__isnull=True) | Site.objects.filter(pk__in=involved)
    rows = {s.pk: SiteRow(s) for s in sites.distinct()}
    for e in events:
        row = rows[e.site_id]
        part = overlap(e, lo, hi, now)
        row.duration += part
        row.longest = max(row.longest, part)
        if e.started_at >= lo:
            row.count += 1
        if row.last_offline is None or e.started_at > row.last_offline:
            row.last_offline = e.started_at
        if e.ended_at is None:
            row.ongoing = True
    for m in maint:
        rows[m.site.pk].maint += 1
    all_rows = list(rows.values())
    total_count = sum(r.count for r in all_rows)
    total_dur = sum((r.duration for r in all_rows), timedelta())
    monitored = [r for r in all_rows if not r.site.is_archived and r.site.is_active]

    plo, phi = period.prev.bounds()
    prev_count = OfflineEvent.objects.filter(started_at__gte=plo, started_at__lt=phi).count()

    kinds = {}
    for m in maint:
        kinds[m.kind_label] = kinds.get(m.kind_label, 0) + 1

    shown = all_rows
    if q:
        ql = q.lower()
        shown = [r for r in all_rows if ql in r.site.name.lower() or ql in r.site.site_id.lower()
                 or (q.isdigit() and r.site.router_number == int(q))]
    return {
        "rows": shown,
        "total_count": total_count,
        "total_duration": fmt_duration(total_dur) if total_dur else "0 m",
        "avg_duration": fmt_duration(total_dur / total_count) if total_count else "—",
        "sites_with_offline": sum(1 for r in all_rows if r.count or r.duration),
        "site_total": len(monitored),
        "clean_sites": sum(1 for r in monitored if not (r.count or r.duration)),
        "prev_count": prev_count,
        "maint_total": len(maint),
        "maint_kinds": sorted(kinds.items(), key=lambda kv: -kv[1]),
        "top_count": sorted((r for r in all_rows if r.count), key=lambda r: (-r.count, -r.duration))[:5],
        "top_duration": sorted((r for r in all_rows if r.duration), key=lambda r: -r.duration)[:5],
        "recent_maint": maint[:5],
    }


SORTS = {
    "offline": lambda r: (-r.count, -r.duration.total_seconds(), r.site.router_number),
    "durasi": lambda r: (-r.duration.total_seconds(), -r.count, r.site.router_number),
    "maintenance": lambda r: (-r.maint, -r.count, r.site.router_number),
    "router": lambda r: r.site.router_number,
}


def site_detail(site, period, now):
    lo, hi = period.bounds()
    events = sorted(events_in(lo, hi, [site]), key=lambda e: e.started_at, reverse=True)
    maint = maintenance_in(lo, hi, [site])
    total = sum((overlap(e, lo, hi, now) for e in events), timedelta())
    count = sum(1 for e in events if e.started_at >= lo)
    plo, phi = period.prev.bounds()
    prev_count = OfflineEvent.objects.filter(site=site, started_at__gte=plo, started_at__lt=phi).count()
    elapsed = min(hi, now) - lo
    availability = None
    if elapsed > timedelta(0):
        availability = max(0.0, 100 * (1 - total / elapsed))

    # Grafik: per jam untuk Harian, per hari untuk Mingguan/Bulanan.
    bars = []
    tz = timezone.get_current_timezone()
    if period.kind == "hari":
        slots = [(datetime.combine(period.start, time(h), tzinfo=tz), timedelta(hours=1), f"{h:02d}") for h in range(24)]
    else:
        slots = [(datetime.combine(d, time.min, tzinfo=tz), timedelta(days=1), str(d.day)) for d in period.days()]
    for s_lo, width, label in slots:
        s_hi = s_lo + width
        n = sum(1 for e in events if s_lo <= e.started_at < s_hi)
        dur = sum((overlap(e, s_lo, s_hi, now) for e in events), timedelta())
        has_m = any(s_lo <= m.at < s_hi for m in maint)
        span = min(s_hi, now) - s_lo
        down_pct = round(100 * dur / span) if span > timedelta(0) else 0
        bars.append({"label": label, "count": n, "duration": fmt_duration(dur) if dur else "", "down_pct": down_pct,
                     "maint": has_m, "future": s_lo > now})
    peak = max([b["count"] for b in bars] + [1])
    for b in bars:
        b["pct"] = round(100 * b["count"] / peak)

    timeline = []
    for e in events:
        timeline.append({
            "type": "offline", "at": e.started_at, "end": e.ended_at, "kind_label": "Offline",
            "duration": fmt_duration(e.duration(now)), "ongoing": e.ended_at is None,
            "start_unknown": e.start_unknown,
            "note": ", ".join(f"{m.get_kind_display()}: {m.note}" if m.note else m.get_kind_display()
                              for m in e.maintenance.all()) or ("Masih offline" if e.ended_at is None else ""),
            "by": "",
        })
    for m in maint:
        timeline.append({
            "type": "nvr" if m.kind == "nvr" else "maint", "at": m.at, "end": None, "kind_label": m.kind_label,
            "duration": "", "note": m.note, "by": m.technician or m.by, "ongoing": False, "start_unknown": False,
        })
    timeline.sort(key=lambda t: t["at"], reverse=True)
    last_m = maint[0] if maint else None
    cam_events = camera_events_in(lo, hi, now, [site])
    cam = camera_rows(cam_events, lo, hi, now).get(site.pk)
    return {
        "cam_events": cam_events, "cam": cam,
        "count": count, "prev_count": prev_count, "total_duration": fmt_duration(total) if total else "0 m",
        "longest": max(events, key=lambda e: overlap(e, lo, hi, now)) if events else None,
        "longest_label": fmt_duration(max((overlap(e, lo, hi, now) for e in events), default=None)),
        "availability": availability, "maint_total": len(maint), "last_maint": last_m,
        "bars": bars, "timeline": timeline,
    }


# ---------------------------------------------------------------------------
# Riwayat kamera (kamera mati per kanal, dari cek_kanal)
# ---------------------------------------------------------------------------


def camera_threshold():
    return timedelta(minutes=settings.CAMERA_ALERT_MINUTES)


def camera_events_in(lo, hi, now, sites=None):
    """Kejadian kamera mati yang menyentuh periode, minimal CAMERA_ALERT_MINUTES (kedipan tidak dihitung)."""
    qs = (ChannelEvent.objects.filter(started_at__lt=hi).exclude(ended_at__lt=lo)
          .select_related("site").order_by("-started_at"))
    if sites is not None:
        qs = qs.filter(site__in=sites)
    limit = camera_threshold()
    events = [e for e in qs if e.duration(now) >= limit]
    alias = {}
    for a in ChannelAlias.objects.filter(site_id__in={e.site_id for e in events}):
        alias[(a.site_id, a.channel)] = a.name
    for e in events:
        e.label = alias.get((e.site_id, e.channel)) or e.name
        e.ch_label = f"CH{e.channel}" + (f" {e.label}" if e.label else "")
        e.duration_label = fmt_duration(e.duration(now))
    return events


@dataclass
class CamRow:
    site: Site
    count: int = 0
    duration: timedelta = field(default_factory=timedelta)
    longest: timedelta = field(default_factory=timedelta)
    channels: dict = field(default_factory=dict)   # {kanal: label}
    down_now: dict = field(default_factory=dict)   # kanal yang masih mati: {kanal: label}
    last_at: datetime | None = None
    events: list = field(default_factory=list)

    @property
    def cameras(self):
        return len(self.channels)

    @property
    def channels_label(self):
        return ", ".join(f"CH{ch}" + (f" {lbl}" if lbl else "") for ch, lbl in sorted(self.channels.items()))

    @property
    def down_now_label(self):
        return ", ".join(f"CH{ch}" for ch in sorted(self.down_now))

    @property
    def duration_label(self):
        return fmt_duration(self.duration) if self.duration else "—"

    @property
    def longest_label(self):
        return fmt_duration(self.longest) if self.longest else "—"


def camera_rows(events, lo, hi, now):
    """{site_pk: CamRow} dari daftar kejadian kamera mati."""
    rows = {}
    for e in events:
        row = rows.setdefault(e.site_id, CamRow(e.site))
        part = overlap(e, lo, hi, now)
        row.duration += part
        row.longest = max(row.longest, part)
        row.channels[e.channel] = e.label
        if e.started_at >= lo:
            row.count += 1
        if e.ended_at is None:
            row.down_now[e.channel] = e.label
        if row.last_at is None or e.started_at > row.last_at:
            row.last_at = e.started_at
        row.events.append(e)
    return rows


CAM_SORTS = {
    "kamera": lambda r: (-r.cameras, -r.duration.total_seconds(), r.site.router_number),
    "kejadian": lambda r: (-r.count, -r.duration.total_seconds(), r.site.router_number),
    "durasi": lambda r: (-r.duration.total_seconds(), -r.cameras, r.site.router_number),
    "router": lambda r: r.site.router_number,
}


def camera_summary(period, now, q=""):
    lo, hi = period.bounds()
    events = camera_events_in(lo, hi, now)
    rows = list(camera_rows(events, lo, hi, now).values())
    plo, phi = period.prev.bounds()
    prev = [e for e in ChannelEvent.objects.filter(started_at__gte=plo, started_at__lt=phi)
            if e.duration(now) >= camera_threshold()]
    total = sum((r.duration for r in rows), timedelta())
    shown = rows
    if q:
        ql = q.lower()
        shown = [r for r in rows if ql in r.site.name.lower() or ql in r.site.site_id.lower()
                 or (q.isdigit() and r.site.router_number == int(q))]
    return {
        "rows": shown,
        "total_count": sum(r.count for r in rows),
        "cameras": sum(r.cameras for r in rows),
        "sites": len(rows),
        "down_now": sum(len(r.down_now) for r in rows),
        "down_now_sites": sum(1 for r in rows if r.down_now),
        "total_duration": fmt_duration(total) if total else "0 m",
        "prev_count": len(prev),
        "threshold": settings.CAMERA_ALERT_MINUTES,
        "events": [e for e in events if e.site_id in {r.site.pk for r in shown}] if q else events,
    }


def camera_counts(period, now):
    """{site_pk: jumlah kamera berbeda yang mati di periode} untuk kolom History site."""
    lo, hi = period.bounds()
    return {pk: r.cameras for pk, r in camera_rows(camera_events_in(lo, hi, now), lo, hi, now).items()}


def write_camera_csv(response, period, rows):
    w = csv.writer(response)
    w.writerow(["Periode", period.label])
    w.writerow([f"Kamera mati minimal {settings.CAMERA_ALERT_MINUTES} menit, NVR online"])
    w.writerow([])
    w.writerow(["ID site", "Outlet", "Router", "Kanal", "Nama kamera", "Mulai mati", "Pulih", "Durasi (menit)",
                "Keterangan"])
    now = timezone.now()
    for r in rows:
        for e in sorted(r.events, key=lambda e: (e.started_at, e.channel)):
            w.writerow([r.site.site_id, r.site.name, r.site.router_number, e.channel, e.label,
                        _local(e.started_at), _local(e.ended_at) if e.ended_at else "masih mati",
                        int(e.duration(now).total_seconds() // 60), e.detail])


def recorder_state(now):
    last = RecorderRun.objects.first()
    last_ok = RecorderRun.objects.filter(ok=True).first()
    stale = last_ok is None or now - last_ok.at > timedelta(minutes=settings.HISTORY_STALE_MINUTES)
    return {"last": last, "last_ok": last_ok, "stale": stale}


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def _local(dt):
    return timezone.localtime(dt).strftime("%Y-%m-%d %H:%M") if dt else ""


def write_summary_csv(response, period, rows):
    w = csv.writer(response)
    w.writerow(["Periode", period.label])
    w.writerow([])
    w.writerow(["ID site", "Outlet", "Router", "Jumlah offline", "Total durasi offline (menit)",
                "Offline terlama (menit)", "Jumlah maintenance", "Terakhir offline", "Status"])
    for r in rows:
        w.writerow([r.site.site_id, r.site.name, r.site.router_number, r.count,
                    int(r.duration.total_seconds() // 60), int(r.longest.total_seconds() // 60), r.maint,
                    _local(r.last_offline),
                    "Arsip" if r.site.is_archived else "Nonaktif" if not r.site.is_active else "Aktif"])


def write_detail_csv(response, site, period, timeline):
    w = csv.writer(response)
    w.writerow(["Site", f"{site.site_id} {site.name} (Router {site.router_number})"])
    w.writerow(["Periode", period.label])
    w.writerow([])
    w.writerow(["Jenis", "Mulai", "Selesai", "Durasi", "Keterangan", "Oleh"])
    for t in timeline:
        w.writerow([t["kind_label"], _local(t["at"]), _local(t["end"]) if t["type"] == "offline" else "",
                    t["duration"], t["note"], t["by"]])
