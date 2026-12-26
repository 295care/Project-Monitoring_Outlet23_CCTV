"""Menyusun data dashboard dari inventaris (SQLite) dan status (Prometheus)."""

from collections import Counter

from django.conf import settings
from django.utils import timezone

from . import autofill, channels, install, quality, rekaman, smart
from . import status as st
from .models import AuditLog, CameraFill, Maintenance, NvrRecord, OfflineNote, OfflineReason, Site

MONTHS = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def clock(dt, seconds=False):
    if dt is None:
        return None
    local = timezone.localtime(dt)
    return local.strftime("%H.%M.%S" if seconds else "%H.%M")


def day_or_clock(dt, now):
    """Jam (HH.MM) jika hari ini, selain itu tanggal singkat (10 Des)."""
    if dt is None:
        return None
    local, today = timezone.localtime(dt), timezone.localtime(now)
    if local.date() == today.date():
        return local.strftime("%H.%M")
    return f"{local.day} {MONTHS[local.month - 1]}"


def minutes_between(start, end):
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds() // 60))


def duplicate_routers(sites):
    """{pk: [router lain dengan nama outlet yang sama]} untuk site bernama ganda."""
    groups = {}
    for site in sites:
        key = site.name.strip().lower()
        if key:
            groups.setdefault(key, []).append(site)
    out = {}
    for group in groups.values():
        if len(group) > 1:
            for site in group:
                out[site.pk] = sorted(o.router_number for o in group if o.pk != site.pk)
    return out


def monitored_sites():
    """Site yang dipantau: semua kecuali yang ditutup permanen (arsip)."""
    return list(Site.objects.filter(closed_on__isnull=True))


def short_date(d):
    return f"{d.day} {MONTHS[d.month - 1]}"


def note_dict(note, today):
    local = timezone.localtime(note.created_at)
    return {
        "id": note.pk,
        "reason": note.reason.label,
        "reason_code": note.reason.code,
        "excluded": note.reason.excluded,
        "text": note.note,
        "by": note.created_by.get_username() if note.created_by else "sistem",
        "at_label": f"{short_date(local)} {local:%H.%M}",
        "review_on": note.review_on.isoformat(),
        "review_label": short_date(note.review_on),
        "expired": note.is_expired(today),
    }


def close_recovered_notes(snap, open_notes, now):
    """Tutup otomatis catatan offline milik site yang sudah online lagi."""
    if not snap.reachable:
        return set()
    closed = set()
    for pk, note in list(open_notes.items()):
        s = snap.statuses.get(pk)
        if s is not None and s.status == st.ONLINE:
            note.closed_at, note.close_reason = now, "online"
            note.save(update_fields=["closed_at", "close_reason"])
            closed.add(pk)
            del open_notes[pk]
    return closed


def reason_options():
    return [
        {"code": r.code, "label": r.label, "excluded": r.excluded, "days": r.default_review_days}
        for r in OfflineReason.objects.filter(is_active=True)
    ]


def site_status(site, s, note, today):
    """Status tampil satu site: (status, keterangan, sejak).

    s = SiteStatus mentah dari Prometheus. Urutan: Nonaktif, tanda manual Belum terpasang,
    Offline diketahui (catatan alasan), lalu Belum terpasang / Perlu dicek otomatis.
    """
    if not site.is_active:
        return st.INACTIVE, site.inactive_reason or "Dinonaktifkan admin", None
    status, reason = s.status, s.reason
    setup = install.classify(site, status)
    if setup and site.install_state == Site.INSTALL_NOT:
        return setup[0], setup[1], None
    if status == st.OFFLINE and note and note.reason.excluded and not note.is_expired(today):
        return st.KNOWN, reason, s.since
    if setup:
        return setup[0], setup[1], None
    return status, reason, s.since if status == st.OFFLINE else None


def seen_online(sites, snap, now):
    """Isi "pertama terlihat online" dari snapshot (dan hapus tanda Belum terpasang)."""
    if not snap.reachable:
        return
    seen = {pk: (x.probed_at or now) for pk, x in snap.statuses.items() if x.status == st.ONLINE}
    install.mark_online(sites, seen, now)


def dashboard_payload(now=None, user=None):
    from .roles import is_admin, is_operator

    now = now or timezone.now()
    today = timezone.localdate(now)
    sites = monitored_sites()
    snap = st.get_snapshot(sites)
    dup_routers = duplicate_routers(sites)
    open_notes = {
        n.site_id: n for n in OfflineNote.objects.filter(closed_at__isnull=True, site__in=sites)
        .select_related("reason", "created_by")
    }
    auto_closed = close_recovered_notes(snap, open_notes, now)
    seen_online(sites, snap, now)
    issues = quality.check_sites(sites, snap, open_notes, today)
    incomplete = set(autofill.incomplete_sites(Site.objects.filter(pk__in=[s.pk for s in sites])).values_list("pk", flat=True))
    fills = {f.site_id: f for f in CameraFill.objects.filter(site_id__in=incomplete)}

    recs = rekaman.summaries(sites, now)
    disks = smart.summaries(sites, {pk: r["hdd_state"] for pk, r in recs.items()}, now)

    rows = []
    counts = Counter()
    for site in sites:
        s = snap.statuses.get(site.pk) or st.SiteStatus(st.UNKNOWN, "Belum ada data pengecekan")
        note = open_notes.get(site.pk)
        status, reason, since = site_status(site, s, note, today)
        counts[status] += 1
        chan = channels.site_summary(site, site.channel_capacity, now) if status == st.ONLINE else None
        cam_issue = channels.camera_issue(chan)
        if cam_issue:
            counts["cam"] += 1
        # Rekaman bermasalah: NVR online, tetapi hardisk bermasalah atau hampir rusak, atau ada kamera yang tidak merekam.
        rec = rekaman.dashboard_dict(recs.get(site.pk), disks.get(site.pk)) if status == st.ONLINE else None
        if rec and rec["problem"]:
            counts["rec"] += 1
            counts["rec_hdd" if rec["hdd_bad"] or rec["hdd_weak"] else "rec_cam"] += 1
        rows.append({
            "pk": site.pk,
            "site_id": site.site_id,
            "name": site.name or "(tanpa nama)",
            "dup_name": site.pk in dup_routers,
            "dup_with": dup_routers.get(site.pk, []),
            "issues": [i.as_dict() for i in issues.get(site.pk, [])],
            "level": quality.top_level(issues.get(site.pk)),
            "router": site.router_number,
            "target": site.target,
            "status": status,
            "reason": reason,
            "note": note_dict(note, today) if note and status in (st.OFFLINE, st.KNOWN, install.NEEDS_CHECK) else None,
            "since": since.isoformat() if since else None,
            "since_label": day_or_clock(since, now),
            "duration_min": minutes_between(since, now),
            "sn": site.nvr_sn,
            "cams": site.camera_count,
            "cap": site.channel_capacity,
            "near_full": site.is_near_full,
            "live_view_url": site.live_view_url if status == st.ONLINE else None,
            "chan": chan,
            # Kamera bermasalah: NVR online, tetapi ada kamera terpakai yang mati.
            "cam_issue": cam_issue,
            "rec": rec,
            "fill": ({"label": autofill.short_state(fills.get(site.pk)), "text": autofill.state_text(fills.get(site.pk), site)}
                     if status == st.ONLINE and site.pk in incomplete else None),
        })

    # Belum terpasang tidak ikut total (seperti Nonaktif); Perlu dicek ikut, tetapi bukan gangguan.
    active_total = sum(counts[k] for k in (st.ONLINE, st.OFFLINE, st.KNOWN, st.UNKNOWN, install.NEEDS_CHECK))
    pct = round(counts[st.ONLINE] * 100 / active_total, 1) if active_total else 0.0

    by_pk = {s.pk: s for s in sites}
    closed_today = set(
        OfflineNote.objects.filter(close_reason="online", closed_at__date__gte=today, site__in=sites)
        .values_list("site_id", flat=True)
    ) | auto_closed
    recovered = []
    for rec in snap.recoveries:
        site = by_pk.get(rec.site_pk)
        if site is None:
            continue
        recovered.append({
            "name": site.name, "router": site.router_number, "sn": site.nvr_sn,
            "at_label": clock(rec.recovered_at),
            "from_label": clock(rec.started_at) if rec.started_at else "sebelum 00.00",
            "duration_min": minutes_between(rec.started_at, rec.recovered_at),
            "note_closed": site.pk in closed_today,
        })

    near_full = [
        {"name": s.name, "router": s.router_number, "sn": s.nvr_sn,
         "cams": s.camera_count, "cap": s.channel_capacity}
        for s in sites if s.is_near_full and s.is_active
    ]

    t = snap.targets
    targets = None
    if t is not None:
        targets = {
            "total": t.total, "by_group": t.by_group, "matched": t.matched,
            "unmatched": len(t.unmatched), "sites_without_target": t.sites_without_target,
        }

    return {
        "source": snap.source,
        "targets": targets,
        "reachable": snap.reachable,
        "error": snap.error,
        "checked_at": snap.checked_at.isoformat() if snap.checked_at else None,
        "checked_label": clock(snap.checked_at, seconds=True),
        "generated_at": now.isoformat(),
        "today": today.isoformat(),
        "refresh_seconds": settings.DASHBOARD_REFRESH_SECONDS,
        "thresholds": {"warn": settings.DURATION_WARN_MINUTES, "crit": settings.DURATION_CRIT_MINUTES},
        "counts": {
            "online": counts[st.ONLINE], "offline": counts[st.OFFLINE], "known": counts[st.KNOWN],
            "unknown": counts[st.UNKNOWN], "inactive": counts[st.INACTIVE],
            "not_installed": counts[install.NOT_INSTALLED], "needs_check": counts[install.NEEDS_CHECK],
            "cam": counts["cam"],
            "rec": counts["rec"], "rec_hdd": counts["rec_hdd"], "rec_cam": counts["rec_cam"],
            "total": active_total, "online_pct": pct,
            "check": len(issues), "check_red": sum(1 for lst in issues.values() if quality.top_level(lst) == quality.RED),
        },
        "can_note": bool(user and is_operator(user)),
        "can_admin": bool(user and is_admin(user)),
        "reasons": reason_options(),
        "sites": rows,
        "recovered": recovered,
        "near_full": near_full,
    }


# --- Catatan offline -----------------------------------------------------------

MAX_REVIEW_DAYS = 90


def save_offline_note(site, user, reason, text, review_on, today=None):
    """Simpan catatan baru; catatan aktif sebelumnya masuk riwayat. Mengembalikan (note, error)."""
    from datetime import timedelta

    today = today or timezone.localdate()
    text = " ".join((text or "").split())[:300]
    if site.is_archived:
        return None, "Site sudah ditutup permanen."
    if reason is None or not reason.is_active:
        return None, "Pilih alasan offline."
    if reason.code == "lainnya" and len(text) < 5:
        return None, "Untuk alasan Lainnya, tulis catatan singkat."
    if review_on is None or review_on < today:
        return None, "Tanggal tinjau ulang tidak boleh sebelum hari ini."
    if review_on > today + timedelta(days=MAX_REVIEW_DAYS):
        return None, f"Tanggal tinjau ulang paling lama {MAX_REVIEW_DAYS} hari dari hari ini."
    now = timezone.now()
    current = OfflineNote.objects.filter(site=site, closed_at__isnull=True).first()
    if current:
        current.closed_at, current.closed_by, current.close_reason = now, user, "replaced"
        current.save(update_fields=["closed_at", "closed_by", "close_reason"])
    note = OfflineNote.objects.create(site=site, reason=reason, note=text, review_on=review_on,
                                      created_by=user, created_at=now)
    record_audit(user, "note", site,
                 f"Catatan offline {site}: {reason.label}" + (f" · {text[:80]}" if text else "")
                 + f" · tinjau {review_on:%d-%m-%Y}")
    return note, None


def remove_offline_note(site, user):
    current = OfflineNote.objects.filter(site=site, closed_at__isnull=True).first()
    if current is None:
        return False
    current.closed_at, current.closed_by, current.close_reason = timezone.now(), user, "removed"
    current.save(update_fields=["closed_at", "closed_by", "close_reason"])
    record_audit(user, "note", site, f"Hapus catatan offline {site} ({current.reason.label})")
    return True


def note_history(site, today=None):
    today = today or timezone.localdate()
    out = []
    for n in site.offline_notes.select_related("reason", "created_by", "closed_by")[:20]:
        d = note_dict(n, today)
        if n.closed_at:
            closed = timezone.localtime(n.closed_at)
            who = n.closed_by.get_username() if n.closed_by else "sistem"
            label = dict(OfflineNote.CLOSE_CHOICES).get(n.close_reason, "Ditutup")
            d["closed_label"] = f"{label} · {short_date(closed)} {closed:%H.%M}" + (
                f" · {who}" if n.close_reason in ("replaced", "removed") else "")
        else:
            d["closed_label"] = ""
        d["open"] = n.closed_at is None
        out.append(d)
    return out


# --- Tutup permanen / arsip ------------------------------------------------------


def close_site(site, user, reason, closed_on, note=""):
    site.closed_on, site.closed_reason, site.closed_note, site.closed_by = closed_on, reason, note[:200], user
    site.save(update_fields=["closed_on", "closed_reason", "closed_note", "closed_by", "updated_at"])
    OfflineNote.objects.filter(site=site, closed_at__isnull=True).update(
        closed_at=timezone.now(), closed_by=user, close_reason="archived")
    record_audit(user, "close", site,
                 f"Tutup permanen {site}: {site.closed_reason_label}" + (f" · {note[:80]}" if note else ""),
                 {"reason": reason, "closed_on": closed_on.isoformat(), "note": note})


def restore_site(site, user):
    old = {"reason": site.closed_reason, "closed_on": site.closed_on.isoformat() if site.closed_on else None}
    site.closed_on, site.closed_reason, site.closed_note, site.closed_by = None, "", "", None
    site.save(update_fields=["closed_on", "closed_reason", "closed_note", "closed_by", "updated_at"])
    record_audit(user, "restore", site, f"Pulihkan {site} dari arsip. Statusnya Belum terverifikasi sampai pengecekan berikutnya.",
                 {"before": old})


def inventory_findings(sites):
    """Temuan yang tidak tampil sebagai badge per site (lihat quality.py untuk sisanya)."""
    findings = []
    no_cam = [s for s in sites if s.camera_count is None or s.channel_capacity is None]
    if no_cam:
        sample = ", ".join(str(s.router_number) for s in no_cam[:8])
        findings.append(f"{len(no_cam)} site belum punya data kamera atau kapasitas kanal (router {sample}"
                        f"{'…' if len(no_cam) > 8 else ''}).")
    return findings


def site_checks(sites, snap=None):
    """Cek kualitas data untuk halaman Kelola Site: (issues per pk, ringkasan)."""
    today = timezone.localdate()
    open_notes = {n.site_id: n for n in OfflineNote.objects.filter(closed_at__isnull=True, site__in=sites)}
    issues = quality.check_sites(sites, snap, open_notes, today)
    return issues, quality.summary(issues, sites)


def record_audit(user, action, site, summary, changes=None):
    return AuditLog.objects.create(
        user=user if user and user.is_authenticated else None,
        action=action, site=site, summary=summary[:255], changes=changes or {},
    )


def swap_nvr(site, user, sn, capacity, cameras, reason, note=""):
    """Catat pergantian NVR: tutup riwayat lama, buka yang baru, perbarui site."""
    now = timezone.now()
    old = {"sn": site.nvr_sn, "cap": site.channel_capacity, "cams": site.camera_count}
    NvrRecord.objects.filter(site=site, removed_at__isnull=True).update(removed_at=now)
    NvrRecord.objects.create(
        site=site, sn=sn, channel_capacity=capacity, camera_count=cameras,
        reason=reason, note=note, installed_at=now, recorded_by=user,
    )
    site.nvr_sn, site.channel_capacity, site.camera_count = sn, capacity, cameras
    site.save(update_fields=["nvr_sn", "channel_capacity", "camera_count", "updated_at"])
    reason_label = dict(NvrRecord.REASON_CHOICES).get(reason, reason)
    record_audit(
        user, "nvr_swap", site,
        f"Ganti NVR {site}: {old['sn'] or 'tanpa SN'} → {sn} ({capacity} ch). {reason_label}",
        {"before": old, "after": {"sn": sn, "cap": capacity, "cams": cameras}, "reason": reason},
    )


def target_findings(snap, limit=10):
    """Selisih antara target di Prometheus dan inventaris (untuk admin)."""
    t = snap.targets
    if t is None or snap.source != "prometheus":
        return []
    out = []
    out.append(f"{t.total} alamat web NVR dipantau; {t.matched} cocok dengan inventaris.")
    if t.unmatched:
        sample = ", ".join(t.unmatched[:limit])
        more = f" dan {len(t.unmatched) - limit} lainnya" if len(t.unmatched) > limit else ""
        out.append(f"{len(t.unmatched)} alamat yang dipantau belum ada di inventaris: {sample}{more}.")
    if t.sites_without_target:
        out.append(f"{t.sites_without_target} site aktif di inventaris belum terpantau "
                   "(tampil Belum terverifikasi).")
    return out


def record_maintenance(site, user, done_at, kind, technician="", note="", event=None):
    m = Maintenance.objects.create(site=site, done_at=done_at, kind=kind, technician=technician.strip(),
                                   note=note.strip(), offline_event=event, recorded_by=user)
    local = timezone.localtime(done_at)
    record_audit(user, "maintenance", site,
                 f"Maintenance {site}: {m.get_kind_display()} {local:%d-%m-%Y %H.%M}"
                 + (f" · {m.technician}" if m.technician else "") + (f" · {m.note}" if m.note else ""),
                 {"kind": kind, "done_at": done_at.isoformat(), "event": event.pk if event else None})
    return m
