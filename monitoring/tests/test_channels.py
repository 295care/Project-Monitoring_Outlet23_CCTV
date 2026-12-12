import hashlib
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import channels
from monitoring.models import ChannelEvent, ChannelPoll, ChannelStatus, Site
from monitoring.roles import OPERATOR

STATUS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<InputProxyChannelStatusList version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<InputProxyChannelStatus><id>1</id><sourceInputPortDescriptor><proxyProtocol>HIKVISION</proxyProtocol>
<addressingFormatType>ipaddress</addressingFormatType><ipAddress>192.168.31.64</ipAddress></sourceInputPortDescriptor>
<online>true</online><chanDetectResult>connect</chanDetectResult></InputProxyChannelStatus>
<InputProxyChannelStatus><id>2</id><sourceInputPortDescriptor><proxyProtocol>ONVIF</proxyProtocol>
<addressingFormatType>ipaddress</addressingFormatType><ipAddress>192.168.31.65</ipAddress></sourceInputPortDescriptor>
<online>false</online><chanDetectResult>netUnreachable</chanDetectResult></InputProxyChannelStatus>
</InputProxyChannelStatusList>"""
NAMES_XML = """<InputProxyChannelList xmlns="http://www.hikvision.com/ver20/XMLSchema">
<InputProxyChannel><id>1</id><name>Kasir</name></InputProxyChannel>
<InputProxyChannel><id>2</id><name>Gudang</name></InputProxyChannel></InputProxyChannelList>"""


class FakeNvr(BaseHTTPRequestHandler):
    """NVR tiruan dengan Digest auth MD5 seperti Hikvision."""
    realm, nonce, user, password = "nvrtest", "abc123", "monitor", "Rahasia-123"

    def log_message(self, *a):
        pass

    def _challenge(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", f'Digest realm="{self.realm}", qop="auth", nonce="{self.nonce}"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    attempts = 0

    def do_GET(self):
        auth = self.headers.get("Authorization", "")
        if auth:
            type(self).attempts += 1
        if not auth.startswith("Digest "):
            return self._challenge()
        parts = dict(p.strip().split("=", 1) for p in auth[7:].split(","))
        parts = {k: v.strip('"') for k, v in parts.items()}
        ha1 = hashlib.md5(f"{parts['username']}:{self.realm}:{self.password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"GET:{parts['uri']}".encode()).hexdigest()
        want = hashlib.md5(f"{ha1}:{self.nonce}:{parts['nc']}:{parts['cnonce']}:auth:{ha2}".encode()).hexdigest()
        if parts.get("username") != self.user or parts.get("response") != want:
            return self._challenge()
        body = (STATUS_XML if self.path.endswith("/status") else NAMES_XML).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ParseTests(TestCase):
    def test_parse_status_and_names(self):
        chans = channels.parse_status(STATUS_XML)
        self.assertEqual([(c.channel, c.online, c.protocol) for c in chans], [(1, True, "HIKVISION"), (2, False, "ONVIF")])
        self.assertEqual(chans[1].camera_ip, "192.168.31.65")
        self.assertEqual(channels.parse_names(NAMES_XML), {1: "Kasir", 2: "Gudang"})
        self.assertEqual(channels.detail_text("netUnreachable"), "Jaringan kamera putus")


class DigestPollTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = HTTPServer(("127.0.0.1", 0), FakeNvr)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addr = f"127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        super().tearDownClass()

    def test_poll_with_right_password(self):
        res = channels.poll_nvr(self.addr, ("monitor", "Rahasia-123"))
        self.assertTrue(res.ok, res.error)
        self.assertEqual([(c.channel, c.name, c.online) for c in res.channels], [(1, "Kasir", True), (2, "Gudang", False)])

    def test_wrong_password_is_reported_and_paused(self):
        FakeNvr.attempts = 0
        res = channels.poll_nvr(self.addr, ("monitor", "salah"))
        self.assertFalse(res.ok)
        self.assertTrue(res.auth_rejected)
        self.assertEqual(FakeNvr.attempts, 1)  # satu kali saja, supaya NVR tidak mengunci IP server

    def test_unreachable(self):
        res = channels.poll_nvr("127.0.0.1:1", ("monitor", "x"))
        self.assertFalse(res.ok)
        self.assertIn("tidak bisa dihubungi", res.error)


class SaveAndViewTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1,
                                        nvr_host="192.168.31.100", probe_target="203.0.113.10:3881",
                                        channel_capacity=4, channel_check=True)

    def result(self, online2):
        return channels.PollResult(ok=True, channels=[
            channels.Channel(1, True, "connect", "192.168.31.64", "HIKVISION", "Kasir"),
            channels.Channel(2, online2, "connect" if online2 else "netUnreachable", "192.168.31.65", "ONVIF", "Gudang"),
        ])

    def test_events_open_and_close(self):
        t0 = timezone.now()
        channels.save_result(self.site, self.result(False), now=t0)
        ev = ChannelEvent.objects.get()
        self.assertIsNone(ev.ended_at)
        self.assertEqual(ev.detail, "Jaringan kamera putus")
        channels.save_result(self.site, self.result(False), now=t0 + timedelta(minutes=5))
        self.assertEqual(ChannelEvent.objects.count(), 1)
        channels.save_result(self.site, self.result(True), now=t0 + timedelta(minutes=10))
        ev.refresh_from_db()
        self.assertIsNotNone(ev.ended_at)
        info = channels.site_summary(self.site, 4)
        self.assertEqual((info["up"], info["total"], info["empty"]), (2, 2, 2))

    def test_auth_failure_pauses_site(self):
        channels.save_result(self.site, channels.PollResult(ok=False, error="Login ditolak", auth_rejected=True))
        calls = []
        channels.check_all(("monitor", "x"), poll=lambda a, c: calls.append(a) or self.result(True))
        self.assertEqual(calls, [])  # dijeda, tidak mencoba login lagi
        ChannelPoll.objects.update(retry_after=timezone.now() - timedelta(minutes=1))
        channels.check_all(("monitor", "x"), poll=lambda a, c: calls.append(a) or self.result(True))
        self.assertEqual(calls, ["203.0.113.10:3881"])
        self.assertEqual(ChannelStatus.objects.filter(site=self.site).count(), 2)

    def test_command_without_credentials_and_toggle(self):
        out = StringIO()
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "", "NVR_MONITOR_PASSWORD": ""}):
            call_command("cek_kanal", stdout=out)
        self.assertIn("belum diatur", out.getvalue())
        call_command("cek_kanal", "--nonaktifkan", "1", stdout=StringIO())
        self.site.refresh_from_db()
        self.assertFalse(self.site.channel_check)

    def test_detail_page_shows_channel_grid(self):
        channels.save_result(self.site, self.result(False))
        u = User.objects.create_user("op", password="x-pass-12345")
        u.groups.add(Group.objects.get(name=OPERATOR))
        self.client.force_login(u)
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "Kamera per kanal")
        self.assertContains(r, "1/2 kamera aktif")
        self.assertContains(r, "Gudang")
        self.assertNotContains(r, "Rahasia")
