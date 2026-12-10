from datetime import datetime, timedelta
from datetime import timezone as dt_tz

from django.test import TestCase, override_settings

from monitoring import status as st
from monitoring.models import Site

NOW = datetime(2026, 12, 10, 7, 0, tzinfo=dt_tz.utc)  # 14.00 WIB
CFG = {"URL": "http://prom", "USERNAME": "", "PASSWORD": "", "TIMEOUT": 1, "JOB_SELECTOR": 'job="bb"',
       "SCRAPE_INTERVAL": 60, "STALE_FACTOR": 2, "ALERT_NAME": "NvrDown", "SITE_ID_LABEL": "site_id"}


def vec(instance, value, ts=NOW, **labels):
    return {"metric": {"instance": instance, **labels}, "value": [ts.timestamp(), value]}


class FakeClient:
    def __init__(self, responses, range_result=None, fail=False):
        self.responses, self.range_result, self.fail = responses, range_result or [], fail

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
            "ALERTS_FOR_STATE": [vec("http://192.168.32.100", str((NOW - timedelta(minutes=40)).timestamp()))],
        }
        client = FakeClient(responses, **kw)
        return st.PrometheusSource(client=client, cfg=CFG).snapshot(self.sites, now=NOW)

    def test_classification(self):
        snap = self.snapshot()
        self.assertTrue(snap.reachable)
        s = snap.statuses
        self.assertEqual(s[self.on.pk].status, st.ONLINE)
        self.assertEqual(s[self.off.pk].status, st.OFFLINE)
        self.assertEqual(s[self.off.pk].since, NOW - timedelta(minutes=40))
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
