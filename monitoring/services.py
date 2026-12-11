"""Menyusun data dashboard dari inventaris (SQLite) dan status (Prometheus)."""

from collections import Counter

from django.conf import settings
from django.utils import timezone

from . import status as st
from .models import AuditLog, NvrRecord, Site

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


def duplicate_names(sites):
    counts = Counter(s.name.strip().lower() for s in sites if s.name.strip())
    return {name for name, n in counts.items() if n > 1}


def dashboard_payload(now=None):
    now = now or timezone.now()
    sites = list(Site.objects.all())
    snap = st.get_snapshot(sites)
    dup_names = duplicate_names(sites)

    rows = []
    counts = Counter()
    for site in sites:
        s = snap.statuses.get(site.pk) or st.SiteStatus(st.UNKNOWN, "Belum ada data probe")
        status = s.status if site.is_active else st.INACTIVE
        counts[status] += 1
        reason = s.reason if site.is_active else (site.inactive_reason or "Dinonaktifkan admin")
        since = s.since if status == st.OFFLINE else None
        rows.append({
            "pk": site.pk,
            "site_id": site.site_id,
            "name": site.name or "(tanpa nama)",
            "dup_name": site.name.strip().lower() in dup_names,
            "router": site.router_number,
            "target": site.target,
            "status": status,
            "reason": reason,
            "since": since.isoformat() if since else None,
            "since_label": day_or_clock(since, now),
            "duration_min": minutes_between(since, now),
            "sn": site.nvr_sn,
            "cams": site.camera_count,
            "cap": site.channel_capacity,
            "near_full": site.is_near_full,
            "live_view_url": site.live_view_url if status == st.ONLINE else None,
        })

    active_total = sum(counts[k] for k in (st.ONLINE, st.OFFLINE, st.UNKNOWN))
    pct = round(counts[st.ONLINE] * 100 / active_total, 1) if active_total else 0.0

    by_pk = {s.pk: s for s in sites}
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
        "refresh_seconds": settings.DASHBOARD_REFRESH_SECONDS,
        "thresholds": {"warn": settings.DURATION_WARN_MINUTES, "crit": settings.DURATION_CRIT_MINUTES},
        "counts": {
            "online": counts[st.ONLINE], "offline": counts[st.OFFLINE],
            "unknown": counts[st.UNKNOWN], "inactive": counts[st.INACTIVE],
            "total": active_total, "online_pct": pct,
        },
        "sites": rows,
        "recovered": recovered,
        "near_full": near_full,
    }


def inventory_findings(sites):
    """Hal yang perlu dicek admin, dihitung dari data (bukan teks tetap)."""
    findings = []
    no_sn = [s for s in sites if not s.nvr_sn and s.is_active]
    if no_sn:
        sample = ", ".join(str(s.router_number) for s in no_sn[:8])
        findings.append(f"{len(no_sn)} site aktif belum punya SN NVR (router {sample}{'…' if len(no_sn) > 8 else ''}).")
    no_cam = [s for s in sites if s.camera_count is None or s.channel_capacity is None]
    if no_cam:
        sample = ", ".join(str(s.router_number) for s in no_cam[:8])
        findings.append(f"{len(no_cam)} site belum punya data kamera atau kapasitas kanal (router {sample}).")
    no_probe = [s for s in sites if s.is_active and not s.probe_target]
    if no_probe:
        sample = ", ".join(str(s.router_number) for s in no_probe[:8])
        findings.append(f"{len(no_probe)} site aktif belum punya alamat probe (router {sample}"
                        f"{'…' if len(no_probe) > 8 else ''}). Statusnya tidak bisa dicocokkan dengan Prometheus.")
    unnamed = [s for s in sites if not s.name.strip()]
    if unnamed:
        findings.append("Router tanpa nama outlet: " + ", ".join(str(s.router_number) for s in unnamed) + ".")
    groups = {}
    for s in sites:
        if s.name.strip():
            groups.setdefault(s.name.strip().lower(), []).append(s)
    dups = [g for g in groups.values() if len(g) > 1]
    if dups:
        parts = [f"{g[0].name} ({', '.join(str(s.router_number) for s in g)})" for g in dups]
        findings.append("Nama outlet sama di beberapa router: " + "; ".join(parts)
                        + ". Pencocokan memakai ID site dan alamat NVR.")
    return findings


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
    groups = ", ".join(f"{n} {g}" for g, n in sorted(t.by_group.items()))
    out.append(f"Prometheus memiliki {t.total} target web NVR" + (f" ({groups})" if groups else "")
               + f"; {t.matched} cocok dengan inventaris.")
    if t.unmatched:
        sample = ", ".join(t.unmatched[:limit])
        more = f" dan {len(t.unmatched) - limit} lainnya" if len(t.unmatched) > limit else ""
        out.append(f"{len(t.unmatched)} target di Prometheus belum ada di inventaris: {sample}{more}.")
    if t.sites_without_target:
        out.append(f"{t.sites_without_target} site aktif di inventaris tidak punya target di Prometheus "
                   "(tampil Belum terverifikasi).")
    return out
