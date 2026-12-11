"""
Cek kualitas data inventaris.

Merah  = bentrok yang bisa membuat status salah (IP, alamat probe, SN, atau
         nomor router kembar).
Kuning = perlu dirapikan (nama ganda, data kosong, kamera melebihi kanal,
         IP di luar jaringan, tidak ada di Prometheus, tinjau ulang lewat).

Hanya site yang dipantau (bukan arsip) yang dicek.
"""

from dataclasses import asdict, dataclass

from .networks import check_address

RED, YELLOW = "red", "yellow"
RANK = {RED: 2, YELLOW: 1}

# Urutan tampil di ringkasan: merah dulu.
LABELS = {
    "ip": (RED, "IP kembar"),
    "probe": (RED, "Probe kembar"),
    "sn": (RED, "SN kembar"),
    "router": (RED, "Router kembar"),
    "name": (YELLOW, "Nama ganda"),
    "no_name": (YELLOW, "Nama kosong"),
    "no_sn": (YELLOW, "SN kosong"),
    "no_probe": (YELLOW, "Probe kosong"),
    "cams": (YELLOW, "Kamera > kanal"),
    "network": (YELLOW, "IP di luar jaringan"),
    "no_target": (YELLOW, "Tidak ada di Prometheus"),
    "review": (YELLOW, "Tinjau ulang lewat"),
}


@dataclass
class Issue:
    code: str
    level: str
    label: str
    detail: str

    def as_dict(self):
        return asdict(self)


def _issue(code, detail):
    level, label = LABELS[code]
    return Issue(code, level, label, detail)


def _routers(sites):
    return ", ".join(str(s.router_number) for s in sorted(sites, key=lambda s: s.router_number))


def check_sites(sites, snap=None, open_notes=None, today=None):
    """{site.pk: [Issue, ...]} untuk site yang punya masalah, urut merah dulu."""
    issues = {}

    def add(site, issue):
        issues.setdefault(site.pk, []).append(issue)

    # --- kembar ------------------------------------------------------------
    keys = {
        "ip": lambda s: s.target,
        "probe": lambda s: s.probe_target or None,
        "sn": lambda s: (s.nvr_sn or "").strip().upper() or None,
        "router": lambda s: s.router_number,
        "name": lambda s: (s.name or "").strip().lower() or None,
    }
    for code, key in keys.items():
        groups = {}
        for s in sites:
            k = key(s)
            if k is not None:
                groups.setdefault(k, []).append(s)
        for group in groups.values():
            if len(group) < 2:
                continue
            for s in group:
                others = [o for o in group if o.pk != s.pk]
                if code == "router":
                    detail = "Nomor router sama dengan " + ", ".join(o.site_id for o in others)
                else:
                    detail = "Juga dipakai Router " + _routers(others)
                add(s, _issue(code, detail))

    # --- data kurang / tidak wajar -----------------------------------------
    prom_mode = snap is not None and getattr(snap, "source", "") == "prometheus"
    prom = snap is not None and getattr(snap, "source", "") == "prometheus" and getattr(snap, "targets", None)
    matched = set(getattr(snap.targets, "matched_pks", ()) or ()) if prom else set()
    for s in sites:
        if not (s.name or "").strip():
            add(s, _issue("no_name", "Isi nama outlet"))
        if s.is_active and not s.nvr_sn:
            add(s, _issue("no_sn", "SN NVR belum diisi"))
        # Alamat probe hanya berarti saat status dibaca dari Prometheus.
        if prom_mode and s.is_active and not s.probe_target:
            add(s, _issue("no_probe", "Alamat probe belum diisi, status tidak bisa dicocokkan dengan Prometheus"))
        if s.camera_count is not None and s.channel_capacity is not None and s.camera_count > s.channel_capacity:
            add(s, _issue("cams", f"{s.camera_count} kamera di NVR {s.channel_capacity} kanal"))
        problem = check_address(s.nvr_host, s.router_number) if s.nvr_host else None
        if problem:
            add(s, _issue("network", problem))
        if prom and s.is_active and s.probe_target and s.pk not in matched:
            add(s, _issue("no_target", f"Tidak ada target {s.probe_target} di Prometheus"))
        note = (open_notes or {}).get(s.pk)
        if note is not None and today is not None and note.is_expired(today):
            add(s, _issue("review", f"Catatan offline seharusnya ditinjau {note.review_on:%d-%m-%Y}"))

    for lst in issues.values():
        lst.sort(key=lambda i: -RANK[i.level])
    return issues


def top_level(issue_list):
    if not issue_list:
        return None
    return max(issue_list, key=lambda i: RANK[i.level]).level


def summary(issues, sites):
    """Ringkasan per jenis untuk panel 'Perlu dicek': [{level, label, count, routers}]."""
    by_pk = {s.pk: s for s in sites}
    out = []
    for code, (level, label) in LABELS.items():
        hit = [by_pk[pk] for pk, lst in issues.items() if pk in by_pk and any(i.code == code for i in lst)]
        if hit:
            routers = sorted(s.router_number for s in hit)
            sample = ", ".join(str(r) for r in routers[:10]) + ("…" if len(routers) > 10 else "")
            out.append({"code": code, "level": level, "label": label, "count": len(hit), "routers": sample})
    return out
