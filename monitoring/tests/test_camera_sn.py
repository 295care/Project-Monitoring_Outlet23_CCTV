import threading
from datetime import timedelta
from http.server import HTTPServer

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, history
from monitoring.models import AuditLog, CameraRecord, ChannelPoll, ChannelStatus, Site
from monitoring.tests.test_channels import FakeNvr

STATUS_WITH_SN = """<InputProxyChannelStatusList xmlns="http://www.hikvision.com/ver20/XMLSchema">
<InputProxyChannelStatus><id>1</id><sourceInputPortDescriptor><proxyProtocol>HIKVISION</proxyProtocol>
<ipAddress>192.168.31.64</ipAddress><model>DS-2CD1043G0-I</model>
<serialNumber>DS-2CD1043G0-I20200101AAWRE11112222</serialNumber></sourceInputPortDescriptor>
<online>true</online><chanDetectResult>connect</chanDetectResult></InputProxyChannelStatus>
</InputProxyChannelStatusList>"""


class CameraInfoReadTests(TestCase):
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

    def test_reads_online_camera_via_second_path(self):
        res = channels.poll_nvr(self.addr, ("monitor", "Rahasia-123"))
        self.assertTrue(res.ok, res.error)
        ch1, ch2 = res.channels
        self.assertEqual(ch1.serial, "DS-2CD1123G0E-I20210315AAWRF12345678")
        self.assertEqual((ch1.model, ch1.firmware), ("DS-2CD1123G0E-I", "V5.5.800"))
        self.assertEqual(ch2.serial, "")  # kanal mati tidak dibaca
        self.assertEqual(res.info_path, channels.CAMERA_INFO_PATHS[1])

    def test_skip_and_no_path(self):
        res = channels.poll_nvr(self.addr, ("monitor", "Rahasia-123"), skip_info={1})
        self.assertEqual(res.channels[0].serial, "")
        self.assertIsNone(res.info_path)
        res = channels.poll_nvr(self.addr, ("monitor", "Rahasia-123"), info_path=channels.NO_INFO_PATH)
        self.assertEqual(res.channels[0].serial, "")

    def test_serial_inside_status_needs_no_extra_request(self):
        c = channels.parse_status(STATUS_WITH_SN)[0]
        self.assertEqual((c.serial, c.model), ("DS-2CD1043G0-I20200101AAWRE11112222", "DS-2CD1043G0-I"))

    def test_camera_short(self):
        self.assertEqual(channels.camera_short("DS-2CD1123G0E-I20210315AAWRF12345678"), "F12345678")
        self.assertEqual(channels.camera_short("ABC123"), "ABC123")


class CameraSwapTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1,
                                        nvr_host="192.168.31.100", probe_target="203.0.113.10:3881",
                                        channel_capacity=4, channel_check=True)

    def save(self, serial, now=None):
        c = channels.Channel(1, True, "connect", "192.168.31.64", "HIKVISION", "Kasir",
                             serial=serial, model="DS-2CD1123G0E-I", info_read=True)
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[c]), now=now)
        return ChannelStatus.objects.get(site=self.site, channel=1)

    def test_first_read_fills_without_swap(self):
        row = self.save("DS-2CD1123G0E-I20210315AAWRF12345678")
        self.assertEqual(row.camera_serial, "DS-2CD1123G0E-I20210315AAWRF12345678")
        self.assertEqual(CameraRecord.objects.filter(is_swap=False).count(), 1)
        self.assertFalse(AuditLog.objects.filter(action="camera_swap").exists())

    def test_swap_needs_two_reads_and_is_in_history(self):
        old, new = "DS-2CD1123G0E-I20210315AAWRF12345678", "DS-2CD1123G0E-I20230101AAWRG87654321"
        self.save(old)
        row = self.save(new)
        self.assertEqual((row.camera_serial, row.pending_serial), (old, new))
        row = self.save(new)
        self.assertEqual((row.camera_serial, row.pending_serial), (new, ""))
        log = AuditLog.objects.get(action="camera_swap")
        self.assertIn("CH1: F12345678 → G87654321", log.summary)
        rec = CameraRecord.objects.get(is_swap=True)
        self.assertEqual(rec.previous_serial, old)
        now = timezone.now()
        items = history.maintenance_in(now - timedelta(days=1), now + timedelta(days=1))
        self.assertEqual([i.kind_label for i in items], ["Ganti kamera"])

    def test_flapping_read_resets(self):
        old = "DS-2CD1123G0E-I20210315AAWRF12345678"
        self.save(old)
        self.save("DS-2CD1123G0E-I20230101AAWRG87654321")
        row = self.save(old)
        self.assertEqual(row.pending_serial, "")
        self.assertFalse(CameraRecord.objects.filter(is_swap=True).exists())

    def test_info_plan_skips_fresh_rows(self):
        self.save("DS-2CD1123G0E-I20210315AAWRF12345678")
        skip, path = channels.info_plan(self.site, timezone.now())
        self.assertEqual(skip, {1})
        skip, _ = channels.info_plan(self.site, timezone.now() + timedelta(days=2))
        self.assertEqual(skip, set())
        ChannelPoll.objects.filter(site=self.site).update(camera_info_path="-", camera_info_at=timezone.now())
        self.site.refresh_from_db()
        self.assertEqual(channels.info_plan(self.site, timezone.now())[1], "-")
        self.assertEqual(channels.info_plan(self.site, timezone.now() + timedelta(days=2))[1], "")

    def test_sn_shown_on_detail_and_viewer_page(self):
        self.save("DS-2CD1123G0E-I20210315AAWRF12345678")
        admin = User.objects.create_superuser("adm", password="x")
        self.client.force_login(admin)
        html = self.client.get(reverse("site_detail", args=[self.site.pk])).content.decode()
        self.assertIn("SN F12345678", html)
        self.assertIn("DS-2CD1123G0E-I", html)
        html = self.client.get(reverse("site_cameras", args=[self.site.pk])).content.decode()
        self.assertIn("SN F12345678", html)


class StableCommandTests(TestCase):
    def test_ranks_by_offline_duration(self):
        from io import StringIO

        from django.core.management import call_command

        from monitoring.models import OfflineEvent

        now = timezone.now()
        a = Site.objects.create(site_id="S23-001", name="Goyah", router_number=1, nvr_host="192.168.31.100",
                                probe_target="203.0.113.10:3881")
        Site.objects.create(site_id="S23-002", name="Stabil", router_number=2, nvr_host="192.168.32.100",
                            probe_target="203.0.113.10:3882")
        OfflineEvent.objects.create(site=a, started_at=now - timedelta(hours=5), ended_at=now - timedelta(hours=2))
        out = StringIO()
        call_command("outlet_stabil", stdout=out)
        lines = out.getvalue().splitlines()
        self.assertIn("Stabil", lines[1])
        self.assertIn("Goyah", lines[2])
        self.assertIn("1 kali", lines[2])
