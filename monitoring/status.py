"""
Sumber status web NVR.

Dashboard tidak pernah menulis ke Prometheus. Ada dua sumber:

* SampleSource      data contoh deterministik untuk pengembangan lokal.
* PrometheusSource  baca-saja lewat HTTP API Prometheus (tahap 2).

Aturan status (sama untuk kedua sumber):

* Online               probe berjalan dan web NVR merespons (probe_success=1).
* Offline              probe berjalan dan web NVR gagal merespons (probe_success=0).
* Belum terverifikasi  belum ada hasil probe, data lebih tua dari
                       STALE_FACTOR x interval scrape, atau scrape gagal (up=0).
* Nonaktif             ditandai admin di inventaris. Tidak dihitung Offline.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

log = logging.getLogger(__name__)

ONLINE = "online"
OFFLINE = "offline"
UNKNOWN = "unknown"
INACTIVE = "inactive"
KNOWN = "known"  # offline dengan alasan tercatat yang dikecualikan


@dataclass
class SiteStatus:
    status: str
    reason: str = ""
    since: datetime | None = None  # awal gangguan (Offline)
    probed_at: datetime | None = None


@dataclass
class Recovery:
    site_pk: int
    recovered_at: datetime
    started_at: datetime | None  # None jika gangguan mulai sebelum jendela data


@dataclass
class Snapshot:
    source: str
    reachable: bool
    checked_at: datetime | None
    error: str = ""
    statuses: dict[int, SiteStatus] = field(default_factory=dict)
    recoveries: list[Recovery] = field(default_factory=list)
    targets: "TargetSummary | None" = None


def stale_after():
    cfg = settings.PROMETHEUS
    return timedelta(seconds=cfg["SCRAPE_INTERVAL"] * cfg["STALE_FACTOR"])


def local_midnight(now):
    local = timezone.localtime(now)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


# ---------------------------------------------------------------------------
# Data contoh
# ---------------------------------------------------------------------------


class SampleSource:
    """
    Status contoh yang stabil berdasarkan nomor router, supaya tampilan bisa
    diuji tanpa Prometheus. Site yang baru ditambahkan (< 2 menit) tampil
    Belum terverifikasi, meniru site yang belum punya hasil probe pertama.
    """

    name = "sample"
    OFFLINE_MINUTES = [4400, 75, 18, 190, 4, 42, 1500, 12000]

    def snapshot(self, sites, now=None):
        now = now or timezone.now()
        down = settings.SAMPLE_PROMETHEUS_DOWN
        checked = now - timedelta(minutes=7) if down else now.replace(microsecond=0)
        snap = Snapshot(source=self.name, reachable=not down, checked_at=checked,
                        error="Simulasi: server pemantau tidak bisa dihubungi." if down else "")
        offline_i = 0
        for site in sites:
            r = site.router_number
            if now - site.created_at < timedelta(minutes=2):
                st = SiteStatus(UNKNOWN, "Belum ada data pengecekan · site baru")
            elif r % 23 == 7:
                st = SiteStatus(UNKNOWN, "Data kedaluwarsa · pengecekan gagal", probed_at=checked - timedelta(minutes=6))
            elif r % 9 == 4:
                minutes = self.OFFLINE_MINUTES[offline_i % len(self.OFFLINE_MINUTES)]
                offline_i += 1
                st = SiteStatus(OFFLINE, "NVR tidak merespons", since=checked - timedelta(minutes=minutes), probed_at=checked)
            else:
                st = SiteStatus(ONLINE, "Web NVR merespons · HTTP 200", probed_at=checked)
            snap.statuses[site.pk] = st

        snap.targets = TargetSummary(total=len(sites), matched=len(sites))
        midnight = local_midnight(now)
        elapsed = (now - midnight).total_seconds() / 60
        picks = [s for s in sites if snap.statuses[s.pk].status == ONLINE and s.router_number % 11 == 2][:4]
        for i, site in enumerate(picks):
            recovered = midnight + timedelta(minutes=elapsed * (0.9 - i * 0.2))
            started = recovered - timedelta(minutes=[12, 35, 95, 260][i])
            snap.recoveries.append(Recovery(site.pk, recovered, started if started >= midnight else None))
        return snap

    # --- Riwayat contoh untuk menu History ---------------------------------

    step = 300  # detik antar sampel contoh

    def _sample_outages(self, site, day_start):
        """Gangguan contoh deterministik untuk satu site pada satu hari (WIB)."""
        import random

        rnd = random.Random(f"{site.site_id}-{day_start:%Y%m%d}")
        r = site.router_number
        weight = 0.3 if r % 9 == 4 else 0.12 if r % 5 == 1 else 0.03
        out = []
        for _ in range(2):
            if rnd.random() < weight:
                start = day_start + timedelta(minutes=rnd.randrange(0, 24 * 60))
                out.append((start, start + timedelta(minutes=rnd.choice([10, 15, 20, 35, 50, 80, 140, 260]))))
        return out

    def probe_points(self, sites, start, end):
        """{site.pk: [(waktu, 1/0), ...]} seperti hasil query_range probe_success."""
        snap = self.snapshot(sites, now=end)
        out = {}
        for site in sites:
            if not site.is_active or snap.statuses[site.pk].status == UNKNOWN:
                continue
            down = []
            day = local_midnight(start) - timedelta(days=1)
            while day <= end:
                down += self._sample_outages(site, day)
                day = local_midnight(day + timedelta(hours=26))
            st = snap.statuses[site.pk]
            if st.status == OFFLINE and st.since:
                down.append((st.since, end + timedelta(seconds=1)))
            # Gangguan contoh tidak boleh menimpa status online saat ini.
            elif down:
                cutoff = end - timedelta(minutes=15)
                down = [(a, min(b, cutoff)) for a, b in down if a < cutoff]
            pts, t = [], start
            while t <= end:
                pts.append((t, 0 if any(a <= t < b for a, b in down) else 1))
                t += timedelta(seconds=self.step)
            out[site.pk] = pts
        return out


# ---------------------------------------------------------------------------
# Prometheus (baca-saja)
# ---------------------------------------------------------------------------


class PrometheusError(Exception):
    pass


def parse_instance(instance):
    """'http://192.168.31.100:8080/' atau '192.168.31.100:80' -> (host, port|None)."""
    raw = (instance or "").strip()
    if "://" not in raw:
        raw = "//" + raw
    parts = urllib.parse.urlsplit(raw)
    host = parts.hostname
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None and parts.scheme in ("http", "https"):
        port = 80 if parts.scheme == "http" else 443
    return host, port


_RFC3339 = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})$")


def parse_rfc3339(value):
    """'2026-12-10T06:20:00.123456789Z' (format Prometheus) -> datetime UTC."""
    m = _RFC3339.match((value or "").strip())
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = (frac or ".0")[:7].ljust(7, "0")
    tz = "+00:00" if tz == "Z" else tz
    try:
        return datetime.fromisoformat(f"{base}{frac}{tz}").astimezone(dt_timezone.utc)
    except ValueError:
        return None


class SiteMatcher:
    """
    Cocokkan seri Prometheus ke site. Urutan: label ID site, alamat probe
    (IP publik:port gateway), alamat web NVR host:port, host NVR saja (jika unik),
    lalu label nomor router (jika diatur dan unik). Nama outlet tidak dipakai.
    """

    def __init__(self, sites, site_id_label, router_label=""):
        self.label = site_id_label
        self.router_label = router_label
        self.by_site_id = {s.site_id: s for s in sites}
        self.by_target = {(s.nvr_host, s.nvr_port): s for s in sites}
        self.by_probe = {}
        for s in sites:
            if getattr(s, "probe_target", ""):
                host, _, port = s.probe_target.rpartition(":")
                self.by_probe[(host, int(port))] = s
        by_host, by_router = {}, {}
        for s in sites:
            by_host.setdefault(s.nvr_host, []).append(s)
            by_router.setdefault(str(s.router_number), []).append(s)
        self.by_host = {h: v[0] for h, v in by_host.items() if len(v) == 1}
        self.by_router = {r: v[0] for r, v in by_router.items() if len(v) == 1}

    def match(self, labels):
        sid = labels.get(self.label) if self.label else None
        if sid and sid in self.by_site_id:
            return self.by_site_id[sid]
        host, port = parse_instance(labels.get("instance", ""))
        if host is not None and port is not None and (host, port) in self.by_probe:
            return self.by_probe[(host, port)]
        if host is not None:
            if port is not None and (host, port) in self.by_target:
                return self.by_target[(host, port)]
            if host in self.by_host:
                return self.by_host[host]
        if self.router_label:
            router = (labels.get(self.router_label) or "").strip().lstrip("0") or None
            if router and router in self.by_router:
                return self.by_router[router]
        return None


class PrometheusClient:
    """Klien HTTP API Prometheus. Hanya memakai endpoint GET (baca-saja)."""

    def __init__(self, cfg):
        self.url = cfg["URL"]
        self.timeout = cfg["TIMEOUT"]
        self.auth = None
        # Prometheus ada di jaringan internal/VPN: abaikan proxy sistem (HTTP_PROXY dsb.).
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if cfg["USERNAME"]:
            token = f"{cfg['USERNAME']}:{cfg['PASSWORD']}".encode()
            self.auth = "Basic " + base64.b64encode(token).decode()

    def _get(self, path, params=None):
        url = f"{self.url}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
        if self.auth:
            req.add_header("Authorization", self.auth)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            hint = " (cek PROMETHEUS_USERNAME/PASSWORD)" if exc.code in (401, 403) else ""
            raise PrometheusError(f"Server pemantau menjawab HTTP {exc.code}{hint}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise PrometheusError(f"Gagal menghubungi server pemantau: {exc}") from exc
        if not isinstance(body, dict) or body.get("status") != "success":
            err = body.get("error", "tanpa pesan") if isinstance(body, dict) else "respons bukan JSON API"
            raise PrometheusError(f"Server pemantau menolak permintaan: {err}")
        return body["data"]

    def query(self, promql):
        return self._get("/api/v1/query", {"query": promql})["result"]

    def query_range(self, promql, start, end, step):
        return self._get("/api/v1/query_range", {
            "query": promql, "start": f"{start.timestamp():.0f}",
            "end": f"{end.timestamp():.0f}", "step": f"{int(step)}s",
        })["result"]

    def alerts(self):
        """Alert aktif (pending dan firing) beserta activeAt."""
        return self._get("/api/v1/alerts")["alerts"]

    def targets(self):
        return self._get("/api/v1/targets", {"state": "active"})["activeTargets"]

    def alert_rules(self):
        return self._get("/api/v1/rules", {"type": "alert"})["groups"]


def _ts(value):
    return datetime.fromtimestamp(float(value), tz=dt_timezone.utc)


@dataclass
class TargetSummary:
    """Jumlah target web NVR yang benar-benar ada di Prometheus."""

    total: int = 0
    by_group: dict[str, int] = field(default_factory=dict)
    matched: int = 0
    unmatched: list[str] = field(default_factory=list)  # instance yang tidak ada di inventaris
    sites_without_target: int = 0
    matched_pks: set = field(default_factory=set)


@dataclass
class _History:
    recoveries: list[Recovery] = field(default_factory=list)
    down_since: dict[int, datetime | None] = field(default_factory=dict)


class PrometheusSource:
    name = "prometheus"

    def __init__(self, client=None, cfg=None):
        self.cfg = cfg or settings.PROMETHEUS
        self.client = client or PrometheusClient(self.cfg)

    def _alert_since(self, matcher):
        """activeAt paling awal per site dari alert gangguan NVR (pending atau firing)."""
        names = set(self.cfg.get("ALERT_NAMES") or [])
        if not names:
            return {}
        out = {}
        for alert in self.client.alerts():
            labels = alert.get("labels", {})
            if labels.get("alertname") not in names:
                continue
            site = matcher.match(labels)
            when = parse_rfc3339(alert.get("activeAt"))
            if site is None or when is None:
                continue
            if site.pk not in out or when < out[site.pk]:
                out[site.pk] = when
        return out

    def snapshot(self, sites, now=None):
        now = now or timezone.now()
        sel = self.cfg["JOB_SELECTOR"]
        matcher = SiteMatcher(sites, self.cfg["SITE_ID_LABEL"], self.cfg.get("ROUTER_LABEL", ""))
        try:
            success = self.client.query(f"probe_success{{{sel}}}")
            sample_ts = self.client.query(f"timestamp(probe_success{{{sel}}})")
            up = self.client.query(f"up{{{sel}}}")
        except PrometheusError as exc:
            log.warning("%s", exc)
            return Snapshot(source=self.name, reachable=False, checked_at=None, error=str(exc),
                            statuses={s.pk: SiteStatus(UNKNOWN, "Server pemantau tidak bisa dihubungi") for s in sites})

        try:
            alert_since = self._alert_since(matcher)
        except PrometheusError as exc:
            log.warning("Daftar alert gagal diambil: %s", exc)
            alert_since = {}
        try:
            history = self._history(sel, matcher, now)
        except PrometheusError as exc:
            log.warning("Riwayat probe hari ini gagal diambil: %s", exc)
            history = _History()

        def by_site(result):
            out = {}
            for item in result:
                site = matcher.match(item["metric"])
                if site is not None:
                    out[site.pk] = item["value"]
            return out

        success_v, ts_v, up_v = by_site(success), by_site(sample_ts), by_site(up)
        limit = stale_after()
        newest = None
        snap = Snapshot(source=self.name, reachable=True, checked_at=None)
        for site in sites:
            if site.pk not in success_v:
                snap.statuses[site.pk] = SiteStatus(UNKNOWN, "Belum ada data pengecekan")
                continue
            probed = _ts(ts_v[site.pk][1]) if site.pk in ts_v else _ts(success_v[site.pk][0])
            newest = probed if newest is None or probed > newest else newest
            if site.pk in up_v and up_v[site.pk][1] == "0":
                snap.statuses[site.pk] = SiteStatus(UNKNOWN, "Pengecekan gagal", probed_at=probed)
            elif now - probed > limit:
                age = int((now - probed).total_seconds() // 60)
                snap.statuses[site.pk] = SiteStatus(UNKNOWN, f"Data kedaluwarsa · {age} mnt", probed_at=probed)
            elif success_v[site.pk][1] == "1":
                snap.statuses[site.pk] = SiteStatus(ONLINE, "Web NVR merespons", probed_at=probed)
            else:
                # Utamakan activeAt alert; jika alert belum ada, pakai awal gangguan dari riwayat hari ini.
                since = alert_since.get(site.pk) or history.down_since.get(site.pk)
                snap.statuses[site.pk] = SiteStatus(OFFLINE, "NVR tidak merespons", since=since, probed_at=probed)
        snap.checked_at = newest
        snap.recoveries = history.recoveries
        snap.targets = self._target_summary(success, matcher, sites)
        return snap

    @property
    def step(self):
        return max(15, self.cfg["SCRAPE_INTERVAL"])

    def probe_points(self, sites, start, end):
        """
        {site.pk: [(waktu, 1/0), ...]} dari probe_success. Jendela panjang dibaca
        per potongan supaya tidak melewati batas 11.000 titik per seri Prometheus.
        """
        sel = self.cfg["JOB_SELECTOR"]
        matcher = SiteMatcher(sites, self.cfg["SITE_ID_LABEL"], self.cfg.get("ROUTER_LABEL", ""))
        step = self.step
        chunk = timedelta(seconds=step * 10000)
        merged = {}
        t = start
        while t <= end:
            stop = min(end, t + chunk)
            for series in self.client.query_range(f"probe_success{{{sel}}}", t, stop, step):
                site = matcher.match(series["metric"])
                if site is None:
                    continue
                bucket = merged.setdefault(site.pk, {})
                for ts, val in series["values"]:
                    # Lebih dari satu seri untuk site yang sama: anggap down hanya jika semuanya 0.
                    up = 0 if val == "0" else 1
                    bucket[float(ts)] = max(bucket.get(float(ts), 0), up)
            t = stop + timedelta(seconds=step)
        return {pk: [(_ts(ts), v) for ts, v in sorted(b.items())] for pk, b in merged.items()}

    def _target_summary(self, success, matcher, sites):
        group_label = self.cfg.get("GROUP_LABEL", "")
        summary = TargetSummary(total=len(success))
        matched_pks = set()
        for item in success:
            labels = item["metric"]
            if group_label:
                g = labels.get(group_label) or "(tanpa label)"
                summary.by_group[g] = summary.by_group.get(g, 0) + 1
            site = matcher.match(labels)
            if site is None:
                summary.unmatched.append(labels.get("instance", "(tanpa instance)"))
            else:
                matched_pks.add(site.pk)
        summary.matched = len(matched_pks)
        summary.matched_pks = matched_pks
        summary.unmatched.sort()
        summary.sites_without_target = sum(1 for s in sites if s.is_active and s.pk not in matched_pks)
        return summary

    def _history(self, sel, matcher, now):
        """
        Baca probe_success sejak 00.00 WIB hari ini. Hasilnya:
        * transisi 0 -> 1 (panel Baru Pulih), kedipan satu sampel diabaikan;
        * awal gangguan yang masih berlangsung (cadangan kolom "Sejak").
        """
        start = local_midnight(now)
        step = max(15, self.cfg["SCRAPE_INTERVAL"])
        result = self.client.query_range(f"probe_success{{{sel}}}", start, now, step)
        min_samples = 2
        out = _History()
        for series in result:
            site = matcher.match(series["metric"])
            if site is None:
                continue
            down_since, run, first = None, 0, True
            for ts, val in series["values"]:
                if val == "0":
                    if run == 0:
                        down_since = None if first else _ts(ts)
                    run += 1
                elif run:
                    if run >= min_samples:
                        out.recoveries.append(Recovery(site.pk, _ts(ts), down_since))
                    run = 0
                first = False
            if run:
                out.down_since[site.pk] = down_since
        out.recoveries.sort(key=lambda r: r.recovered_at, reverse=True)
        return out


# ---------------------------------------------------------------------------


def get_source():
    if settings.STATUS_SOURCE == "prometheus":
        return PrometheusSource()
    return SampleSource()


def get_snapshot(sites, use_cache=True):
    """Ambil status. Hasil disimpan sebentar supaya banyak layar tidak membebani Prometheus."""
    key = "status-snapshot"
    if use_cache:
        cached = cache.get(key)
        if cached is not None and set(cached.statuses) == {s.pk for s in sites}:
            return cached
    snap = get_source().snapshot(sites)
    cache.set(key, snap, timeout=10)
    return snap
