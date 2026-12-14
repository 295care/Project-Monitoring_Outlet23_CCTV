from datetime import date, timedelta
from io import StringIO

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import reports
from monitoring.models import AuditLog, Maintenance, OfflineEvent, Site
from monitoring.roles import ADMIN, OPERATOR


class ReportTests(TestCase):
    def setUp(self):
        cache.clear()
        call_command("load_sample_data", stdout=StringIO())
        self.admin = User.objects.create_user("adm", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        self.operator = User.objects.create_user("op", password="x-pass-12345")
        self.operator.groups.add(Group.objects.get(name=OPERATOR))
        self.site = Site.objects.get(router_number=1)
        now = timezone.now()
        self.ev = OfflineEvent.objects.create(site=self.site, started_at=now - timedelta(hours=3),
                                              ended_at=now - timedelta(hours=2))
        Maintenance.objects.create(site=self.site, kind="jaringan", note="Kabel LAN diganti", offline_event=self.ev)
        self.open_ev = OfflineEvent.objects.create(site=Site.objects.get(router_number=2),
                                                   started_at=now - timedelta(minutes=50))

    def test_only_admin(self):
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(reverse("reports")).status_code, 403)
        self.assertEqual(self.client.get(reverse("reports"), {"unduh": "nvr"}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("reports")).status_code, 302)

    def test_page_and_nav(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("reports"))
        self.assertContains(r, "Laporan offline NVR")
        self.assertContains(self.client.get(reverse("dashboard")), f'href="{reverse("reports")}"')
        self.client.force_login(self.operator)
        r = self.client.get(reverse("dashboard"))
        self.assertNotContains(r, f'href="{reverse("reports")}"')

    def test_offline_pdf_each_period_and_audit(self):
        self.client.force_login(self.admin)
        today = timezone.localdate().isoformat()
        for p in ("hari", "minggu", "bulan"):
            r = self.client.get(reverse("reports"), {"unduh": "offline", "p": p, "d": today})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r["Content-Type"], "application/pdf")
            self.assertTrue(r.content.startswith(b"%PDF"))
        r = self.client.get(reverse("reports"), {"unduh": "offline", "p": "rentang", "dari": today, "sampai": today})
        self.assertEqual(r["Content-Type"], "application/pdf")
        logs = AuditLog.objects.filter(action="export", user=self.admin)
        self.assertEqual(logs.count(), 4)
        self.assertIn("laporan offline", logs.first().summary)

    def test_bad_range_rejected(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("reports"), {"unduh": "offline", "p": "rentang", "dari": "2026-03-10",
                                                 "sampai": "2026-03-01"})
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "tidak boleh sebelum", status_code=400)
        r = self.client.get(reverse("reports"), {"unduh": "offline", "p": "rentang", "dari": "2024-01-01",
                                                 "sampai": "2026-01-01"})
        self.assertContains(r, "366", status_code=400)
        future = (timezone.localdate() + timedelta(days=40)).isoformat()
        r = self.client.get(reverse("reports"), {"unduh": "offline", "p": "bulan", "d": future})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(AuditLog.objects.filter(action="export").exists())

    def test_report_data(self):
        today = timezone.localdate()
        period = reports.ReportPeriod(today - timedelta(days=1), today + timedelta(days=1), "rentang")
        d = reports.offline_report_data(period)
        self.assertEqual(d["total_count"], 2)
        self.assertEqual(len(d["ongoing"]), 1)
        self.assertEqual(d["top"][0].site.router_number, 1)  # 60 menit > 50 menit
        row = next(e for e in d["events"] if e["site"] == self.site)
        self.assertIn("Kabel LAN diganti", row["reason"])
        self.assertTrue(d["partial"])

    def test_nvr_pdf_and_csv(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("reports"), {"unduh": "nvr"})
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        r = self.client.get(reverse("reports"), {"unduh": "nvr_csv"})
        self.assertEqual(r["Content-Type"], "text/csv; charset=utf-8")
        text = r.content.decode("utf-8-sig")
        self.assertIn("Router,ID site,Outlet,SN NVR", text)
        self.assertIn(f"1,{self.site.site_id},{self.site.name},{self.site.nvr_sn}", text)
        self.assertEqual(AuditLog.objects.filter(action="export").count(), 2)

    def test_archived_sites_left_out_of_nvr_list(self):
        Site.objects.filter(router_number=3).update(closed_on=date(2026, 1, 1))
        ids = [r["router"] for r in reports.nvr_rows()[1]]
        self.assertNotIn(3, ids)
        self.assertIn(1, ids)
