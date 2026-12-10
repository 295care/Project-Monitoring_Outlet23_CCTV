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
                        error="Simulasi: Prometheus tidak bisa dihubungi." if down else "")
        offline_i = 0
        for site in sites:
            r = site.router_number
            if now - site.created_at < timedelta(minutes=2):
                st = SiteStatus(UNKNOWN, "Belum ada data probe · site baru")
            elif r % 23 == 7:
                st = SiteStatus(UNKNOWN, "Data kedaluwarsa · scrape gagal", probed_at=checked - timedelta(minutes=6))
            elif r % 9 == 4:
                minutes = self.OFFLINE_MINUTES[offline_i % len(self.OFFLINE_MINUTES)]
                offline_i += 1
                st = SiteStatus(OFFLINE, "NVR tidak merespons", since=checked - timedelta(minutes=minutes), probed_at=checked)
            else:
                st = SiteStatus(ONLINE, "Probe OK · HTTP 200", probed_at=checked)
            snap.statuses[site.pk] = st

        midnight = local_midnight(now)
        elapsed = (now - midnight).total_seconds() / 60
        picks = [s for s in sites if snap.statuses[s.pk].status == ONLINE and s.router_number % 11 == 2][:4]
        for i, site in enumerate(picks):
            recovered = midnight + timedelta(minutes=elapsed * (0.9 - i * 0.2))
            started = recovered - timedelta(minutes=[12, 35, 95, 260][i])
            snap.recoveries.append(Recovery(site.pk, recovered, started if started >= midnight else None))
        return snap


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


class SiteMatcher:
    """Cocokkan seri Prometheus ke site lewat label ID site, lalu host:port."""

    def __init__(self, sites, site_id_label):
        self.label = site_id_label
        self.by_site_id = {s.site_id: s for s in sites}
        self.by_target = {(s.nvr_host, s.nvr_port): s for s in sites}
        by_host = {}
        for s in sites:
            by_host.setdefault(s.nvr_host, []).append(s)
        self.by_host = {h: v[0] for h, v in by_host.items() if len(v) == 1}

    def match(self, labels):
        sid = labels.get(self.label)
        if sid and sid in self.by_site_id:
            return self.by_site_id[sid]
        host, port = parse_instance(labels.get("instance", ""))
        if host is None:
            return None
        if port is not None and (host, port) in self.by_target:
            return self.by_target[(host, port)]
        return self.by_host.get(host)


class PrometheusClient:
    def __init__(self, cfg):
        self.url = cfg["URL"]
        self.timeout = cfg["TIMEOUT"]
        self.auth = None
        if cfg["USERNAME"]:
            token = f"{cfg['USERNAME']}:{cfg['PASSWORD']}".encode()
            self.auth = "Basic " + base64.b64encode(token).decode()

    def _get(self, path, params):
        url = f"{self.url}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        if self.auth:
            req.add_header("Authorization", self.auth)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode())
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise PrometheusError(f"Gagal menghubungi Prometheus: {exc}") from exc
        if body.get("status") != "success":
            raise PrometheusError(f"Prometheus menolak query: {body.get('error', 'tanpa pesan')}")
        return body["data"]["result"]

    def query(self, promql):
        return self._get("/api/v1/query", {"query": promql})

    def query_range(self, promql, start, end, step):
        return self._get("/api/v1/query_range", {
            "query": promql, "start": f"{start.timestamp():.0f}",
            "end": f"{end.timestamp():.0f}", "step": f"{int(step)}s",
        })


def _ts(value):
    return datetime.fromtimestamp(float(value), tz=dt_timezone.utc)


class PrometheusSource:
    name = "prometheus"

    def __init__(self, client=None, cfg=None):
        self.cfg = cfg or settings.PROMETHEUS
        self.client = client or PrometheusClient(self.cfg)

    def snapshot(self, sites, now=None):
        now = now or timezone.now()
        sel = self.cfg["JOB_SELECTOR"]
        matcher = SiteMatcher(sites, self.cfg["SITE_ID_LABEL"])
        try:
            success = self.client.query(f"probe_success{{{sel}}}")
            sample_ts = self.client.query(f"timestamp(probe_success{{{sel}}})")
            up = self.client.query(f"up{{{sel}}}")
            alerts = []
            if self.cfg["ALERT_NAME"]:
                alerts = self.client.query(
                    f'ALERTS_FOR_STATE{{alertname="{self.cfg["ALERT_NAME"]}"}}'
                )
        except PrometheusError as exc:
            log.warning("%s", exc)
            return Snapshot(source=self.name, reachable=False, checked_at=None, error=str(exc),
                            statuses={s.pk: SiteStatus(UNKNOWN, "Prometheus tidak bisa dihubungi") for s in sites})

        def by_site(result):
            out = {}
            for item in result:
                site = matcher.match(item["metric"])
                if site is not None:
                    out[site.pk] = item["value"]
            return out

        success_v, ts_v, up_v, alert_v = by_site(success), by_site(sample_ts), by_site(up), by_site(alerts)
        limit = stale_after()
        newest = None
        snap = Snapshot(source=self.name, reachable=True, checked_at=None)
        for site in sites:
            if site.pk not in success_v:
                snap.statuses[site.pk] = SiteStatus(UNKNOWN, "Belum ada data probe")
                continue
            probed = _ts(ts_v[site.pk][1]) if site.pk in ts_v else _ts(success_v[site.pk][0])
            newest = probed if newest is None or probed > newest else newest
            if site.pk in up_v and up_v[site.pk][1] == "0":
                snap.statuses[site.pk] = SiteStatus(UNKNOWN, "Scrape gagal (up=0)", probed_at=probed)
            elif now - probed > limit:
                age = int((now - probed).total_seconds() // 60)
                snap.statuses[site.pk] = SiteStatus(UNKNOWN, f"Data kedaluwarsa · {age} mnt", probed_at=probed)
            elif success_v[site.pk][1] == "1":
                snap.statuses[site.pk] = SiteStatus(ONLINE, "Probe OK", probed_at=probed)
            else:
                since = _ts(alert_v[site.pk][1]) if site.pk in alert_v else None
                snap.statuses[site.pk] = SiteStatus(OFFLINE, "NVR tidak merespons", since=since, probed_at=probed)
        snap.checked_at = newest

        try:
            snap.recoveries = self._recoveries(sel, matcher, now)
        except PrometheusError as exc:
            log.warning("Riwayat pemulihan gagal diambil: %s", exc)
        return snap

    def _recoveries(self, sel, matcher, now):
        """Cari transisi 0 -> 1 pada probe_success sejak 00.00 WIB hari ini."""
        start = local_midnight(now)
        step = max(15, self.cfg["SCRAPE_INTERVAL"])
        result = self.client.query_range(f"probe_success{{{sel}}}", start, now, step)
        min_samples = 2  # abaikan kedipan satu sampel
        found = []
        for series in result:
            site = matcher.match(series["metric"])
            if site is None:
                continue
            down_since, run = None, 0
            first = True
            for ts, val in series["values"]:
                if val == "0":
                    if run == 0:
                        down_since = None if first else _ts(ts)
                    run += 1
                elif run:
                    if run >= min_samples:
                        found.append(Recovery(site.pk, _ts(ts), down_since))
                    run = 0
                first = False
        found.sort(key=lambda r: r.recovered_at, reverse=True)
        return found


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
