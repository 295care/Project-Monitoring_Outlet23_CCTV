"""
Laporan PDF khusus Admin: laporan offline per periode dan daftar NVR terpasang.

Dibuat dengan ReportLab (Python murni, tanpa paket sistem tambahan di VPS).
Font bawaan Helvetica dipakai, jadi teks dibatasi ke karakter Latin-1/WinAnsi.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

from .history import MONTHS_LONG, camera_events_in, camera_rows, events_in, fmt_duration, overlap
from .install import NEEDS_CHECK, NOT_INSTALLED, never_online_sites
from .models import ChannelPoll, Maintenance, NvrRecord, OfflineNote, Site

TITLE = "CMS Outlet 23"

# Warna: kertas putih, aksen sama dengan dashboard (merah offline, hijau online).
INK = colors.HexColor("#1f2933")
MUTED = colors.HexColor("#66788a")
LINE = colors.HexColor("#d5dde5")
HEAD_BG = colors.HexColor("#14202d")
ZEBRA = colors.HexColor("#f4f7fa")
RED = colors.HexColor("#b4232c")
RED_BG = colors.HexColor("#fdecec")
GREEN = colors.HexColor("#1e8a4f")
AMBER = colors.HexColor("#a86b00")
AMBER_BG = colors.HexColor("#fff4dc")

_base = dict(fontName="Helvetica", textColor=INK, leading=11, fontSize=8.5)
S = {
    "title": ParagraphStyle("title", **{**_base, "fontName": "Helvetica-Bold", "fontSize": 16, "leading": 20}),
    "sub": ParagraphStyle("sub", **{**_base, "textColor": MUTED, "fontSize": 9, "leading": 12}),
    "h2": ParagraphStyle("h2", **{**_base, "fontName": "Helvetica-Bold", "fontSize": 11, "leading": 14,
                                   "spaceBefore": 10, "spaceAfter": 4}),
    "note": ParagraphStyle("note", **{**_base, "textColor": MUTED, "fontSize": 7.5, "leading": 9.5}),
    "cell": ParagraphStyle("cell", **_base),
    "cell_r": ParagraphStyle("cell_r", **{**_base, "alignment": TA_RIGHT}),
    "kpi_v": ParagraphStyle("kpi_v", **{**_base, "fontName": "Helvetica-Bold", "fontSize": 15, "leading": 18}),
    "kpi_l": ParagraphStyle("kpi_l", **{**_base, "textColor": MUTED, "fontSize": 7.5, "leading": 9}),
}


def _esc(text):
    s = str(text if text is not None else "")
    s = s.replace("→", "->").replace("…", "...")
    s = s.encode("cp1252", "replace").decode("cp1252")
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def P(text, style="cell"):
    return Paragraph(_esc(text), S[style])


def _local(dt, fmt="%d/%m/%Y %H:%M"):
    return timezone.localtime(dt).strftime(fmt) if dt else "—"


def long_date(d):
    return f"{d.day} {MONTHS_LONG[d.month - 1]} {d.year}"


def _table(rows, widths, head_rows=1, zebra=True, extra=()):
    t = Table(rows, colWidths=widths, repeatRows=head_rows)
    style = [
        ("FONT", (0, 0), (-1, head_rows - 1), "Helvetica-Bold", 8),
        ("TEXTCOLOR", (0, 0), (-1, head_rows - 1), colors.white),
        ("BACKGROUND", (0, 0), (-1, head_rows - 1), HEAD_BG),
        ("FONT", (0, head_rows), (-1, -1), "Helvetica", 8.5),
        ("TEXTCOLOR", (0, head_rows), (-1, -1), INK),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("LINEBELOW", (0, head_rows), (-1, -1), 0.4, LINE),
    ]
    if zebra:
        for i in range(head_rows, len(rows)):
            if (i - head_rows) % 2:
                style.append(("BACKGROUND", (0, i), (-1, i), ZEBRA))
    t.setStyle(TableStyle(style + list(extra)))
    return t


def _kpis(items, width):
    """Baris kotak angka ringkasan: [(nilai, label, warna)]."""
    cells = [[Paragraph(f'<font color="{c.hexval() if c else INK.hexval()}">{_esc(v)}</font>', S["kpi_v"]),
              P(lbl, "kpi_l")] for v, lbl, c in items]
    t = Table([cells], colWidths=[width / len(items)] * len(items))
    t.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, LINE),
        ("INNERGRID", (0, 0), (-1, -1), 0.6, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
    ]))
    return t


def _doc(buf, pagesize, title, generated_by):
    margin = 14 * mm
    doc = SimpleDocTemplate(buf, pagesize=pagesize, leftMargin=margin, rightMargin=margin,
                            topMargin=14 * mm, bottomMargin=14 * mm, title=title, author=TITLE)
    stamp = f"Dibuat {_local(timezone.now())} WIB oleh {generated_by}"

    def footer(canvas, d):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(margin, 8 * mm, _esc(f"{TITLE} · {title}"))
        canvas.drawRightString(pagesize[0] - margin, 8 * mm, _esc(f"{stamp} · Halaman {d.page}"))
        canvas.restoreState()

    return doc, footer


def _site_label(site):
    return f"R{site.router_number} · {site.name}"


# ---------------------------------------------------------------------------
# Laporan offline
# ---------------------------------------------------------------------------


@dataclass
class ReportPeriod:
    start: date
    end: date  # eksklusif
    kind: str  # hari, minggu, bulan, rentang

    @property
    def label(self):
        last = self.end - timedelta(days=1)
        if self.kind == "hari":
            return f"Harian · {long_date(self.start)}"
        if self.kind == "bulan":
            return f"Bulanan · {MONTHS_LONG[self.start.month - 1]} {self.start.year}"
        name = "Mingguan" if self.kind == "minggu" else "Rentang"
        return f"{name} · {long_date(self.start)} – {long_date(last)}"

    def bounds(self):
        tz = timezone.get_current_timezone()
        return datetime.combine(self.start, time.min, tzinfo=tz), datetime.combine(self.end, time.min, tzinfo=tz)


@dataclass
class SiteStat:
    site: Site
    count: int = 0
    downtime: timedelta = field(default_factory=timedelta)
    longest: timedelta = field(default_factory=timedelta)
    availability: float | None = None


def _event_reason(ev, notes, maint_by_event):
    """Keterangan satu kejadian: maintenance terkait, lalu catatan alasan offline yang dibuat selama kejadian."""
    parts = [f"{m.get_kind_display()}: {m.note}" if m.note else m.get_kind_display()
             for m in maint_by_event.get(ev.pk, [])]
    end = ev.ended_at or timezone.now()
    for n in notes.get(ev.site_id, []):
        if ev.started_at - timedelta(hours=1) <= n.created_at <= end:
            parts.append(f"{n.reason.label}" + (f": {n.note}" if n.note else ""))
            break
    return "; ".join(parts)


def offline_report_data(period, now=None):
    now = now or timezone.now()
    lo, hi = period.bounds()
    sites = list(Site.objects.filter(closed_on__isnull=True, is_active=True))
    # Site yang belum pernah online sejak dipantau (belum terpasang / perlu dicek) bukan gangguan.
    setup = list(never_online_sites().order_by("router_number"))
    skip = {x.pk for x in setup}
    sites = [x for x in sites if x.pk not in skip]
    events = sorted((e for e in events_in(lo, hi) if e.site_id not in skip),
                    key=lambda e: (e.started_at, e.site.router_number))
    stats = {s.pk: SiteStat(s) for s in sites}
    for e in events:
        st = stats.setdefault(e.site_id, SiteStat(e.site))
        part = overlap(e, lo, hi, now)
        st.downtime += part
        st.longest = max(st.longest, part)
        st.count += 1
    elapsed = max(timedelta(0), min(hi, now) - lo)
    for st in stats.values():
        if elapsed > timedelta(0):
            st.availability = max(0.0, 100 * (1 - st.downtime / elapsed))

    notes = {}
    for n in (OfflineNote.objects.filter(created_at__lt=hi).filter(Q(closed_at__isnull=True) | Q(closed_at__gte=lo))
              .select_related("reason").order_by("created_at")):
        notes.setdefault(n.site_id, []).append(n)
    maint_by_event = {}
    for m in Maintenance.objects.filter(offline_event__in=[e.pk for e in events]):
        maint_by_event.setdefault(m.offline_event_id, []).append(m)

    rows = []
    for e in events:
        rows.append({
            "site": e.site, "start": e.started_at, "end": e.ended_at, "start_unknown": e.start_unknown,
            "duration": e.duration(now),
            "reason": _event_reason(e, notes, maint_by_event),
        })
    ongoing = [r for r in rows if r["end"] is None]
    monitored = [st for st in stats.values() if st.site.is_active and not st.site.is_archived]
    avail = [st.availability for st in monitored if st.availability is not None]
    total_down = sum((st.downtime for st in stats.values()), timedelta())
    return {
        "period": period, "events": rows, "ongoing": ongoing,
        "total_count": len(events), "total_downtime": total_down,
        "sites_hit": sum(1 for st in stats.values() if st.count),
        "site_total": len(monitored),
        "avg_availability": sum(avail) / len(avail) if avail else None,
        "top": sorted((st for st in stats.values() if st.count),
                      key=lambda st: (-st.downtime, -st.count))[:10],
        "partial": now < hi,
        "setup": setup,
        "cams": sorted(camera_rows(camera_events_in(lo, hi, now), lo, hi, now).values(),
                       key=lambda r: (-r.cameras, -r.duration, r.site.router_number)),
    }


def _pct(v):
    return "—" if v is None else f"{v:.2f}%".replace(".", ",")


def offline_report_pdf(period, generated_by, now=None):
    data = offline_report_data(period, now)
    buf = io.BytesIO()
    pagesize = A4
    doc, footer = _doc(buf, pagesize, "Laporan Offline NVR", generated_by)
    width = pagesize[0] - doc.leftMargin - doc.rightMargin
    story = [
        P("Laporan Offline NVR", "title"),
        P(f"{TITLE} · {period.label}" + (" · periode masih berjalan, data sampai saat laporan dibuat"
                                          if data["partial"] else ""), "sub"),
        Spacer(1, 8),
        _kpis([
            (data["total_count"], "Kejadian offline", RED if data["total_count"] else None),
            (fmt_duration(data["total_downtime"]) if data["total_downtime"] else "0 m", "Total downtime", None),
            (f"{data['sites_hit']} / {data['site_total']}", "Site pernah offline", None),
            (_pct(data["avg_availability"]), "Rata-rata ketersediaan", GREEN),
            (len(data["ongoing"]), "Masih offline" if data["partial"] else "Belum pulih di akhir periode", RED if data["ongoing"] else GREEN),
        ], width),
        Spacer(1, 4),
        P("Ketersediaan = persentase waktu NVR bisa dijangkau selama periode. Kedipan satu kali cek tidak dihitung "
          "sebagai kejadian. Site nonaktif, site arsip, dan site yang belum pernah online sejak dipantau "
          "(belum terpasang / perlu dicek) tidak dihitung.", "note"),
    ]

    # 10 site paling bermasalah
    story.append(P("10 site dengan downtime terlama", "h2"))
    if data["top"]:
        rows = [["#", "Site", "Kejadian", "Total downtime", "Terlama", "Ketersediaan"]]
        for i, st in enumerate(data["top"], 1):
            rows.append([str(i), P(_site_label(st.site)), str(st.count), fmt_duration(st.downtime),
                         fmt_duration(st.longest), _pct(st.availability)])
        story.append(_table(rows, [8 * mm, width - 8 * mm - 4 * 26 * mm] + [26 * mm] * 4, extra=[
            ("ALIGN", (2, 0), (-1, -1), "RIGHT")]))
    else:
        story.append(P("Tidak ada kejadian offline pada periode ini.", "note"))

    # Masih offline
    story.append(P("Masih offline saat laporan dibuat" if data["partial"] else "Belum pulih di akhir periode", "h2"))
    if data["ongoing"]:
        rows = [["Site", "Offline sejak", "Lama", "Keterangan"]]
        for r in data["ongoing"]:
            rows.append([P(_site_label(r["site"])), _local(r["start"]), fmt_duration(r["duration"]),
                         P(r["reason"] or "Belum ada catatan")])
        story.append(_table(rows, [55 * mm, 30 * mm, 22 * mm, width - 107 * mm], zebra=False,
                            extra=[("BACKGROUND", (0, 1), (-1, -1), RED_BG)]))
    else:
        story.append(P("Semua site online.", "note"))

    # Rincian kejadian
    story.append(P(f"Rincian kejadian ({data['total_count']})", "h2"))
    if data["events"]:
        rows = [["No", "Site", "Mulai offline", "Pulih", "Durasi", "Keterangan"]]
        extra = [("ALIGN", (4, 0), (4, -1), "RIGHT")]
        for i, r in enumerate(data["events"], 1):
            start = ("< " if r["start_unknown"] else "") + _local(r["start"])
            end = _local(r["end"]) if r["end"] else "Masih offline"
            rows.append([str(i), P(_site_label(r["site"])), start, end, fmt_duration(r["duration"]),
                         P(r["reason"])])
            if r["end"] is None:
                extra.append(("TEXTCOLOR", (3, i), (3, i), RED))
        story.append(_table(rows, [9 * mm, 44 * mm, 27 * mm, 27 * mm, 20 * mm, width - 127 * mm], extra=extra))
        story.append(Spacer(1, 3))
        story.append(P("Tanda < pada Mulai offline: gangguan sudah berlangsung sebelum data tertua yang tersimpan.",
                       "note"))
    # Kamera mati saat NVR online (dari pantau kamera per kanal)
    cams = data["cams"]
    story.append(P(f"Kamera mati saat NVR online ({sum(r.cameras for r in cams)} kamera di {len(cams)} site)", "h2"))
    if cams:
        rows = [["Site", "Kamera mati", "Kanal", "Kejadian", "Total durasi", "Masih mati"]]
        extra = [("ALIGN", (3, 0), (4, -1), "RIGHT")]
        for i, r in enumerate(cams, 1):
            rows.append([P(_site_label(r.site)), str(r.cameras), P(r.channels_label), str(r.count),
                         fmt_duration(r.duration), P(r.down_now_label or "—")])
            if r.down_now:
                extra += [("TEXTCOLOR", (5, i), (5, i), AMBER), ("BACKGROUND", (5, i), (5, i), AMBER_BG)]
        story.append(_table(rows, [50 * mm, 20 * mm, width - 136 * mm, 18 * mm, 24 * mm, 24 * mm], extra=extra))
        story.append(Spacer(1, 3))
    else:
        story.append(P("Tidak ada kamera mati pada periode ini.", "note"))
    story.append(P(f"Hanya kamera yang mati paling tidak {settings.CAMERA_ALERT_MINUTES} menit di site yang dipantau "
                   "per kanal. Kanal kosong di NVR tidak dihitung. Rincian per kamera ada di menu History, "
                   "Riwayat kamera.", "note"))

    if data["setup"]:
        story.append(P(f"Belum pernah online sejak dipantau ({len(data['setup'])}), tidak dihitung", "h2"))
        rows = [["Site", "SN NVR", "Keterangan"]]
        for x in data["setup"]:
            if x.install_state == Site.INSTALL_NOT:
                why = "Belum terpasang (ditandai Admin)"
            elif not x.nvr_sn:
                why = "Belum terpasang: belum pernah online dan SN kosong"
            else:
                why = "Perlu dicek: SN sudah ada tetapi belum pernah online"
            rows.append([P(_site_label(x)), x.nvr_sn or "belum diisi", P(why)])
        story.append(_table(rows, [70 * mm, 35 * mm, width - 105 * mm]))
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Daftar NVR terpasang
# ---------------------------------------------------------------------------


STATUS_TEXT = {
    "online": "Online", "cam": "Online, kamera bermasalah", "offline": "Offline", "known": "Offline diketahui", "unknown": "Belum terverifikasi",
    NOT_INSTALLED: "Belum terpasang", NEEDS_CHECK: "Perlu dicek", "inactive": "Nonaktif",
}


def live_statuses(sites, now=None):
    """Status saat laporan dibuat, sama dengan dashboard. Mengembalikan (snapshot, {pk: dict})."""
    from . import services
    from . import status as st

    now = now or timezone.now()
    today = timezone.localdate(now)
    snap = st.get_snapshot(services.monitored_sites())
    services.seen_online(sites, snap, now)
    notes = {n.site_id: n for n in OfflineNote.objects.filter(closed_at__isnull=True, site__in=sites)
             .select_related("reason")}
    out = {}
    for site in sites:
        raw = snap.statuses.get(site.pk) or st.SiteStatus(st.UNKNOWN, "Belum ada data pengecekan")
        note = notes.get(site.pk)
        code, reason, since = services.site_status(site, raw, note, today)
        text = STATUS_TEXT.get(code, code)
        if code in ("offline", "known"):
            text += f" {fmt_duration(now - since)}" if since else " (sejak sebelum data tersimpan)"
            if code == "known" and note:
                text += f" · {note.reason.label}" + (f": {note.note}" if note.note else "")
        elif code == NEEDS_CHECK:
            text += ": SN ada, belum pernah online"
        elif code == NOT_INSTALLED:
            text += " (ditandai Admin)" if site.install_state == Site.INSTALL_NOT else ""
        elif code == "inactive":
            text += f": {site.inactive_reason}" if site.inactive_reason else ""
        elif code == "unknown":
            text += f": {reason}" if reason else ""
        elif code == "online":
            from . import channels

            issue = channels.camera_issue(channels.site_summary(site, site.channel_capacity, now))
            if issue:
                code = "cam"
                text = f"{STATUS_TEXT['cam']}: {issue['text']} ({issue['channels']})"
        out[site.pk] = {"code": code, "text": text}
    return snap, out


def nvr_rows(now=None):
    sites = list(Site.objects.filter(closed_on__isnull=True).order_by("router_number"))
    snap, live = live_statuses(sites, now)
    polls = {p.site_id: p for p in ChannelPoll.objects.filter(site__in=sites)}
    installed = {}
    for r in NvrRecord.objects.filter(site__in=sites, removed_at__isnull=True).order_by("installed_at"):
        installed[r.site_id] = r
    out = []
    for s in sites:
        poll = polls.get(s.pk)
        rec = installed.get(s.pk)
        out.append({
            "site": s, "router": s.router_number, "site_id": s.site_id, "name": s.name,
            "sn": s.nvr_sn, "model": (poll.nvr_model if poll else "") or "",
            "capacity": s.channel_capacity, "cameras": s.camera_count, "left": s.channels_left,
            "address": s.probe_target or s.target, "local": s.target,
            "installed": rec.installed_at if rec and live[s.pk]["code"] != NOT_INSTALLED else None,
            "updated": s.updated_at, "active": s.is_active,
            "state": live[s.pk]["code"], "status": live[s.pk]["text"],
        })
    return snap, out


STATUS_COLOR = {
    "online": GREEN, "cam": AMBER, "offline": RED, "known": colors.HexColor("#3b4380"), "unknown": AMBER,
    NEEDS_CHECK: AMBER, NOT_INSTALLED: MUTED, "inactive": MUTED,
}


def nvr_list_pdf(generated_by, now=None):
    now = now or timezone.now()
    snap, rows_data = nvr_rows(now)
    buf = io.BytesIO()
    pagesize = landscape(A4)
    title = "Daftar NVR dan Status"
    doc, footer = _doc(buf, pagesize, title, generated_by)
    width = pagesize[0] - doc.leftMargin - doc.rightMargin
    by = {}
    for r in rows_data:
        by.setdefault(r["state"], []).append(r)
    n = lambda k: len(by.get(k, []))  # noqa: E731
    installed = [r for r in rows_data if r["active"] and r["state"] != NOT_INSTALLED]
    no_sn = [r for r in installed if not r["sn"]]
    full = [r for r in installed if r["site"].is_near_full]
    cams = sum(r["cameras"] or 0 for r in installed)
    if snap.reachable and snap.checked_at:
        checked = f"status dicek {_local(snap.checked_at, '%H.%M')} WIB"
    elif snap.reachable:
        checked = f"status per {_local(now, '%H.%M')} WIB"
    else:
        checked = "status TIDAK bisa dicek (server pemantau tidak bisa dihubungi)"
    story = [
        P(title, "title"),
        P(f"{TITLE} · per {long_date(timezone.localdate(now))}, {checked} · site arsip (tutup permanen) tidak ikut",
          "sub"),
        Spacer(1, 8),
        _kpis([
            (len(rows_data), "Total site", None),
            (n("online") + n("cam"), "Online", GREEN),
            (n("offline"), "Offline (gangguan)", RED if n("offline") else GREEN),
            (n("known"), "Offline diketahui", None),
            (n(NEEDS_CHECK), "Perlu dicek", AMBER if n(NEEDS_CHECK) else None),
            (n(NOT_INSTALLED), "Belum terpasang", MUTED if n(NOT_INSTALLED) else None),
        ], width),
        Spacer(1, 4),
        _kpis([
            (len(installed) - len(no_sn), "NVR dengan SN", GREEN),
            (len(no_sn), "SN belum diisi (terpasang)", AMBER if no_sn else GREEN),
            (cams, "Total kamera", None),
            (len(full), "Kanal hampir penuh", AMBER if full else GREEN),
            (n("cam"), "Kamera bermasalah (NVR online)", AMBER if n("cam") else GREEN),
            (n("unknown"), "Belum terverifikasi", AMBER if n("unknown") else None),
            (n("inactive"), "Nonaktif", None),
        ], width),
        Spacer(1, 10),
    ]
    head = ["Router", "ID site", "Outlet", "SN NVR", "Model", "Kanal", "Kamera", "Sisa",
            "Alamat publik", "IP lokal", "Dipasang", "Diperbarui", "Status saat dicek"]
    rows = [head]
    extra = [("ALIGN", (5, 0), (7, -1), "RIGHT"), ("FONT", (0, 1), (-1, -1), "Helvetica", 7.5)]
    small = ParagraphStyle("small", parent=S["cell"], fontSize=7.5, leading=9)
    for i, r in enumerate(rows_data, 1):
        color = STATUS_COLOR.get(r["state"], INK)
        status = Paragraph(f'<font color="{color.hexval()}"><b>{_esc(r["status"])}</b></font>', small)
        rows.append([
            str(r["router"]), r["site_id"], Paragraph(_esc(r["name"]), small),
            r["sn"] or "belum diisi", Paragraph(_esc(r["model"] or "—"), small),
            str(r["capacity"] or "—"), str(r["cameras"] if r["cameras"] is not None else "—"),
            str(r["left"] if r["left"] is not None else "—"),
            r["address"], r["local"],
            _local(r["installed"], "%d/%m/%Y") if r["installed"] else ("belum" if r["state"] == NOT_INSTALLED else "—"),
            _local(r["updated"], "%d/%m/%Y"),
            status,
        ])
        if not r["sn"]:
            extra.append(("TEXTCOLOR", (3, i), (3, i), AMBER))
        if r["site"].is_near_full:
            extra += [("BACKGROUND", (7, i), (7, i), AMBER_BG), ("TEXTCOLOR", (7, i), (7, i), AMBER)]
        if r["state"] in ("offline",):
            extra.append(("BACKGROUND", (-1, i), (-1, i), RED_BG))
        if r["state"] == "cam":
            extra.append(("BACKGROUND", (-1, i), (-1, i), AMBER_BG))
        if r["state"] in ("inactive", NOT_INSTALLED):
            extra.append(("TEXTCOLOR", (0, i), (-2, i), MUTED))
    widths = [12, 16, 30, 23, 27, 10, 12, 9, 31, 28, 16, 16, 0]
    widths = [w * mm for w in widths]
    widths[-1] = width - sum(widths)
    story.append(_table(rows, widths, extra=extra))
    story.append(Spacer(1, 4))
    story.append(KeepTogether([P(
        "Status saat dicek: Online = web NVR merespons. Kamera bermasalah = NVR online, tetapi ada kamera terpakai "
        "yang mati (kanal kosong tidak dihitung). Offline = pernah online lalu tidak merespons, dengan lama "
        "gangguannya. Offline diketahui = offline dengan alasan tercatat. Perlu dicek = belum pernah online sejak "
        "dipantau padahal SN sudah ada. Belum terpasang = belum pernah online sejak dipantau dan SN kosong, atau "
        "ditandai Admin. Belum terverifikasi = belum ada hasil pengecekan yang baru. "
        "Model NVR terbaca otomatis dari NVR yang ikut pantau kamera per kanal; kosong (—) jika belum. "
        "Sisa kanal kuning = hampir penuh. Dipasang = tanggal NVR saat ini tercatat di riwayat.", "note")]))
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def write_nvr_csv(response):
    w = csv.writer(response)
    w.writerow(["Router", "ID site", "Outlet", "SN NVR", "Model", "Kapasitas kanal", "Jumlah kamera", "Sisa kanal",
                "Alamat publik", "IP lokal", "Dipasang", "Diperbarui", "Status saat dicek"])
    _, rows = nvr_rows()
    for r in rows:
        w.writerow([r["router"], r["site_id"], r["name"], r["sn"], r["model"], r["capacity"] or "",
                    "" if r["cameras"] is None else r["cameras"], "" if r["left"] is None else r["left"],
                    r["address"], r["local"], _local(r["installed"], "%Y-%m-%d %H:%M") if r["installed"] else "",
                    _local(r["updated"], "%Y-%m-%d %H:%M"), r["status"]])
