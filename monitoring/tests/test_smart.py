import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, nvr_admin, rekaman, smart
from monitoring.models import AuditLog, HddSample, HddSmart, HddTest, Site
from monitoring.roles import ADMIN, OPERATOR
from monitoring.tests.test_rekaman import storage


def xml(sectors=0, pending=0, temp=38, days=219, self_eval="ok", all_eval="functional", test="ok", percent=0, attrs=None,
        root="SmartTestStatus"):
    if attrs is None:
        attrs = [(5, 100, 100, 36, sectors), (197, 100, 100, 0, pending), (198, 100, 100, 0, 0), (194, 38, 50, 0, 38)]
    rows = "".join(f"<TestResult><attributeID>{a}</attributeID><status>ok</status><flags>3</flags><thresholds>{t}</thresholds>"
                   f"<value>{v}</value><worst>{w}</worst><rawValue>{r}</rawValue></TestResult>" for a, v, w, t, r in attrs)
    empty = "<TestResult><attributeID>0</attributeID><status>illegal</status><rawValue>0</rawValue></TestResult>"
    return (f'<?xml version="1.0"?><{root} version="1.0" xmlns="http://www.hikvision.com/ver20/XMLSchema"><id>1</id>'
            f"<temprature>{temp}</temprature><powerOnDay>{days}</powerOnDay><selfEvaluaingStatus>{self_eval}</selfEvaluaingStatus>"
            f"<allEvaluaingStatus>{all_eval}</allEvaluaingStatus><selfTestPercent>{percent}</selfTestPercent>"
            f"<selfTestStatus>{test}</selfTestStatus><testType>short</testType><TestResultList>{rows}{empty}</TestResultList></{root}>")


def score(hdd_state="normal", **kw):
    return smart.health(HddSmart(**smart.parse_status(xml(**kw))), hdd_state)


class HealthTests(SimpleTestCase):
    def test_mockup_example(self):
        h = score(sectors=391, temp=56, all_eval="badsectors")
        self.assertEqual((h.percent, h.level, h.cap), (60, "weak", ""))
        self.assertEqual(h.cuts, [(35, "391 sektor rusak"), (5, "suhu 56°C")])

    def test_steps_and_limits(self):
        self.assertEqual(score().percent, 100)
        self.assertEqual(score(sectors=1).percent, 90)
        self.assertEqual(score(pending=12, days=4 * 365).percent, 60)
        self.assertEqual(score(sectors=5000, pending=500).percent, 0)
        self.assertEqual(score(all_eval="badsectors").percent, 69)
        for kw in ({"all_eval": "fault"}, {"self_eval": "error"}, {"test": "read_failed"}, {"hdd_state": "error"}):
            self.assertEqual((score(**kw).percent, score(**kw).level), (20, "bad"), kw)

    def test_not_enough_data_is_not_healthy(self):
        self.assertIsNone(score(attrs=[]))
        self.assertIsNone(score(attrs=[(194, 38, 50, 0, 38)]))
        self.assertIsNone(score(hdd_state="missing"))

    def test_parse(self):
        d = smart.parse_status(xml(root="SMARTTestStatus", temp=0))
        self.assertEqual(([a["id"] for a in d["attributes"]], d["temperature"]), ([5, 197, 198, 194], None))
        with self.assertRaises(ValueError):
            smart.parse_status("<html/>")


class Nvr(BaseHTTPRequestHandler):
    code, body, put_code, put_body, seen = 200, "", 200, "<ResponseStatus><statusCode>1</statusCode></ResponseStatus>", []

    def log_message(self, *a):
        pass

    def _send(self, body, code):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        self.seen.append(("GET", self.path, ""))
        self._send(storage("ok") if self.path.endswith("/Storage") else self.body, self.code)

    def do_PUT(self):
        self.seen.append(("PUT", self.path, self.rfile.read(int(self.headers["Content-Length"])).decode()))
        self._send(self.put_body, self.put_code)


class SiteTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = HTTPServer(("127.0.0.1", 0), Nvr)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        super().tearDownClass()

    def setUp(self):
        self.now = timezone.now()
        self.site = Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1, nvr_host="192.168.31.100",
                                        probe_target=f"127.0.0.1:{self.srv.server_port}", channel_capacity=4, channel_check=True)
        Site.objects.update(created_at=self.now - timedelta(days=1))
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[channels.Channel(1, True, name="Kasir")]), now=self.now)
        rekaman.save(self.site, rekaman.ReadResult(state="normal", hdds=rekaman.parse_storage(storage("ok")),
                                                   channels={1: ("recording", "")}), self.now)
        Nvr.seen = []

    def nvr(self, **kw):
        return mock.patch.multiple(Nvr, **{"body": xml(), **kw})

    def save(self, at=None, **kw):
        return smart.save(self.site, smart.SmartResult("ok", "1", smart.parse_status(xml(**kw))), at or self.now)

    def login(self, role):
        u = User.objects.create_user(role.lower(), password="x-pass-12345")
        u.groups.add(Group.objects.get(name=role))
        self.client.force_login(u)
        return u

    def start(self, **kw):
        return self.client.post(reverse("site_hdd_test", args=[self.site.pk]),
                                {"kind": "short", "username": "admin", "password": "Rahasia-99", **kw}, follow=True)

    def test_read_states(self):
        addr = self.site.probe_target
        for kw, want in (({}, "ok"), ({"code": 403}, "no_access"), ({"code": 404}, "unsupported"), ({"body": "<x/>"}, "unknown"),
                         ({"body": xml(attrs=[])}, "unknown")):
            with self.nvr(**kw):
                self.assertEqual(smart.read(addr, ("m", "p"), "1").state, want)
        self.assertEqual(Nvr.seen[0][1], "/ISAPI/ContentMgmt/Storage/hdd/1/SMARTTest/status")
        self.assertEqual(smart.read("127.0.0.1:1", ("m", "p"), "1").state, "failed")

    def test_schedule(self):
        reader = mock.Mock(side_effect=lambda *a: smart.SmartResult("ok", "1", smart.parse_status(xml(test="progress", percent=40))))
        self.assertEqual(smart.check_all(("m", "p"), reader=reader, now=self.now), 0)   # belum diaktifkan
        call_command("cek_rekaman", smart=True, aktifkan=["1"], stdout=StringIO())
        self.assertEqual((smart.scope(), rekaman.scope()), ({1}, set()))
        for minutes in (0, 5):
            smart.check_all(("m", "p"), reader=reader, now=self.now + timedelta(minutes=minutes))
        self.assertEqual(reader.call_count, 1)
        HddTest.objects.create(site=self.site, kind="short", started_at=self.now)
        smart.check_all(("m", "p"), reader=reader, now=self.now + timedelta(minutes=10))   # tes berjalan: baca tiap 5 menit
        self.assertEqual((reader.call_count, HddTest.objects.get().percent), (2, 40))
        smart.set_scope(set())
        smart.check_all(("m", "p"), reader=reader, now=self.now + timedelta(minutes=14))   # hasil tes tetap ditunggu
        self.assertEqual(reader.call_count, 3)

    def test_failed_read_keeps_last_data(self):
        self.save(sectors=20)
        row = smart.save(self.site, smart.SmartResult("no_access", "1"), self.now + timedelta(hours=6))
        self.assertEqual((row.state, row.read_at, smart.count(row.attributes, 5)), ("no_access", self.now, 20))

    def test_growth_and_replaced_disk(self):
        self.save(at=self.now - timedelta(days=5), sectors=379, days=214)
        row = self.save(sectors=391)
        self.assertEqual(smart.sector_growth(self.site, row), {"n": 12, "days": 5})
        row = self.save(at=self.now + timedelta(days=1), sectors=0, days=1)
        self.assertIsNone(smart.sector_growth(self.site, row))
        self.assertEqual(HddSample.objects.count(), 1)

    def test_list_puts_failing_disk_in_its_own_category(self):
        self.save(sectors=391, temp=56, all_eval="badsectors")
        self.login(OPERATOR)
        r = self.client.get(reverse("recording_page") + "?f=mulai")
        for text in ("MULAI RUSAK", "60%", "56°C", "391 sektor rusak"):
            self.assertContains(r, text)
        self.assertNotContains(self.client.get(reverse("recording_page") + "?f=normal"), "Muntilan</a>")
        rekaman.save(self.site, rekaman.ReadResult(state="normal", channels={1: ("no_schedule", "")}), self.now)
        _, counts = rekaman.overview([self.site], None)
        self.assertEqual((counts["mulai"], counts["kamera"], counts["normal"]), (1, 1, 0))

    def test_detail_page(self):
        url = reverse("site_hdd", args=[self.site.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.login(OPERATOR)
        self.assertContains(self.client.get(url), "Pembacaan otomatis belum diaktifkan")
        self.save(sectors=391, temp=56)
        r = self.client.get(url)
        self.assertContains(r, "391 sektor rusak")
        self.assertContains(r, "Reallocated Sector Count")
        self.assertNotContains(r, "Mulai tes hardisk")
        self.assertEqual(self.start().status_code, 403)
        smart.save(self.site, smart.SmartResult("no_access", "1"), self.now)
        self.assertContains(self.client.get(url), "belum punya izin membaca detail hardisk")

    def test_refresh_is_throttled(self):
        self.login(OPERATOR)
        url = reverse("site_hdd_refresh", args=[self.site.pk])
        with self.nvr(), mock.patch("monitoring.channels.credentials", return_value=("monitor", "x")):
            self.assertContains(self.client.post(url, follow=True), "dibaca ulang")
            self.assertContains(self.client.post(url, follow=True), "Baru saja dibaca")
        self.assertEqual(len(Nvr.seen), 1)

    def test_start_test_and_result(self):
        self.login(ADMIN)
        with self.nvr(body=xml(test="ok")):
            self.assertContains(self.start(), "Tes singkat dimulai")
            self.assertContains(self.start(), "masih berjalan")
        puts = [s for s in Nvr.seen if s[0] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][1], "/ISAPI/ContentMgmt/Storage/hdd/1/SMARTTest/start")
        self.assertIn("<testType>short</testType>", puts[0][2])
        test = HddTest.objects.get()
        self.assertEqual(test.status, "running")   # "ok" milik tes sebelumnya tidak dianggap hasil tes ini
        self.save(at=test.started_at + timedelta(minutes=5), test="read_failed")
        test.refresh_from_db()
        self.assertEqual((test.status, test.finished_at is not None), ("failed", True))
        self.assertNotIn("Rahasia-99", str(list(AuditLog.objects.values())))

    def test_start_rejected_or_refused(self):
        self.login(ADMIN)
        with self.nvr(put_code=401):
            for _ in range(4):
                r = self.start()
        self.assertContains(r, "3 kali ditolak")
        self.assertEqual(sum(s[0] == "PUT" for s in Nvr.seen), 3)
        AuditLog.objects.all().delete()
        busy = "<ResponseStatus><statusCode>2</statusCode><subStatusCode>deviceBusy</subStatusCode></ResponseStatus>"
        for code in (503, 200):
            with self.nvr(put_code=code, put_body=busy):
                self.assertContains(self.start(), "sedang sibuk")
        self.assertFalse(HddTest.objects.exists())

    def test_unread_result_ends(self):
        HddTest.objects.create(site=self.site, kind="short", started_at=self.now - timedelta(hours=3))
        smart.save(self.site, smart.SmartResult("no_access", "1"), self.now)
        self.assertEqual(HddTest.objects.get().status, "unread")

    def test_command_shows_health(self):
        out = StringIO()
        with self.nvr(body=xml(sectors=391)), mock.patch("monitoring.channels.credentials", return_value=("m", "p")):
            call_command("cek_rekaman", "1", smart=True, mentah=True, stdout=out)
        self.assertIn("Kesehatan: 65%", out.getvalue())
        self.assertIn("SmartTestStatus", out.getvalue())
        self.assertFalse(HddSmart.objects.exists())


class FakeNvr:
    """NVR tiruan untuk izin: need = izin yang dibutuhkan supaya S.M.A.R.T. terbaca akun monitor."""

    def __init__(self, need, admin_ok=True, restore_ok=True):
        self.need, self.admin_ok, self.restore_ok = need, admin_ok, restore_ok
        self.perm = ("<UserPermission><id>2</id><userID>2</userID><remotePermission><preview>true</preview>"
                     "<logOrStateCheck>false</logOrStateCheck><parameterConfig>false</parameterConfig>"
                     "</remotePermission></UserPermission>")
        self.puts = []

    def request(self, opener, url, method="GET", body=None):
        if url.endswith("/SMARTTest/status"):
            if opener == "monitor" and f"<{self.need}>true" not in self.perm:
                raise nvr_admin.NvrError("HTTP 403: lowPrivilege")
            return "<x/>"
        assert opener == "admin"
        if not self.admin_ok:
            raise nvr_admin.AdminRejected()
        if method == "PUT":
            if not self.restore_ok and self.puts:
                raise nvr_admin.NvrError("HTTP 500")
            self.puts.append(body)
            self.perm = body
            return ""
        if url.endswith("/users"):
            return "<UserList><User><id>2</id><userName>monitor</userName><userLevel>Viewer</userLevel></User></UserList>"
        return self.perm if url.endswith("/2") else f"<UserPermissionList>{self.perm}</UserPermissionList>"


class AccessTests(TestCase):
    def fix(self, nvr, diagnose=True):
        with (mock.patch("monitoring.nvr_admin._request", nvr.request),
              mock.patch("monitoring.channels._opener", lambda base, creds: creds[0])):
            return nvr_admin.fix_smart_access("203.0.113.1:80", ("admin", "p"), ("monitor", "x"), smart.status_path("1"), diagnose)

    def test_log_permission_is_kept_when_it_helps(self):
        nvr = FakeNvr("logOrStateCheck")
        res = self.fix(nvr)
        self.assertEqual((res.ok, res.changed, len(nvr.puts)), (True, True, 1))
        self.assertIn("<parameterConfig>false", nvr.perm)
        self.assertEqual((self.fix(nvr).ok, len(nvr.puts)), (True, 1))   # sudah bisa: tidak diubah lagi

    def test_config_permission_is_only_tested_and_restored(self):
        nvr = FakeNvr("parameterConfig")
        before = nvr.perm
        res = self.fix(nvr)
        self.assertEqual((res.ok, res.changed, nvr.perm), (False, False, before))
        self.assertIn("ubah pengaturan: BISA", res.message)
        self.assertIn("akun admin: BISA", res.message)
        nvr = FakeNvr("parameterConfig")
        self.fix(nvr, diagnose=False)
        self.assertFalse(any("<parameterConfig>true" in p for p in nvr.puts))

    def test_failed_restore_is_reported(self):
        self.assertIn("GAGAL dikembalikan", self.fix(FakeNvr("parameterConfig", restore_ok=False)).message)

    def test_command_stops_after_three_rejects(self):
        for n in range(1, 6):
            Site.objects.create(site_id=f"S23-{n:03}", name=f"Site {n}", router_number=n, nvr_host=f"192.168.31.{n}",
                                probe_target=f"203.0.113.{n}:80", channel_capacity=4, channel_check=True)
        out = StringIO()
        with (mock.patch("monitoring.nvr_admin._request", FakeNvr("x", admin_ok=False).request),
              mock.patch("monitoring.channels._opener", lambda base, creds: creds[0]),
              mock.patch("monitoring.channels.credentials", return_value=("monitor", "x")),
              mock.patch("getpass.getpass", return_value="Rahasia-99")):
            call_command("cek_rekaman", smart=True, izin=True, stdout=out)
        self.assertIn("[3/5] GAGAL", out.getvalue())
        self.assertNotIn("[4/5]", out.getvalue())
        self.assertNotIn("Rahasia-99", out.getvalue())
