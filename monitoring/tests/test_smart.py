import json
import tempfile
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, nvr_admin, rekaman, smart
from monitoring.models import AuditLog, HddSample, HddSmart, HddTest, Site
from monitoring.roles import ADMIN, OPERATOR
from monitoring.services import dashboard_payload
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
                self.assertEqual(smart.read_site(addr, ("a", "p"), "1").state, want)
        self.assertEqual(Nvr.seen[0][1], "/ISAPI/ContentMgmt/Storage/hdd/1/SMARTTest/status")
        self.assertEqual(smart.read_site("127.0.0.1:1", ("a", "p"), "1").state, "failed")
        with self.nvr(code=401), self.assertRaises(nvr_admin.AdminRejected):
            smart.read_site(addr, ("a", "p"), "1")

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

    def test_dashboard_shows_disk_below_half(self):
        for kw, problem in (({"sectors": 391}, False), ({"sectors": 391, "pending": 1}, False), ({"sectors": 1000}, True),
                            ({"all_eval": "fault"}, True)):
            self.save(**kw)
            d = dashboard_payload()
            rec = d["sites"][0]["rec"]
            self.assertEqual((rec["problem"], d["counts"]["rec"], d["counts"]["rec_hdd"]), (problem, int(problem), int(problem)), kw)
        self.assertEqual((rec["hdd"], rec["hdd_weak"]["bad"]), ("HDD kesehatan 20%", True))

    def test_list_names_dead_camera(self):
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[channels.Channel(1, False, name="Kasir")]), now=self.now)
        channels.ChannelStatus.objects.update(online=False, rec_state="cam_down")
        rows, counts = rekaman.overview([self.site], None)
        self.assertEqual((rows[0]["s"]["reasons"], counts["kamera"]), (["CH1 Kasir: kamera mati"], 0))

    def test_detail_page(self):
        url = reverse("site_hdd", args=[self.site.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.login(OPERATOR)
        self.assertContains(self.client.get(url), "Minta Admin untuk membacanya")
        self.save(sectors=391, temp=56)
        r = self.client.get(url)
        self.assertContains(r, "391 sektor rusak")
        self.assertContains(r, "Reallocated Sector Count")
        self.assertNotContains(r, "Mulai tes hardisk")
        self.assertEqual(self.start().status_code, 403)
        smart.save(self.site, smart.SmartResult("no_access", "1"), self.now)
        self.assertContains(self.client.get(url), "tidak punya izin membaca detail hardisk")

    def test_refresh_needs_admin_password(self):
        url = reverse("site_hdd_refresh", args=[self.site.pk])
        data = {"username": "admin", "password": "Rahasia-99"}
        self.login(OPERATOR)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.login(ADMIN)
        with self.nvr(body=xml(sectors=20)):
            self.assertContains(self.client.post(url, {"username": "admin"}, follow=True), "Isi username dan password")
            self.assertEqual(Nvr.seen, [])
            self.assertContains(self.client.post(url, data, follow=True), "dibaca ulang")
        self.assertEqual(smart.health(HddSmart.objects.get()).percent, 80)
        with self.nvr(code=401):
            for _ in range(4):
                r = self.client.post(url, data, follow=True)
        self.assertContains(r, "3 kali ditolak")
        self.assertEqual(HddSmart.objects.get().state, "ok")   # password salah tidak menghapus data

    def test_start_test_and_result(self):
        self.login(ADMIN)
        with self.nvr(body=xml(test="ok")):
            self.assertContains(self.start(), "Tes singkat dimulai")
        self.assertEqual([s[0] for s in Nvr.seen], ["GET", "PUT"])
        self.assertEqual(Nvr.seen[1][1], "/ISAPI/ContentMgmt/Storage/hdd/1/SMARTTest/start")
        self.assertIn("<testType>short</testType>", Nvr.seen[1][2])
        test = HddTest.objects.get()
        self.save(at=test.started_at + timedelta(seconds=20), test="ok")
        self.assertEqual(HddTest.objects.get().status, "running")   # "ok" milik tes sebelumnya
        with self.nvr(body=xml(test="progress", percent=40)):
            self.assertContains(self.start(), "masih berjalan di NVR")
        self.assertEqual((HddTest.objects.get().percent, sum(s[0] == "PUT" for s in Nvr.seen)), (40, 1))
        self.save(at=test.started_at + timedelta(minutes=5), test="read_failed")
        test.refresh_from_db()
        self.assertEqual((test.status, test.finished_at is not None), ("failed", True))
        self.assertNotIn("Rahasia-99", str(list(AuditLog.objects.values())))

    def test_start_rejected_or_refused(self):
        self.login(ADMIN)
        with self.nvr(code=401):
            for _ in range(4):
                r = self.start()
        self.assertContains(r, "3 kali ditolak")
        self.assertEqual([s[0] for s in Nvr.seen], ["GET"] * 3)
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

    def command(self, *args, **kw):
        out = StringIO()
        with mock.patch("getpass.getpass", return_value="Rahasia-99"):
            call_command("cek_rekaman", *args, smart=True, stdout=out, **kw)
        self.assertNotIn("Rahasia-99", out.getvalue())
        return out.getvalue()

    def test_command_reads_and_saves(self):
        with self.nvr(body=xml(sectors=391)):
            out = self.command("1", mentah=True)
        self.assertIn("kesehatan 65%", out)
        self.assertIn("SmartTestStatus", out)
        self.assertEqual(HddSmart.objects.get().state, "ok")
        with self.assertRaises(CommandError):
            self.command(aktifkan=["semua"])

    def daily(self, folder=None, saved_at=0):
        out = StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "nvr-admin").write_text(json.dumps({"user": "admin", "password": "Rahasia-99", "routers": {"19": "Lain-88"},
                                                                "saved_at": saved_at}))
            with mock.patch.dict("os.environ", {"CREDENTIALS_DIRECTORY": folder or tmp}):
                call_command("cek_rekaman", smart=True, harian=True, stdout=out)
        self.assertNotIn("Rahasia-99", out.getvalue())
        return out.getvalue()

    def test_daily_reads_once_a_day_and_retries_only_lost_connections(self):
        failed, ok = smart.SmartResult("failed", "1"), smart.SmartResult("ok", "1", smart.parse_status(xml()))
        with mock.patch("monitoring.smart.read_site", side_effect=[failed, ok]) as read:
            self.assertIn("tidak bisa dihubungi", self.daily())
            self.assertIn("Terbaca: 1 NVR", self.daily())
            self.assertIn("sudah terbaca hari ini", self.daily())
        self.assertEqual(read.call_count, 2)
        self.assertEqual(read.call_args.args[1], ("admin", "Rahasia-99"))
        Site.objects.update(router_number=19)
        HddSmart.objects.update(read_at=self.now - timedelta(days=1), tried_at=self.now - timedelta(days=1))
        with mock.patch("monitoring.smart.read_site", side_effect=nvr_admin.AdminRejected) as read:
            self.daily()
            self.daily()
        self.assertEqual((read.call_count, read.call_args.args[1][1]), (1, "Lain-88"))   # ditolak: sekali sehari
        row = HddSmart.objects.get()
        self.assertEqual((row.state, smart.count(row.attributes, 5)), ("rejected", 0))   # data lama tetap ada
        with mock.patch("monitoring.smart.read_site", side_effect=[ok]):
            self.assertIn("Terbaca: 1 NVR", self.daily(saved_at=row.tried_at.timestamp() + 1))   # password baru disimpan

    def test_daily_skips_offline_and_needs_saved_password(self):
        channels.ChannelPoll.objects.update(ok=False)
        with mock.patch("monitoring.smart.read_site", side_effect=AssertionError):
            self.daily()
        with self.assertRaises(CommandError):
            self.daily(folder="/tidak-ada")

    def test_command_stops_when_password_is_wrong(self):
        for n in range(2, 7):
            site = Site.objects.create(site_id=f"S23-{n:03}", name=f"Site {n}", router_number=n, nvr_host=f"192.168.31.{n}",
                                       probe_target=f"203.0.113.{n}:80", channel_capacity=4, channel_check=True)
            rekaman.save(site, rekaman.ReadResult(state="normal", hdds=rekaman.parse_storage(storage("ok"))), self.now)
        with mock.patch("monitoring.smart.read_site", side_effect=nvr_admin.AdminRejected) as read:
            out = self.command()
        self.assertIn("Dihentikan", out)
        self.assertEqual(read.call_count, 3)
