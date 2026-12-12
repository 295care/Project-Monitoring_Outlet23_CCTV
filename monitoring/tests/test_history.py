from datetime import date, datetime, timedelta
from datetime import timezone as dt_tz
from io import StringIO

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from monitoring import history as hist
from monitoring import status as st
from monitoring.models import AuditLog, Maintenance, OfflineEvent, RecorderRun, Site
from monitoring.roles import OPERATOR, VIEWER

T0 = datetime(2026, 12, 10, 0, 0, tzinfo=dt_tz.utc)  # 07.00 WIB
STEP = 60


def pts(pattern, start=T0, step=STEP):
    """'1100011' -> [(t, 1), (t+1m, 1), (t+2m, 0), ...]"""
    return [(start + timedelta(seconds=i * step), int(c)) for i, c in enumerate(pattern)]


class DownRunsTests(TestCase):
    def test_flicker_ignored_and_runs_found(self):
        runs = hist.down_runs(pts("1101100011"), STEP)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].start, T0 + timedelta(minutes=5))
        self.assertEqual(runs[0].end, T0 + timedelta(minutes=8))
        self.assertFalse(runs[0].truncated)

    def test_ongoing_and_truncated(self):
        runs = hist.down_runs(pts("0001111000"), STEP)
        self.assertEqual(len(runs), 2)
        self.assertTrue(runs[0].truncated)
        self.assertEqual(runs[0].end, T0 + timedelta(minutes=3))
        self.assertIsNone(runs[1].end)

    def test_gap_breaks_run(self):
        p = pts("000") + pts("1", start=T0 + timedelta(minutes=30))
        runs = hist.down_runs(p, STEP)
        self.assertEqual(runs[0].end, T0 + timedelta(minutes=3))


class FakeSource:
    name = "fake"
    step = STEP

    def __init__(self):
        self.points = {}
        self.fail = False

    def probe_points(self, sites, start, end):
        if self.fail:
            raise st.PrometheusError("putus")
        return {pk: [(t, v) for t, v in p if start <= t <= end] for pk, p in self.points.items()}


@override_settings(HISTORY_BACKFILL_DAYS=1)
class RecordOfflineTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-001", name="A", router_number=1, nvr_host="192.168.31.100")
        self.src = FakeSource()

    def test_idempotent_and_closes_later(self):
        # 10 menit online, lalu offline sampai akhir jendela pertama.
        self.src.points = {self.site.pk: pts("1" * 10 + "0" * 20)}
        now1 = T0 + timedelta(minutes=29)
        run = hist.record_offline(self.src, now=now1)
        self.assertEqual(run.created, 1)
        ev = OfflineEvent.objects.get()
        self.assertEqual(ev.started_at, T0 + timedelta(minutes=10))
        self.assertIsNone(ev.ended_at)
        # Jalan lagi tanpa data baru: tidak dobel.
        hist.record_offline(self.src, now=now1)
        self.assertEqual(OfflineEvent.objects.count(), 1)
        # Site pulih di menit 40.
        self.src.points = {self.site.pk: pts("1" * 10 + "0" * 30 + "1" * 20)}
        run = hist.record_offline(self.src, now=T0 + timedelta(minutes=59))
        ev.refresh_from_db()
        self.assertEqual(ev.ended_at, T0 + timedelta(minutes=40))
        self.assertEqual(run.closed, 1)
        self.assertEqual(OfflineEvent.objects.count(), 1)

    def test_truncated_run_continues_existing_event(self):
        start = T0 - timedelta(hours=5)
        ev = OfflineEvent.objects.create(site=self.site, started_at=start)
        RecorderRun.objects.create(at=T0 + timedelta(hours=3), source="fake", window_start=start)
        # Jendela berikutnya mulai jam 02.00 UTC: sudah offline sejak awal, pulih 04.10.
        p = pts("0" * 130 + "1" * 20, start=T0 + timedelta(hours=2))
        self.src.points = {self.site.pk: p}
        hist.record_offline(self.src, now=T0 + timedelta(hours=4, minutes=29))
        ev.refresh_from_db()
        self.assertEqual(OfflineEvent.objects.count(), 1)
        self.assertEqual(ev.ended_at, T0 + timedelta(hours=4, minutes=10))

    def test_failure_recorded(self):
        self.src.fail = True
        run = hist.record_offline(self.src, now=T0)
        self.assertFalse(run.ok)
        self.assertIn("putus", run.error)

    def test_backfill_marks_unknown_start(self):
        self.src.points = {self.site.pk: pts("000111", start=T0 - timedelta(days=1))}
        hist.record_offline(self.src, now=T0)
        self.assertTrue(OfflineEvent.objects.get().start_unknown)


class PrometheusPointsTests(TestCase):
    def test_merges_chunks_and_matches_sites(self):
        site = Site.objects.create(site_id="S23-002", name="B", router_number=2, nvr_host="192.168.32.100")
        calls = []

        class Client:
            def query_range(self, promql, start, end, step):
                calls.append((start, end))
                return [{"metric": {"instance": "http://192.168.32.100"},
                         "values": [[start.timestamp(), "0"], [start.timestamp() + 60, "1"]]},
                        {"metric": {"instance": "http://10.0.0.1"}, "values": [[start.timestamp(), "0"]]}]

        cfg = {"JOB_SELECTOR": 'job="bb"', "SITE_ID_LABEL": "site_id", "ROUTER_LABEL": "", "SCRAPE_INTERVAL": 60}
        src = st.PrometheusSource(client=Client(), cfg=cfg)
        out = src.probe_points([site], T0, T0 + timedelta(days=15))
        self.assertGreater(len(calls), 1)  # dipotong supaya tidak lewat batas titik
        self.assertEqual(list(out), [site.pk])
        self.assertEqual(out[site.pk][0], (T0, 0))


class PeriodTests(TestCase):
    def test_week_and_month(self):
        w = hist.Period.parse("minggu", "2026-12-10", date(2026, 12, 12))
        self.assertEqual((w.start, w.end), (date(2026, 12, 7), date(2026, 12, 14)))
        self.assertEqual(w.label, "7 Des – 13 Des 2026")
        m = hist.Period.parse("bulan", "2026-12-10", date(2026, 12, 12))
        self.assertEqual((m.start, m.end), (date(2026, 12, 1), date(2027, 1, 1)))
        self.assertEqual(m.prev.start, date(2026, 11, 1))
        self.assertEqual(hist.Period.parse("x", "salah", date(2026, 12, 12)).kind, "bulan")

    def test_duration_format(self):
        self.assertEqual(hist.fmt_duration(timedelta(minutes=75)), "1 j 15 m")
        self.assertEqual(hist.fmt_duration(timedelta(hours=27)), "1 hari 3 j")


@override_settings(STATUS_SOURCE="sample", SAMPLE_PROMETHEUS_DOWN=False)
class HistoryViewTests(TestCase):
    def setUp(self):
        cache.clear()
        call_command("load_sample_data", stdout=StringIO())
        self.viewer = User.objects.create_user("vw", password="x-pass-12345")
        self.viewer.groups.add(Group.objects.get(name=VIEWER))
        self.operator = User.objects.create_user("op", password="x-pass-12345")
        self.operator.groups.add(Group.objects.get(name=OPERATOR))
        self.site = Site.objects.get(router_number=1)
        now = timezone.now()
        self.ev = OfflineEvent.objects.create(site=self.site, started_at=now - timedelta(hours=3),
                                              ended_at=now - timedelta(hours=2))

    def test_viewer_sees_history_and_csv(self):
        self.client.force_login(self.viewer)
        for p in ("hari", "minggu", "bulan"):
            r = self.client.get(reverse("history"), {"p": p})
            self.assertEqual(r.status_code, 200)
        r = self.client.get(reverse("history"), {"p": "hari"})
        self.assertContains(r, self.site.name)
        self.assertContains(r, "Perekam offline belum pernah dijalankan")
        r = self.client.get(reverse("history"), {"csv": "1", "p": "hari"})
        self.assertEqual(r["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn(f"{self.site.site_id},{self.site.name},1,1,60", r.content.decode("utf-8-sig"))
        r = self.client.get(reverse("history_site", args=[self.site.pk]), {"p": "minggu"})
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Simpan maintenance")  # viewer tidak bisa mencatat
        r = self.client.get(reverse("history_site", args=[self.site.pk]), {"csv": "1"})
        self.assertIn("Offline", r.content.decode("utf-8-sig"))

    def test_viewer_cannot_record_maintenance(self):
        self.client.force_login(self.viewer)
        r = self.client.post(reverse("site_maintenance", args=[self.site.pk]), {})
        self.assertEqual(r.status_code, 403)

    def test_operator_records_maintenance_linked_to_event(self):
        self.client.force_login(self.operator)
        before = Maintenance.objects.count()
        today = timezone.localdate().isoformat()
        nxt = reverse("history_site", args=[self.site.pk]) + "?p=hari"
        r = self.client.post(reverse("site_maintenance", args=[self.site.pk]), {
            "done_on": today, "done_time": "00:05", "kind": "perbaikan", "technician": "Rudi",
            "note": "Ganti adaptor", "offline_event": self.ev.pk, "next": nxt})
        self.assertRedirects(r, nxt, fetch_redirect_response=False)
        m = Maintenance.objects.latest("id")
        self.assertEqual(Maintenance.objects.count(), before + 1)
        self.assertEqual(m.offline_event, self.ev)
        self.assertEqual(m.recorded_by, self.operator)
        self.assertTrue(AuditLog.objects.filter(action="maintenance", site=self.site).exists())
        r = self.client.get(nxt)
        self.assertContains(r, "Ganti adaptor")

    def test_maintenance_from_site_list_returns_to_list_but_not_offsite(self):
        self.client.force_login(self.operator)
        data = {"done_on": timezone.localdate().isoformat(), "done_time": "00:05", "kind": "perbaikan"}
        url = reverse("site_maintenance", args=[self.site.pk])
        r = self.client.post(url, {**data, "next": "/sites/?q=x"})
        self.assertRedirects(r, "/sites/?q=x", fetch_redirect_response=False)
        r = self.client.post(url, {**data, "next": "//evil.example/sites/"})
        self.assertRedirects(r, reverse("site_detail", args=[self.site.pk]), fetch_redirect_response=False)

    def test_detail_page_has_confirmation_dialogs(self):
        self.client.force_login(self.operator)
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, 'data-dialog="maintenance"')
        self.assertContains(r, '<dialog class="modal" id="ganti-nvr"')
        self.assertContains(r, 'id="hamb"')
        self.assertContains(r, "monitoring/mobile")

    def test_future_date_and_foreign_event_rejected(self):
        self.client.force_login(self.operator)
        other = Site.objects.get(router_number=2)
        future = (timezone.localdate() + timedelta(days=2)).isoformat()
        r = self.client.post(reverse("site_maintenance", args=[other.pk]), {
            "done_on": future, "done_time": "10:00", "kind": "perbaikan"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(reverse("site_maintenance", args=[other.pk]), {
            "done_on": timezone.localdate().isoformat(), "done_time": "00:00", "kind": "perbaikan",
            "offline_event": self.ev.pk})
        self.assertEqual(r.status_code, 400)  # kejadian milik site lain tidak ada di pilihan

    def test_catat_offline_command_with_sample_source(self):
        out = StringIO()
        call_command("catat_offline", "--hari", "2", stdout=out)
        self.assertIn("Selesai (sample)", out.getvalue())
        self.assertTrue(RecorderRun.objects.filter(ok=True).exists())
        n = OfflineEvent.objects.count()
        call_command("catat_offline", stdout=StringIO())
        self.assertEqual(OfflineEvent.objects.count(), n)
