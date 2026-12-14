from io import StringIO
from pathlib import Path

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from monitoring.models import AuditLog, NvrRecord, Site
from monitoring.roles import ADMIN, OPERATOR, VIEWER

FIXTURE = Path(__file__).parent / "fixtures" / "sites.csv"


@override_settings(STATUS_SOURCE="sample", SAMPLE_PROMETHEUS_DOWN=False)
class ViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.operator = User.objects.create_user("op", password="x-pass-12345")
        self.operator.groups.add(Group.objects.get(name=OPERATOR))
        self.admin = User.objects.create_user("adm", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        self.viewer = User.objects.create_user("vw", password="x-pass-12345")
        self.viewer.groups.add(Group.objects.get(name=VIEWER))
        self.nobody = User.objects.create_user("nobody", password="x-pass-12345")
        call_command("load_sample_data", stdout=StringIO())

    def test_login_required(self):
        r = self.client.get(reverse("dashboard"))
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("login"), r["Location"])

    def test_user_without_role_forbidden(self):
        self.client.force_login(self.nobody)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 403)

    def test_viewer_sees_dashboard_not_sites(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)
        self.assertEqual(self.client.get(reverse("wall")).status_code, 200)
        self.assertEqual(self.client.get(reverse("site_list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("site_create")).status_code, 403)
        self.assertFalse(self.client.get(reverse("status_api")).json()["can_note"])

    def test_operator_edits_site_data_but_not_admin_actions(self):
        self.client.force_login(self.operator)
        self.assertEqual(self.client.get(reverse("site_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("site_create")).status_code, 403)
        self.assertEqual(self.client.get(reverse("settings_reasons")).status_code, 403)
        self.assertEqual(self.client.get(reverse("settings_users")).status_code, 403)
        site = Site.objects.filter(is_active=True).first()
        self.assertEqual(self.client.post(reverse("site_close", args=[site.pk]), {}).status_code, 403)
        r = self.client.post(reverse("site_edit", args=[site.pk]),
                             {"camera_count": 1, "channel_capacity": site.channel_capacity or 4,
                              "notes": "kamera dikurangi", "nvr_host": "192.168.250.250"})
        self.assertEqual(r.status_code, 302)
        site.refresh_from_db()
        self.assertEqual(site.camera_count, 1)
        self.assertNotEqual(site.nvr_host, "192.168.250.250")  # operator tidak bisa ubah alamat
        self.assertTrue(self.client.get(reverse("status_api")).json()["can_note"])

    def test_status_api_counts(self):
        self.client.force_login(self.operator)
        data = self.client.get(reverse("status_api")).json()
        c = data["counts"]
        active = Site.objects.filter(is_active=True).count()
        self.assertEqual(c["online"] + c["offline"] + c["known"] + c["unknown"] + c["needs_check"]
                         + c["not_installed"], active)
        self.assertEqual(c["total"], active - c["not_installed"])
        # data contoh: "Internet belum ready" -> diketahui; "Menunggu teknisi" dan catatan lewat -> tetap Offline
        self.assertEqual(c["known"], 1)
        notes = [r["note"] for r in data["sites"] if r["note"]]
        self.assertEqual(len(notes), 3)
        self.assertTrue(any(n["expired"] for n in notes))
        self.assertEqual(c["not_installed"], 1)  # router 157: site baru tanpa SN dan alamat publik
        self.assertEqual(c["inactive"], Site.objects.filter(is_active=False).count())
        self.assertGreater(c["offline"], 0)
        for row in data["sites"]:
            self.assertEqual(row["live_view_url"] is not None, row["status"] == "online")
            if row["live_view_url"]:
                self.assertNotIn("@", row["live_view_url"])

    def test_admin_creates_site(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse("site_create"), {
            "name": "Uji Baru", "router_number": 160, "nvr_host": "172.16.5.100", "nvr_port": 80,
            "nvr_sn": "uji 160", "camera_count": 3, "channel_capacity": 4, "is_active": "on",
        })
        site = Site.objects.get(router_number=160)
        self.assertRedirects(r, reverse("site_detail", args=[site.pk]))
        self.assertEqual(site.site_id, "S23-160")
        self.assertEqual(site.nvr_sn, "UJI160")
        self.assertTrue(AuditLog.objects.filter(site=site, action="create", user=self.admin).exists())
        self.assertEqual(site.nvr_history.count(), 1)
        cache.clear()
        data = self.client.get(reverse("status_api")).json()
        row = next(s for s in data["sites"] if s["router"] == 160)
        self.assertEqual(row["status"], "unknown")

    def test_create_rejects_duplicate_target_and_bad_network(self):
        self.client.force_login(self.admin)
        existing = Site.objects.first()
        r = self.client.post(reverse("site_create"), {
            "name": "Ganda", "router_number": 170, "nvr_host": existing.nvr_host, "nvr_port": existing.nvr_port,
            "is_active": "on",
        })
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "sudah dipakai")
        r = self.client.post(reverse("site_create"), {
            "name": "Luar", "router_number": 171, "nvr_host": "8.8.8.8", "nvr_port": 80, "is_active": "on",
        })
        self.assertContains(r, "di luar jaringan")
        self.assertFalse(Site.objects.filter(router_number__in=[170, 171]).exists())

    def test_edit_cannot_change_sn_and_logs_changes(self):
        self.client.force_login(self.admin)
        site = Site.objects.exclude(nvr_sn="").first()
        old_sn = site.nvr_sn
        r = self.client.post(reverse("site_edit", args=[site.pk]), {
            "name": "Nama Baru", "router_number": site.router_number, "nvr_host": site.nvr_host,
            "nvr_port": site.nvr_port, "nvr_sn": "COBA-GANTI", "camera_count": site.camera_count,
            "channel_capacity": site.channel_capacity, "is_active": "on",
        })
        self.assertEqual(r.status_code, 302)
        site.refresh_from_db()
        self.assertEqual(site.name, "Nama Baru")
        self.assertEqual(site.nvr_sn, old_sn)
        log = AuditLog.objects.get(site=site, action="update")
        self.assertIn("name", log.changes)

    def test_swap_nvr(self):
        self.client.force_login(self.admin)
        site = Site.objects.exclude(nvr_sn="").first()
        old_sn = site.nvr_sn
        r = self.client.post(reverse("site_swap_nvr", args=[site.pk]), {
            "sn": "BARU0001", "channel_capacity": 8, "camera_count": 6, "reason": "kapasitas", "note": "tambah 2 kamera",
        })
        self.assertEqual(r.status_code, 302)
        site.refresh_from_db()
        self.assertEqual((site.nvr_sn, site.channel_capacity, site.camera_count), ("BARU0001", 8, 6))
        old = NvrRecord.objects.get(site=site, sn=old_sn)
        self.assertIsNotNone(old.removed_at)
        self.assertTrue(AuditLog.objects.filter(site=site, action="nvr_swap").exists())

    def test_swap_rejects_sn_of_other_site_and_overcapacity(self):
        self.client.force_login(self.admin)
        a, b = Site.objects.exclude(nvr_sn="")[:2]
        r = self.client.post(reverse("site_swap_nvr", args=[a.pk]), {
            "sn": b.nvr_sn, "channel_capacity": 4, "camera_count": 9, "reason": "rusak",
        })
        self.assertEqual(r.status_code, 400)
        self.assertContains(r, "sudah terpasang", status_code=400)
        self.assertContains(r, "melebihi kapasitas", status_code=400)


class ImportTests(TestCase):
    def test_dry_run_does_not_save(self):
        out = StringIO()
        call_command("import_sites", str(FIXTURE), stdout=out)
        self.assertEqual(Site.objects.count(), 0)
        self.assertIn("SIMULASI", out.getvalue())

    def test_commit(self):
        out = StringIO()
        call_command("import_sites", str(FIXTURE), "--commit", stdout=out)
        text = out.getvalue()
        self.assertEqual(Site.objects.count(), 4)  # router 4 di luar jaringan dilewati
        self.assertIn("baris 5 R4: dilewati", text)
        self.assertEqual(Site.objects.get(router_number=3).nvr_sn, "")  # SN ganda dikosongkan
        self.assertFalse(Site.objects.get(router_number=5).is_active)
        # impor ulang mencocokkan lewat ID site, bukan nama
        call_command("import_sites", str(FIXTURE), "--commit", stdout=StringIO())
        self.assertEqual(Site.objects.count(), 4)
        self.assertEqual(Site.objects.filter(name="Contoh Satu").count(), 2)


class ImportSheetFormatTests(TestCase):
    """Format sheet Data CCTV Outlet 23: kolom kosong di kiri, 'Router N', 'SN : ...', IP Publik IP:port."""

    def test_sheet_headers_and_values(self):
        path = FIXTURE.parent / "sites_sheet.csv"
        call_command("import_sites", str(path), "--commit", stdout=StringIO())
        self.assertEqual(Site.objects.count(), 3)
        s1 = Site.objects.get(router_number=1)
        self.assertEqual(s1.name, "Contoh Satu")
        self.assertEqual(s1.nvr_sn, "AF1470001")
        self.assertEqual(s1.probe_target, "203.0.113.5:3881")
        self.assertEqual(s1.live_view_url, "http://203.0.113.5:3881/")
        self.assertEqual(s1.camera_count, 4)
        self.assertEqual(s1.notes, "")
        self.assertTrue(s1.is_active)
        s2 = Site.objects.get(router_number=2)
        self.assertEqual(s2.nvr_sn, "D9460002")
        self.assertTrue(s2.is_active)  # offline tetap dipantau
        s3 = Site.objects.get(router_number=3)
        self.assertFalse(s3.is_active)
        self.assertEqual(s3.inactive_reason, "Unit Hilang")


class PrometheusViewTests(TestCase):
    """Dashboard dan Kelola Site saat sumber status Prometheus (dengan klien tiruan)."""

    def setUp(self):
        from unittest import mock

        from monitoring import status as st
        from monitoring.tests.test_status import CFG, FakeClient, vec

        cache.clear()
        self.admin = User.objects.create_user("adm", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        Site.objects.create(site_id="S23-001", name="A", router_number=1, nvr_host="192.168.31.100")
        Site.objects.create(site_id="S23-002", name="B", router_number=2, nvr_host="192.168.32.100")
        client = FakeClient({"probe_success": [
            vec("http://192.168.31.100", "1", mode="alert"), vec("http://10.1.1.1", "1", mode="observe"),
        ]})
        source = st.PrometheusSource(client=client, cfg=CFG)
        patcher = mock.patch.object(st, "get_source", return_value=source)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(cache.clear)

    def test_payload_targets(self):
        self.client.force_login(self.admin)
        data = self.client.get(reverse("status_api")).json()
        self.assertEqual(data["source"], "prometheus")
        self.assertEqual(data["targets"]["total"], 2)
        self.assertEqual(data["targets"]["by_group"], {"alert": 1, "observe": 1})
        self.assertEqual(data["targets"]["unmatched"], 1)
        self.assertNotIn("10.1.1.1", str(data["targets"]))  # alamat hanya untuk admin di Kelola Site

    def test_site_list_shows_target_findings(self):
        self.client.force_login(self.admin)
        html = self.client.get(reverse("site_list")).content.decode()
        self.assertIn("2 alamat web NVR dipantau; 1 cocok dengan inventaris.", html)
        self.assertNotIn("Prometheus", html)
        self.assertIn("http://10.1.1.1", html)
        self.assertIn("1 site aktif di inventaris belum terpantau", html)


class ImportProbeTests(TestCase):
    def write_csv(self, text):
        import tempfile
        f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8")
        f.write(text)
        f.close()
        self.addCleanup(Path(f.name).unlink)
        return f.name

    def test_probe_column_from_sheet(self):
        path = self.write_csv("Router,Nama Outlet,IP NVR,IP Publik,Port Publik\n"
                              "1,A,192.168.31.100,203.0.113.10,3881\n"
                              "2,B,192.168.32.100,203.0.113.10,3881\n")
        out = StringIO()
        call_command("import_sites", path, "--commit", stdout=out)
        self.assertEqual(Site.objects.get(router_number=1).probe_target, "203.0.113.10:3881")
        self.assertEqual(Site.objects.get(router_number=2).probe_target, "")  # duplikat dikosongkan
        self.assertIn("alamat probe dikosongkan", out.getvalue())

    def test_probe_default_from_router_number(self):
        path = self.write_csv("Router,Nama Outlet,IP NVR\n1,A,192.168.31.100\n12,B,192.168.42.100\n")
        out = StringIO()
        call_command("import_sites", path, "--commit", "--probe-gateway", "203.0.113.10",
                     "--probe-port-base", "3880", stdout=out)
        self.assertEqual(Site.objects.get(router_number=1).probe_target, "203.0.113.10:3881")
        self.assertEqual(Site.objects.get(router_number=12).probe_target, "203.0.113.10:3892")
        self.assertIn("2 alamat probe dari rumus bawaan", out.getvalue())
