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


DEVICE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<DeviceInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema"><deviceName>NVR</deviceName>
<model>DS-7608NI-K2/8P</model><serialNumber>DS-7608NI-K2/8P0820200101CCRRD94609125WCVU</serialNumber></DeviceInfo>"""
CAM_XML = """<DeviceInfo xmlns="http://www.hikvision.com/ver20/XMLSchema"><model>DS-2CD1123G0E-I</model>
<serialNumber>DS-2CD1123G0E-I20210315AAWRF12345678</serialNumber><firmwareVersion>V5.5.800</firmwareVersion></DeviceInfo>"""
JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64 + b"\xff\xd9"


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
    picture_forbidden = False
    ezviz = None       # isi XML Hik-Connect; None = jawab ezviz_code
    ezviz_code = 404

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
        ctype = "application/xml"
        if "/picture" in self.path:
            if self.picture_forbidden:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if "/channels/102/" in self.path:  # sub-stream tidak ada, harus jatuh ke 101
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body, ctype = JPEG, "image/jpeg"
        elif self.path.endswith("/Network/EZVIZ"):
            if self.ezviz is None:
                self.send_response(self.ezviz_code)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = self.ezviz.encode()
        elif "/InputProxy/channels/" in self.path and "/portal/" in self.path:
            self.send_response(404)  # alamat pertama tidak didukung: harus jatuh ke alamat kedua
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        elif "/InputProxy/channels/" in self.path and self.path.endswith("/deviceInfo"):
            body = CAM_XML.encode()
        else:
            body = (STATUS_XML if self.path.endswith("/status")
                    else DEVICE_XML if self.path.endswith("/deviceInfo") else NAMES_XML).encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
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

    def test_poll_reads_serial(self):
        res = channels.poll_nvr(self.addr, ("monitor", "Rahasia-123"))
        self.assertEqual(res.serial, "DS-7608NI-K2/8P0820200101CCRRD94609125WCVU")
        self.assertEqual(res.model, "DS-7608NI-K2/8P")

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
        channels.check_all(("monitor", "x"), poll=lambda a, c, **k: calls.append(a) or self.result(True))
        self.assertEqual(calls, [])  # dijeda, tidak mencoba login lagi
        ChannelPoll.objects.update(retry_after=timezone.now() - timedelta(minutes=1))
        channels.check_all(("monitor", "x"), poll=lambda a, c, **k: calls.append(a) or self.result(True))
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


class AliasTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-002", name="Seyegan", router_number=2,
                                        nvr_host="192.168.32.100", probe_target="203.0.113.10:3882",
                                        channel_capacity=4, channel_check=True)
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[
            channels.Channel(1, True, "connect", "192.168.32.61", "HIKVISION", "IP Camera1"),
            channels.Channel(2, False, "offline", "192.168.32.62", "ONVIF", "IP Camera2"),
        ]))
        self.op = User.objects.create_user("op2", password="x-pass-12345")
        self.op.groups.add(Group.objects.get(name=OPERATOR))

    def test_operator_renames_channels_and_audit_logged(self):
        from monitoring.models import AuditLog, ChannelAlias
        self.client.force_login(self.op)
        url = reverse("site_channel_names", args=[self.site.pk])
        r = self.client.post(url, {"ch1": "Kasir", "ch2": "  Gudang   belakang ", "ch3": "", "ch4": "Parkir"})
        self.assertRedirects(r, reverse("site_detail", args=[self.site.pk]) + "#kamera", fetch_redirect_response=False)
        self.assertEqual(channels.aliases(self.site), {1: "Kasir", 2: "Gudang belakang", 4: "Parkir"})
        log = AuditLog.objects.get(action="channel")
        self.assertIn("CH1 Kasir", log.summary)
        page = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(page, "Gudang belakang")
        self.assertContains(page, 'placeholder="IP Camera1"')
        self.assertEqual(channels.site_summary(self.site, 4)["down"][0]["name"], "Gudang belakang")
        # Kosongkan = kembali ke nama NVR
        self.client.post(url, {"ch1": "", "ch2": "Gudang belakang", "ch4": "Parkir"})
        self.assertFalse(ChannelAlias.objects.filter(site=self.site, channel=1).exists())
        self.assertEqual(AuditLog.objects.filter(action="channel").count(), 2)

    def test_nvr_poll_keeps_alias(self):
        channels.save_aliases(self.site, None, {1: "Kasir"})
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[
            channels.Channel(1, True, "connect", "192.168.32.61", "HIKVISION", "IP Camera1")]))
        self.assertEqual(channels.aliases(self.site), {1: "Kasir"})

    def test_viewer_cannot_rename(self):
        from monitoring.roles import VIEWER
        v = User.objects.create_user("vw2", password="x-pass-12345")
        v.groups.add(Group.objects.get(name=VIEWER))
        self.client.force_login(v)
        r = self.client.post(reverse("site_channel_names", args=[self.site.pk]), {"ch1": "X"})
        self.assertEqual(r.status_code, 403)


class SnapshotTests(TestCase):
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

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        FakeNvr.picture_forbidden = False
        self.site = Site.objects.create(site_id="S23-003", name="Wiyung", router_number=137,
                                        nvr_host="192.168.37.100", probe_target=self.addr,
                                        channel_capacity=4, channel_check=True)
        self.op = User.objects.create_user("op3", password="x-pass-12345")
        self.op.groups.add(Group.objects.get(name=OPERATOR))
        self.url = reverse("site_channel_snapshot", args=[self.site.pk, 1])
        self.env = mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "Rahasia-123"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_fetch_falls_back_to_main_stream(self):
        data = channels.fetch_snapshot(self.addr, 1, ("monitor", "Rahasia-123"))
        self.assertEqual(data, JPEG)

    def test_operator_gets_jpeg_and_it_is_cached_briefly(self):
        self.client.force_login(self.op)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "image/jpeg")
        self.assertIn("no-store", r["Cache-Control"])
        self.assertEqual(r.content, JPEG)
        FakeNvr.attempts = 0
        self.client.get(self.url)
        self.assertEqual(FakeNvr.attempts, 0)  # dari cache, NVR tidak ditanya lagi

    def test_hd_uses_main_stream_and_own_cache(self):
        self.assertEqual(channels._snap_paths(3, hd=True)[0], "/ISAPI/Streaming/channels/301/picture")
        self.client.force_login(self.op)
        r = self.client.get(self.url + "?hd=1")
        self.assertEqual(r.status_code, 200)
        from django.core.cache import cache
        self.assertIsNotNone(cache.get(f"snap:{self.site.pk}:1:hd"))
        self.assertIsNone(cache.get(f"snap:{self.site.pk}:1"))

    def test_no_live_view_permission(self):
        FakeNvr.picture_forbidden = True
        self.client.force_login(self.op)
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 403)
        self.assertIn("Live View", r.content.decode())

    def test_wrong_password_pauses_all_requests(self):
        self.client.force_login(self.op)
        with mock.patch.dict("os.environ", {"NVR_MONITOR_PASSWORD": "salah"}):
            FakeNvr.attempts = 0
            self.assertEqual(self.client.get(self.url).status_code, 401)
            self.assertEqual(FakeNvr.attempts, 1)
            self.assertEqual(self.client.get(reverse("site_channel_snapshot", args=[self.site.pk, 2])).status_code, 401)
            self.assertEqual(FakeNvr.attempts, 1)  # dijeda, tidak mencoba login lagi
        self.assertGreater(ChannelPoll.objects.get(site=self.site).retry_after, timezone.now())

    def test_no_credentials_configured(self):
        self.client.force_login(self.op)
        with mock.patch.dict("os.environ", {"NVR_MONITOR_PASSWORD": ""}):
            self.assertEqual(self.client.get(self.url).status_code, 503)

    def test_anonymous_blocked_viewer_can_see_photo(self):
        from monitoring.roles import VIEWER
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 302)
        v = User.objects.create_user("vw3", password="x-pass-12345")
        v.groups.add(Group.objects.get(name=VIEWER))
        self.client.force_login(v)
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_viewer_camera_page_is_read_only(self):
        from monitoring.roles import VIEWER
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[channels.Channel(1, True, "connect")]))
        v = User.objects.create_user("vw4", password="x-pass-12345")
        v.groups.add(Group.objects.get(name=VIEWER))
        self.client.force_login(v)
        page = self.client.get(reverse("site_cameras", args=[self.site.pk]))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn(self.url, html)
        self.assertNotIn("Ubah nama kanal", html)
        self.assertNotIn("nama-kanal", html)
        self.assertNotIn(reverse("site_detail", args=[self.site.pk]) + '"', html)
        # Semua halaman/aksi ubah tetap tertutup untuk Viewer (dicek di server).
        pk = self.site.pk
        for url in [reverse("site_list"), reverse("site_detail", args=[pk]), reverse("site_edit", args=[pk])]:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        for url in [reverse("site_channel_names", args=[pk]), reverse("site_swap_nvr", args=[pk]),
                    reverse("site_maintenance", args=[pk]), reverse("site_close", args=[pk])]:
            self.assertEqual(self.client.post(url, {"ch1": "x"}).status_code, 403, url)

    def test_camera_page_only_for_pilot_sites(self):
        self.client.force_login(self.op)
        self.assertEqual(self.client.get(reverse("site_cameras", args=[self.site.pk])).status_code, 200)
        self.site.channel_check = False
        self.site.save()
        self.assertEqual(self.client.get(reverse("site_cameras", args=[self.site.pk])).status_code, 404)

    def test_only_pilot_sites(self):
        self.site.channel_check = False
        self.site.save()
        self.client.force_login(self.op)
        self.assertEqual(self.client.get(self.url).status_code, 404)


class LinkTests(TestCase):
    def test_site_list_links_to_detail_and_camera(self):
        site = Site.objects.create(site_id="S23-004", name="Klaten", router_number=3,
                                   nvr_host="192.168.33.100", probe_target="203.0.113.11:3883", channel_check=True)
        other = Site.objects.create(site_id="S23-005", name="Kalasan", router_number=4,
                                    nvr_host="192.168.34.100", probe_target="203.0.113.12:3884")
        op = User.objects.create_user("op4", password="x-pass-12345")
        op.groups.add(Group.objects.get(name=OPERATOR))
        self.client.force_login(op)
        page = self.client.get(reverse("site_list")).content.decode()
        detail = reverse("site_detail", args=[site.pk])
        self.assertIn(f'href="{detail}?dari=sites#kamera"', page)
        self.assertIn(f'href="{reverse("site_detail", args=[other.pk])}?dari=sites"', page)
        self.assertNotIn(f'href="{reverse("site_detail", args=[other.pk])}?dari=sites#kamera"', page)
        self.assertIn("window.SITE_URL", self.client.get(reverse("dashboard")).content.decode())


class SerialTests(TestCase):
    FULL_OLD = "DS-7608NI-K2/8P0820200101CCRRD94609125WCVU"
    FULL_NEW = "DS-7616NI-Q2/16P1620230505CCRRAF1477606WCVU"

    def setUp(self):
        from monitoring.models import NvrRecord
        self.site = Site.objects.create(site_id="S23-006", name="Klaten", router_number=3,
                                        nvr_host="192.168.33.100", probe_target="203.0.113.13:3883",
                                        channel_capacity=8, camera_count=5, channel_check=True)
        NvrRecord.objects.create(site=self.site, sn="", installed_at=timezone.now())

    def poll(self, serial):
        return channels.save_result(self.site, channels.PollResult(
            ok=True, channels=[channels.Channel(1, True, "connect")], serial=serial, model="DS-76"))

    def test_short_serial(self):
        self.assertEqual(channels.short_serial(self.FULL_OLD), "D94609125")
        self.assertEqual(channels.short_serial(self.FULL_NEW), "AF1477606")
        self.assertEqual(channels.short_serial("format-lain-123"), "")
        self.assertTrue(channels.same_nvr("d94609125", self.FULL_OLD))
        self.assertFalse(channels.same_nvr("", self.FULL_OLD))

    def test_empty_sn_is_filled(self):
        from monitoring.models import AuditLog, NvrRecord
        self.poll(self.FULL_OLD)
        self.site.refresh_from_db()
        self.assertEqual(self.site.nvr_sn, "D94609125")
        self.assertEqual(NvrRecord.objects.get(site=self.site).sn, "D94609125")
        self.assertTrue(AuditLog.objects.filter(action="nvr_sn", site=self.site).exists())

    def test_same_nvr_changes_nothing(self):
        from monitoring.models import NvrRecord
        self.site.nvr_sn = "D94609125"
        self.site.save()
        self.poll(self.FULL_OLD)
        self.poll(self.FULL_OLD)
        self.assertEqual(NvrRecord.objects.filter(site=self.site).count(), 1)

    def test_replaced_nvr_needs_two_reads(self):
        from monitoring.models import AuditLog, NvrRecord
        self.site.nvr_sn = "D94609125"
        self.site.save()
        p = self.poll(self.FULL_NEW)
        self.site.refresh_from_db()
        self.assertEqual(self.site.nvr_sn, "D94609125")  # belum diganti
        self.assertEqual(p.pending_serial, "AF1477606")
        self.poll(self.FULL_NEW)
        self.site.refresh_from_db()
        self.assertEqual(self.site.nvr_sn, "AF1477606")
        self.assertEqual(self.site.channel_capacity, 8)
        rec = NvrRecord.objects.get(site=self.site, removed_at__isnull=True)
        self.assertEqual((rec.sn, rec.reason), ("AF1477606", NvrRecord.REASON_AUTO))
        log = AuditLog.objects.get(action="nvr_swap", site=self.site)
        self.assertIn("D94609125 → AF1477606", log.summary)
        self.assertIsNone(log.user)

    def test_flapping_read_resets(self):
        self.site.nvr_sn = "D94609125"
        self.site.save()
        self.poll(self.FULL_NEW)
        self.poll(self.FULL_OLD)
        self.poll(self.FULL_NEW)
        self.site.refresh_from_db()
        self.assertEqual(self.site.nvr_sn, "D94609125")

    def test_unknown_format_only_shown(self):
        self.site.nvr_sn = "D94609125"
        self.site.save()
        p = self.poll("XYZ-ABC")
        self.poll("XYZ-ABC")
        self.site.refresh_from_db()
        self.assertEqual(self.site.nvr_sn, "D94609125")
        self.assertEqual(p.nvr_serial, "XYZ-ABC")
