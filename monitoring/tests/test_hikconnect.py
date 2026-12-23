import threading
from datetime import timedelta
from http.server import HTTPServer

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, hikconnect
from monitoring.models import HikConnectEvent, HikConnectStatus, Site
from monitoring.roles import ADMIN, OPERATOR

from .test_channels import FakeNvr

EZVIZ_ON = """<?xml version="1.0" encoding="UTF-8"?>
<EZVIZ version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<enabled>true</enabled>
<registerStatus>true</registerStatus>
<serverAddress><addressingFormatType>hostname</addressingFormatType><hostName>litedev.sgp.hik-connect.com</hostName></serverAddress>
<verificationCode>ABCDEF</verificationCode>
</EZVIZ>"""
EZVIZ_OFF = EZVIZ_ON.replace("<registerStatus>true", "<registerStatus>false")
EZVIZ_DISABLED = EZVIZ_ON.replace("<enabled>true", "<enabled>false")


class ParseTests(TestCase):
    def test_parse(self):
        self.assertEqual(hikconnect.parse(EZVIZ_ON), ("online", "litedev.sgp.hik-connect.com"))
        self.assertEqual(hikconnect.parse(EZVIZ_OFF)[0], "offline")
        self.assertEqual(hikconnect.parse(EZVIZ_DISABLED)[0], "disabled")


class PollTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = HTTPServer(("127.0.0.1", 0), FakeNvr)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addr = f"127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        FakeNvr.ezviz, FakeNvr.ezviz_code = None, 404
        super().tearDownClass()

    def poll(self):
        return channels.poll_nvr(self.addr, ("monitor", "Rahasia-123"))

    def test_reads_status_with_cameras(self):
        FakeNvr.ezviz = EZVIZ_ON
        res = self.poll()
        self.assertTrue(res.ok)
        self.assertEqual(res.hik, ("online", "litedev.sgp.hik-connect.com"))

    def test_forbidden_is_no_access_and_not_a_login_failure(self):
        FakeNvr.ezviz, FakeNvr.ezviz_code = None, 403
        res = self.poll()
        self.assertTrue(res.ok)
        self.assertFalse(res.auth_rejected)
        self.assertEqual(res.hik, ("no_access", ""))

    def test_not_supported(self):
        FakeNvr.ezviz, FakeNvr.ezviz_code = None, 404
        self.assertEqual(self.poll().hik, ("unsupported", ""))


class SaveAndPageTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1,
                                        nvr_host="192.168.31.100", probe_target="203.0.113.10:3881",
                                        channel_capacity=4, channel_check=True)
        self.other = Site.objects.create(site_id="S23-002", name="Magelang", router_number=2,
                                         nvr_host="192.168.31.101", probe_target="203.0.113.11:3881")

    def save(self, state, now):
        res = channels.PollResult(ok=True, channels=[], hik=(state, "litedev.sgp.hik-connect.com"))
        channels.save_result(self.site, res, now=now)

    def login(self, role):
        u = User.objects.create_user(role.lower(), password="x-pass-12345")
        u.groups.add(Group.objects.get(name=role))
        self.client.force_login(u)

    def test_offline_history_opens_and_closes(self):
        t0 = timezone.now() - timedelta(minutes=15)
        self.save("online", t0)
        self.save("offline", t0 + timedelta(minutes=5))
        self.save("offline", t0 + timedelta(minutes=10))
        self.assertEqual(HikConnectEvent.objects.count(), 1)
        row = HikConnectStatus.objects.get()
        self.assertEqual((row.state, row.since), ("offline", t0 + timedelta(minutes=5)))
        self.save("online", t0 + timedelta(minutes=15))
        self.assertIsNotNone(HikConnectEvent.objects.get().ended_at)

    def test_failed_poll_keeps_last_status(self):
        self.save("online", timezone.now())
        channels.save_result(self.site, channels.PollResult(ok=False, error="NVR tidak bisa dihubungi"))
        self.assertEqual(HikConnectStatus.objects.get().state, "online")

    def test_admin_page_lists_and_filters(self):
        self.save("offline", timezone.now())
        self.login(ADMIN)
        r = self.client.get(reverse("platform_access"))
        self.assertContains(r, "Muntilan")
        self.assertContains(r, "Magelang")
        self.assertContains(r, "Belum dicek")
        self.assertContains(r, "litedev.sgp.hik-connect.com")
        self.assertNotContains(r, "ABCDEF")
        r = self.client.get(reverse("platform_access") + "?f=offline")
        self.assertContains(r, "Muntilan")
        self.assertNotContains(r, "Magelang</a>")
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "Hik-Connect (Akses Platform)")

    def test_operator_cannot_open(self):
        self.login(OPERATOR)
        r = self.client.get(reverse("platform_access"))
        self.assertIn(r.status_code, (302, 403))
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertNotContains(r, "Hik-Connect (Akses Platform)")
        r = self.client.get(reverse("site_list"))
        self.assertNotContains(r, reverse("platform_access"))


class CodeTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1,
                                        nvr_host="192.168.31.100", probe_target="203.0.113.10:3881",
                                        channel_check=True)
        self.admin = User.objects.create_user("adm", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        self.client.force_login(self.admin)

    def test_parse_and_rules(self):
        self.assertEqual(hikconnect.code_from_xml(EZVIZ_ON), "ABCDEF")
        self.assertEqual(hikconnect.code_from_xml(EZVIZ_ON.replace("ABCDEF", "******")), "")
        self.assertEqual(hikconnect.code_from_xml(EZVIZ_ON.replace("<verificationCode>ABCDEF</verificationCode>", "")), "")
        self.assertTrue(hikconnect.valid_code("Outlet23x"))
        for bad in ("abc12", "alllower1", "ALLUPPER1", "NoDigits", "Spasi 123a", "Terlalupanjang123"):
            self.assertFalse(hikconnect.valid_code(bad), bad)

    def test_change_code_puts_new_code(self):
        from unittest import mock

        sent = []
        state = {"xml": EZVIZ_ON}

        def call(method="GET", body=None):
            if method == "PUT":
                sent.append(body)
                state["xml"] = body
                return "<ResponseStatus/>"
            return state["xml"]
        with mock.patch.object(hikconnect, "_nvr", return_value=call):
            self.assertTrue(hikconnect.change_code("x:80", ("admin", "p"), "Baru2026x"))
            with self.assertRaises(hikconnect.CodeError):
                hikconnect.change_code("x:80", ("admin", "p"), "lemah")
        self.assertEqual(len(sent), 1)
        self.assertIn("<verificationCode>Baru2026x</verificationCode>", sent[0])
        self.assertIn("<enabled>true</enabled>", sent[0])

    def test_show_code_page_with_monitor_account(self):
        from unittest import mock

        from monitoring.models import AuditLog

        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "x"}), \
                mock.patch.object(hikconnect, "read_code", return_value="Rahasia9x"):
            r = self.client.post(reverse("site_hik_code", args=[self.site.pk]))
        self.assertContains(r, "Rahasia9x")
        self.assertIn("no-store", r["Cache-Control"])
        log = AuditLog.objects.get(action="hik_code")
        self.assertNotIn("Rahasia9x", log.summary + str(log.changes))
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertNotContains(r, "Rahasia9x")
        self.assertContains(r, "Ganti kode")
        self.assertEqual(self.client.get(reverse("site_hik_code", args=[self.site.pk])).status_code, 405)

    def test_monitor_without_code_asks_for_admin(self):
        from unittest import mock

        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "x"}), \
                mock.patch.object(hikconnect, "read_code", return_value=""):
            r = self.client.post(reverse("site_hik_code", args=[self.site.pk]))
        self.assertContains(r, "tidak memberikan kode ke akun monitor")

    def test_change_view_rejected_login_is_counted(self):
        from unittest import mock

        from monitoring import nvr_login

        err = hikconnect.CodeError("ditolak", rejected=True)
        with mock.patch.object(hikconnect, "change_code", side_effect=err):
            r = self.client.post(reverse("site_hik_code_change", args=[self.site.pk]),
                                 {"username": "admin", "password": "salah", "new_code": "Baru2026x",
                                  "new_code2": "Baru2026x"}, follow=True)
        self.assertContains(r, "belum diganti")
        self.assertEqual(nvr_login.recent_rejects(self.site), 1)
        r = self.client.post(reverse("site_hik_code_change", args=[self.site.pk]),
                             {"username": "admin", "password": "p", "new_code": "Baru2026x", "new_code2": "Beda2026x"},
                             follow=True)
        self.assertContains(r, "tidak sama")

    def test_change_view_success_audited_without_code(self):
        from unittest import mock

        from monitoring.models import AuditLog

        with mock.patch.object(hikconnect, "change_code", return_value=True) as m:
            r = self.client.post(reverse("site_hik_code_change", args=[self.site.pk]),
                                 {"username": "admin", "password": "p", "new_code": "Baru2026x",
                                  "new_code2": "Baru2026x"}, follow=True)
        m.assert_called_once_with("203.0.113.10:3881", ("admin", "p"), "Baru2026x")
        self.assertContains(r, "sudah diganti")
        log = AuditLog.objects.get(action="hik_code")
        self.assertNotIn("Baru2026x", log.summary + str(log.changes))

    def test_operator_blocked(self):
        op = User.objects.create_user("op", password="x-pass-12345")
        op.groups.add(Group.objects.get(name=OPERATOR))
        self.client.force_login(op)
        self.assertIn(self.client.post(reverse("site_hik_code", args=[self.site.pk])).status_code, (302, 403))
        self.assertIn(self.client.post(reverse("site_hik_code_change", args=[self.site.pk])).status_code, (302, 403))


class CodeDigestTests(PollTests):
    def test_read_code_over_digest(self):
        FakeNvr.ezviz = EZVIZ_ON
        self.assertEqual(hikconnect.read_code(self.addr, ("monitor", "Rahasia-123")), "ABCDEF")
        with self.assertRaises(hikconnect.CodeError) as cm:
            hikconnect.read_code(self.addr, ("monitor", "salah"))
        self.assertTrue(cm.exception.rejected)
