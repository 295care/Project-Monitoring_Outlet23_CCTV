"""Bedakan Offline, Perlu dicek, dan Belum terpasang."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import history, install, reports
from monitoring import status as st
from monitoring.models import AuditLog, OfflineEvent, OfflineReason, OfflineNote, RecorderRun, Site
from monitoring.roles import ADMIN


class InstallStateTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_user("adm", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        self.client.force_login(self.admin)
        now = timezone.now()

        def mk(n, sn="", **kw):
            return Site.objects.create(site_id=f"S23-{n:03d}", name=f"Site {n}", router_number=n,
                                       nvr_host=f"192.168.{30 + n}.100", nvr_sn=sn,
                                       probe_target=f"203.0.113.10:{3880 + n}", **kw)

        self.online = mk(1, "SN1", first_online_at=now - timedelta(days=2))
        self.offline = mk(2, "SN2", first_online_at=now - timedelta(days=2))  # pernah online lalu mati
        self.gudang = mk(9)  # belum pernah online, SN kosong
        self.tatto = mk(11, "AF1477739")  # belum pernah online, SN ada
        self.statuses = {s.pk: st.OFFLINE for s in (self.offline, self.gudang, self.tatto)}
        self.statuses[self.online.pk] = st.ONLINE
        p = mock.patch.object(st, "get_snapshot", side_effect=self.fake_snapshot)
        p.start()
        self.addCleanup(p.stop)

    def fake_snapshot(self, sites, use_cache=True):
        now = timezone.now()
        snap = st.Snapshot(source="prometheus", reachable=True, checked_at=now)
        for s in sites:
            status = self.statuses.get(s.pk, st.UNKNOWN)
            since = now - timedelta(minutes=125) if status == st.OFFLINE and s.pk == self.offline.pk else None
            snap.statuses[s.pk] = st.SiteStatus(status, "x", since=since, probed_at=now)
        return snap

    def api(self):
        data = self.client.get(reverse("status_api")).json()
        return data, {r["pk"]: r for r in data["sites"]}

    def test_auto_classification_and_counts(self):
        data, rows = self.api()
        self.assertEqual(rows[self.online.pk]["status"], "online")
        self.assertEqual(rows[self.offline.pk]["status"], "offline")
        self.assertEqual(rows[self.gudang.pk]["status"], install.NOT_INSTALLED)
        self.assertEqual(rows[self.tatto.pk]["status"], install.NEEDS_CHECK)
        c = data["counts"]
        self.assertEqual((c["online"], c["offline"], c["not_installed"], c["needs_check"]), (1, 1, 1, 1))
        self.assertEqual(c["total"], 3)  # belum terpasang tidak ikut total
        self.assertEqual(c["online_pct"], 33.3)

    def test_manual_mark_cleared_on_first_online(self):
        r = self.client.post(reverse("site_edit", args=[self.tatto.pk]), {
            "name": self.tatto.name, "router_number": 11, "nvr_host": self.tatto.nvr_host, "nvr_port": 80,
            "probe_target": self.tatto.probe_target, "is_active": "on", "install_state": "belum",
        })
        self.assertEqual(r.status_code, 302)
        self.tatto.refresh_from_db()
        self.assertEqual(self.tatto.install_state, Site.INSTALL_NOT)
        _, rows = self.api()
        self.assertEqual(rows[self.tatto.pk]["status"], install.NOT_INSTALLED)

        self.statuses[self.tatto.pk] = st.ONLINE
        cache.clear()
        _, rows = self.api()
        self.assertEqual(rows[self.tatto.pk]["status"], "online")
        self.tatto.refresh_from_db()
        self.assertEqual(self.tatto.install_state, Site.INSTALL_AUTO)
        self.assertIsNotNone(self.tatto.first_online_at)
        self.assertTrue(AuditLog.objects.filter(site=self.tatto, summary__contains="online pertama kali").exists())

        # Setelah pernah online, mati lagi = Offline biasa.
        self.statuses[self.tatto.pk] = st.OFFLINE
        cache.clear()
        _, rows = self.api()
        self.assertEqual(rows[self.tatto.pk]["status"], "offline")

    def test_marked_installed_counts_as_offline(self):
        Site.objects.filter(pk=self.gudang.pk).update(install_state=Site.INSTALL_YES)
        _, rows = self.api()
        self.assertEqual(rows[self.gudang.pk]["status"], "offline")

    def test_excluded_note_on_needs_check_becomes_known(self):
        reason = OfflineReason.objects.filter(excluded=True).first()
        OfflineNote.objects.create(site=self.tatto, reason=reason, review_on=timezone.localdate() + timedelta(days=3))
        _, rows = self.api()
        self.assertEqual(rows[self.tatto.pk]["status"], "known")

    def test_recorder_marks_first_online(self):
        now = timezone.now()

        class Src:
            name, step = "prometheus", 60

            def probe_points(_self, sites, start, end):
                pts_up = [(now - timedelta(minutes=m), 1 if m < 3 else 0) for m in range(10, 0, -1)]
                return {self.gudang.pk: pts_up}

        history.record_offline(Src(), now=now)
        self.gudang.refresh_from_db()
        self.assertIsNotNone(self.gudang.first_online_at)
        self.assertEqual(RecorderRun.objects.count(), 1)

    def test_nvr_list_shows_real_status(self):
        _, rows = reports.nvr_rows()
        by = {r["router"]: r for r in rows}
        self.assertEqual(by[1]["status"], "Online")
        self.assertTrue(by[2]["status"].startswith("Offline 2 j 0"), by[2]["status"])
        self.assertEqual(by[9]["status"], "Belum terpasang")
        self.assertIsNone(by[9]["installed"])
        self.assertTrue(by[11]["status"].startswith("Perlu dicek"))
        self.assertFalse(any(r["status"] == "Aktif" for r in rows))

        pdf = self.client.get(reverse("reports"), {"unduh": "nvr"})
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        csv = self.client.get(reverse("reports"), {"unduh": "nvr_csv"}).content.decode()
        self.assertIn("Status saat dicek", csv)
        self.assertIn("Belum terpasang", csv)
        self.assertIn("Perlu dicek", csv)

    def test_offline_report_skips_never_online_sites(self):
        now = timezone.now()
        OfflineEvent.objects.create(site=self.gudang, started_at=now - timedelta(days=3), start_unknown=True)
        OfflineEvent.objects.create(site=self.offline, started_at=now - timedelta(minutes=125))
        period = reports.ReportPeriod(timezone.localdate() - timedelta(days=5), timezone.localdate() + timedelta(days=1),
                                      "rentang")
        data = reports.offline_report_data(period)
        self.assertEqual([r["site"].pk for r in data["ongoing"]], [self.offline.pk])
        self.assertEqual({s.pk for s in data["setup"]}, {self.gudang.pk, self.tatto.pk})
        self.assertEqual(data["site_total"], 2)
        self.assertTrue(reports.offline_report_pdf(period, "adm").startswith(b"%PDF"))
