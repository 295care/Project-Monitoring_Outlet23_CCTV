from datetime import datetime, timedelta
from datetime import timezone as dt_tz

from django.test import TestCase, override_settings

from monitoring import status as st
from monitoring.models import Site

NOW = datetime(2026, 12, 10, 7, 0, tzinfo=dt_tz.utc)  # 14.00 WIB
CFG = {"URL": "http://prom", "USERNAME": "", "PASSWORD": "", "TIMEOUT": 1, "JOB_SELECTOR": 'job="bb"',
       "SCRAPE_INTERVAL": 60, "STALE_FACTOR": 2, "ALERT_NAMES": ["NvrDown"], "SITE_ID_LABEL": "site_id",
       "ROUTER_LABEL": "router", "GROUP_LABEL": "mode"}


def vec(instance, value, ts=NOW, **labels):
    return {"metric": {"instance": instance, **labels}, "value": [ts.timestamp(), value]}


def rfc(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


class FakeClient:
    def __init__(self, responses, range_result=None, fail=False, alerts=None):
        self.responses, self.range_result, self.fail = responses, range_result or [], fail
        self.alert_list = alerts or []

    def alerts(self):
        return self.alert_list

    def query(self, promql):
        if self.fail:
            raise st.PrometheusError("koneksi ditolak")
        for prefix, result in self.responses.items():
            if promql.startswith(prefix):
                return result
        return []

    def query_range(self, promql, start, end, step):
        return self.range_result


class ParseInstanceTests(TestCase):
    def test_variants(self):
        self.assertEqual(st.parse_instance("http://192.168.1.5"), ("192.168.1.5", 80))
        self.assertEqual(st.parse_instance("http://192.168.1.5:8080/"), ("192.168.1.5", 8080))
        self.assertEqual(st.parse_instance("192.168.1.5:81"), ("192.168.1.5", 81))
        self.assertEqual(st.parse_instance("192.168.1.5"), ("192.168.1.5", None))


class PrometheusSourceTests(TestCase):
    def setUp(self):
        mk = lambda n, host, port=80: Site.objects.create(
            site_id=f"S23-{n:03d}", name=f"Site {n}", router_number=n, nvr_host=host, nvr_port=port)
        self.on = mk(1, "192.168.31.100")
        self.off = mk(2, "192.168.32.100")
        self.stale = mk(3, "192.168.33.100")
        self.scrape_fail = mk(4, "192.168.34.100")
        self.missing = mk(5, "192.168.35.100")
        self.by_label = mk(6, "192.168.36.100", 8080)
        self.sites = list(Site.objects.all())

    def snapshot(self, **kw):
        old = NOW - timedelta(minutes=6)
        responses = {
            "probe_success": [
                vec("http://192.168.31.100", "1"), vec("http://192.168.32.100", "0"),
                vec("http://192.168.33.100", "1"), vec("http://192.168.34.100", "0"),
                vec("whatever", "1", site_id="S23-006"),
            ],
            "timestamp(": [
                vec("http://192.168.31.100", str(NOW.timestamp())), vec("http://192.168.32.100", str(NOW.timestamp())),
                vec("http://192.168.33.100", str(old.timestamp())), vec("http://192.168.34.100", str(NOW.timestamp())),
                vec("whatever", str(NOW.timestamp()), site_id="S23-006"),
            ],
            "up": [vec("http://192.168.34.100", "0")],
        }
        kw.setdefault("alerts", [
            {"labels": {"alertname": "NvrDown", "instance": "http://192.168.32.100"},
             "state": "firing", "activeAt": rfc(NOW - timedelta(minutes=40))},
            {"labels": {"alertname": "LainLain", "instance": "http://192.168.32.100"},
             "state": "firing", "activeAt": rfc(NOW - timedelta(minutes=500))},
        ])
        client = FakeClient(responses, **kw)
        return st.PrometheusSource(client=client, cfg=CFG).snapshot(self.sites, now=NOW)

    def test_classification(self):
        snap = self.snapshot()
        self.assertTrue(snap.reachable)
        s = snap.statuses
        self.assertEqual(s[self.on.pk].status, st.ONLINE)
        self.assertEqual(s[self.off.pk].status, st.OFFLINE)
        self.assertEqual(s[self.off.pk].since, NOW - timedelta(minutes=40, microseconds=-123456))
        self.assertEqual(s[self.stale.pk].status, st.UNKNOWN)
        self.assertIn("kedaluwarsa", s[self.stale.pk].reason)
        self.assertEqual(s[self.scrape_fail.pk].status, st.UNKNOWN)
        self.assertEqual(s[self.missing.pk].status, st.UNKNOWN)
        self.assertEqual(s[self.by_label.pk].status, st.ONLINE)
        self.assertEqual(snap.checked_at, NOW)

    def test_unreachable(self):
        client = FakeClient({}, fail=True)
        snap = st.PrometheusSource(client=client, cfg=CFG).snapshot(self.sites, now=NOW)
        self.assertFalse(snap.reachable)
        self.assertTrue(all(v.status == st.UNKNOWN for v in snap.statuses.values()))

    def test_recoveries_from_range(self):
        t0 = st.local_midnight(NOW)
        pts = lambda vals: [[(t0 + timedelta(minutes=i)).timestamp(), v] for i, v in enumerate(vals)]
        rng = [
            {"metric": {"instance": "http://192.168.31.100"}, "values": pts(["1", "0", "0", "0", "1", "1"])},
            {"metric": {"instance": "http://192.168.32.100"}, "values": pts(["0", "0", "1"])},  # mulai sebelum 00.00
            {"metric": {"instance": "http://192.168.33.100"}, "values": pts(["1", "0", "1"])},  # kedipan, diabaikan
        ]
        snap = self.snapshot(range_result=rng)
        recs = {r.site_pk: r for r in snap.recoveries}
        self.assertEqual(set(recs), {self.on.pk, self.off.pk})
        self.assertEqual(recs[self.on.pk].started_at, t0 + timedelta(minutes=1))
        self.assertEqual(recs[self.on.pk].recovered_at, t0 + timedelta(minutes=4))
        self.assertIsNone(recs[self.off.pk].started_at)


    def test_since_falls_back_to_history_without_alert(self):
        t0 = st.local_midnight(NOW)
        pts = lambda vals: [[(t0 + timedelta(minutes=i)).timestamp(), v] for i, v in enumerate(vals)]
        rng = [{"metric": {"instance": "http://192.168.32.100"}, "values": pts(["1", "1", "0", "0"])}]
        snap = self.snapshot(range_result=rng, alerts=[])
        self.assertEqual(snap.statuses[self.off.pk].since, t0 + timedelta(minutes=2))

    def test_since_unknown_if_down_all_day_and_no_alert(self):
        t0 = st.local_midnight(NOW)
        rng = [{"metric": {"instance": "http://192.168.32.100"},
                "values": [[t0.timestamp(), "0"], [(t0 + timedelta(minutes=1)).timestamp(), "0"]]}]
        snap = self.snapshot(range_result=rng, alerts=[])
        self.assertIsNone(snap.statuses[self.off.pk].since)

    def test_target_summary(self):
        snap = st.PrometheusSource(client=FakeClient({"probe_success": [
            vec("http://192.168.31.100", "1", mode="alert"),
            vec("http://192.168.32.100", "0", mode="alert"),
            vec("http://10.9.9.9", "1", mode="observe"),
        ]}), cfg=CFG).snapshot(self.sites, now=NOW)
        t = snap.targets
        self.assertEqual(t.total, 3)
        self.assertEqual(t.by_group, {"alert": 2, "observe": 1})
        self.assertEqual(t.matched, 2)
        self.assertEqual(t.unmatched, ["http://10.9.9.9"])
        self.assertEqual(t.sites_without_target, len(self.sites) - 2)

    def test_router_label_fallback(self):
        snap = st.PrometheusSource(client=FakeClient({"probe_success": [
            vec("http://nvr-lima.lokal", "1", router="005"),
        ]}), cfg=CFG).snapshot(self.sites, now=NOW)
        self.assertEqual(snap.statuses[self.missing.pk].status, st.ONLINE)

    def test_alerts_failure_does_not_break_status(self):
        class NoAlerts(FakeClient):
            def alerts(self):
                raise st.PrometheusError("404")
        snap = st.PrometheusSource(client=NoAlerts({"probe_success": [vec("http://192.168.32.100", "0")]}),
                                   cfg=CFG).snapshot(self.sites, now=NOW)
        self.assertTrue(snap.reachable)
        self.assertEqual(snap.statuses[self.off.pk].status, st.OFFLINE)


class Rfc3339Tests(TestCase):
    def test_parse(self):
        self.assertEqual(st.parse_rfc3339("2026-12-10T06:20:00Z"), datetime(2026, 12, 10, 6, 20, tzinfo=dt_tz.utc))
        self.assertEqual(st.parse_rfc3339("2026-12-10T13:20:00.5+07:00"),
                         datetime(2026, 12, 10, 6, 20, 0, 500000, tzinfo=dt_tz.utc))
        self.assertIsNone(st.parse_rfc3339("0001-01-01"))
        self.assertIsNone(st.parse_rfc3339(None))


class SampleSourceTests(TestCase):
    @override_settings(SAMPLE_PROMETHEUS_DOWN=True)
    def test_sample_down(self):
        Site.objects.create(site_id="S23-001", name="A", router_number=1, nvr_host="192.168.31.100")
        snap = st.SampleSource().snapshot(list(Site.objects.all()))
        self.assertFalse(snap.reachable)

    def test_new_site_unverified(self):
        s = Site.objects.create(site_id="S23-001", name="A", router_number=1, nvr_host="192.168.31.100")
        snap = st.SampleSource().snapshot([s])
        self.assertEqual(snap.statuses[s.pk].status, st.UNKNOWN)


class ProbeTargetTests(TestCase):
    """Prometheus mengecek IP publik gateway + port dari ISP, bukan IP lokal NVR."""

    def test_normalize(self):
        from monitoring.models import normalize_probe_target as n
        self.assertEqual(n("http://203.0.113.10:3881/"), "203.0.113.10:3881")
        self.assertEqual(n(" 203.0.113.10:03882 "), "203.0.113.10:3882")
        self.assertEqual(n(""), "")
        for bad in ("203.0.113.10", "203.0.113.10:99999", "a b:1"):
            with self.assertRaises(ValueError):
                n(bad)

    def test_validation_and_uniqueness(self):
        from django.core.exceptions import ValidationError
        a = Site(site_id="S23-001", name="A", router_number=1, nvr_host="192.168.31.100",
                 probe_target="http://203.0.113.10:3881/")
        a.full_clean()
        a.save()
        self.assertEqual(a.probe_target, "203.0.113.10:3881")
        b = Site(site_id="S23-002", name="B", router_number=2, nvr_host="192.168.32.100",
                 probe_target="203.0.113.10:3881")
        with self.assertRaises(ValidationError) as ctx:
            b.full_clean()
        self.assertIn("probe_target", ctx.exception.message_dict)

    def test_matches_by_probe_target_even_with_same_outlet_name(self):
        a = Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1,
                                nvr_host="192.168.31.100", probe_target="203.0.113.10:3881")
        b = Site.objects.create(site_id="S23-002", name="Muntilan", router_number=2,
                                nvr_host="192.168.32.100", probe_target="203.0.113.10:3882")
        result = [
            vec("http://203.0.113.10:3881/", "1", site="Muntilan", gateway="203.0.113.10", monitor_mode="alert"),
            vec("http://203.0.113.10:3882/", "0", site="Muntilan", gateway="203.0.113.10", monitor_mode="alert"),
        ]
        cfg = dict(CFG, ROUTER_LABEL="", GROUP_LABEL="monitor_mode")
        snap = st.PrometheusSource(client=FakeClient({"probe_success": result}), cfg=cfg).snapshot([a, b], now=NOW)
        self.assertEqual(snap.statuses[a.pk].status, st.ONLINE)
        self.assertEqual(snap.statuses[b.pk].status, st.OFFLINE)
        self.assertEqual(snap.targets.matched, 2)
        self.assertEqual(snap.targets.by_group, {"alert": 2})
