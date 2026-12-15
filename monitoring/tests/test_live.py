from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from monitoring import live
from monitoring.models import Site
from monitoring.roles import VIEWER, set_role


class LiveTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-061", name="Teras Boyolali", router_number=61,
                                        nvr_host="192.168.91.100", probe_target="157.15.139.5:3941",
                                        channel_capacity=4, channel_check=True)
        self.other = Site.objects.create(site_id="S23-062", name="Lain", router_number=62,
                                         nvr_host="192.168.92.100", probe_target="157.15.139.5:3942",
                                         channel_capacity=4, channel_check=True)

    def test_command_and_config(self):
        out = StringIO()
        call_command("live_view", "--aktifkan", "61:5601", stdout=out)
        self.site.refresh_from_db()
        self.assertEqual(self.site.live_port, 5601)
        text, count = live.build_config(("monitor", "p@ss:w/rd"))
        self.assertEqual(count, 4)
        self.assertIn(f's{self.site.pk}c1: "rtsp://monitor:p%40ss%3Aw%2Frd@157.15.139.5:5601/Streaming/Channels/102"', text)
        self.assertIn('listen: "127.0.0.1:1984"', text)
        self.assertNotIn(f"s{self.other.pk}c", text)
        call_command("live_view", "--nonaktifkan", "61", stdout=out)
        self.assertEqual(live.build_config(("m", "p"))[1], 0)

    def test_auth_endpoint(self):
        self.site.live_port = 5601
        self.site.save()
        url = reverse("live_auth")
        hdr = lambda src: {"HTTP_X_ORIGINAL_URI": f"/live/ws?src={src}"}
        self.assertEqual(self.client.get(url, **hdr(f"s{self.site.pk}c1")).status_code, 401)
        nobody = User.objects.create_user("x", password="x")
        self.client.force_login(nobody)
        self.assertEqual(self.client.get(url, **hdr(f"s{self.site.pk}c1")).status_code, 403)
        vw = User.objects.create_user("vw", password="x")
        set_role(vw, VIEWER)
        self.client.force_login(vw)
        self.assertEqual(self.client.get(url, **hdr(f"s{self.site.pk}c1")).status_code, 204)
        self.assertEqual(self.client.get(url, **hdr(f"s{self.site.pk}c9")).status_code, 403)   # di luar kapasitas
        self.assertEqual(self.client.get(url, **hdr(f"s{self.other.pk}c1")).status_code, 403)  # bukan uji coba live
        self.assertEqual(self.client.get(url, **hdr("rtsp://10.0.0.1/x")).status_code, 403)

    def test_live_button_data_only_for_live_sites(self):
        from monitoring import channels
        r = channels.PollResult(ok=True, channels=[channels.Channel(1, True, "connect", "192.168.91.64", "HIKVISION", "Kasir")])
        channels.save_result(self.site, r)
        vw = User.objects.create_user("vw", password="x")
        set_role(vw, VIEWER)
        self.client.force_login(vw)
        html = self.client.get(reverse("site_cameras", args=[self.site.pk])).content.decode()
        self.assertNotIn("data-live=", html)
        self.assertNotIn('id="snap-grid-btn"', html)
        self.assertNotIn('class="snap-live-btn"', html)
        self.assertNotIn('class="snap-video"', html)
        self.site.live_port = 5601
        self.site.save()
        html = self.client.get(reverse("site_cameras", args=[self.site.pk])).content.decode()
        self.assertIn(f'data-live="s{self.site.pk}c1"', html)
        self.assertIn('data-live-mode="video"', html)
        self.assertIn('id="snap-grid-btn"', html)
        self.assertIn('id="snap-grid-state"', html)
        self.assertIn('class="snap-live-btn"', html)
        self.assertIn('class="snap-video"', html)
        self.assertIn("live.js", html)


class WebLiveTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-061", name="Teras Boyolali", router_number=61,
                                        nvr_host="192.168.91.100", probe_target="157.15.139.5:3941",
                                        channel_capacity=4, channel_check=True)

    def test_web_mode_command_and_no_relay(self):
        out = StringIO()
        call_command("live_view", "--aktifkan", "61", stdout=out)
        self.site.refresh_from_db()
        self.assertEqual(self.site.live_port, 0)
        self.assertIn("lewat port web", out.getvalue())
        self.assertEqual(live.build_config(("m", "p"))[1], 0)  # mode web tidak memakai relay
        self.assertFalse(live.allowed(User.objects.create_superuser("a", password="x"), f"s{self.site.pk}c1"))

    def test_web_mode_button_and_short_cache(self):
        from unittest import mock

        from django.core.cache import cache

        from monitoring import channels
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[
            channels.Channel(1, True, "connect", "192.168.91.64", "HIKVISION", "Kasir")]))
        self.site.live_port = 0
        self.site.save()
        vw = User.objects.create_user("vw", password="x")
        set_role(vw, VIEWER)
        self.client.force_login(vw)
        html = self.client.get(reverse("site_cameras", args=[self.site.pk])).content.decode()
        self.assertIn('data-live-mode="web"', html)
        self.assertIn('id="snap-grid-btn"', html)
        self.assertIn('id="snap-grid-state"', html)
        self.assertIn('class="snap-live-btn"', html)
        self.assertIn('class="snap-video"', html)
        cache.clear()
        jpeg = b"\xff\xd8live"
        with mock.patch.object(cache, "set", wraps=cache.set) as cset:
            data = channels.snapshot(self.site, 1, ("m", "p"), fetch=lambda *a, **k: jpeg, live=True)
        self.assertEqual(data, jpeg)
        self.assertEqual(cset.call_args[0][2], channels.LIVE_TTL)
        self.assertTrue(cset.call_args[0][0].endswith(":live"))
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "x"}), \
                mock.patch.object(channels, "snapshot", return_value=jpeg) as snap:
            url = reverse("site_channel_snapshot", args=[self.site.pk, 1])
            self.client.get(url + "?live=1")
            self.assertTrue(snap.call_args.kwargs["live"])
            self.site.live_port = None
            self.site.save()
            self.client.get(url + "?live=1")
            self.assertFalse(snap.call_args.kwargs["live"])  # bukan outlet live: cache biasa


class ProbeWebTests(TestCase):
    def test_probe_reports_each_check(self):
        import threading
        from http.server import HTTPServer

        from monitoring.tests.test_channels import FakeNvr
        srv = HTTPServer(("127.0.0.1", 0), FakeNvr)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            site = Site.objects.create(site_id="S23-001", name="Uji", router_number=1, nvr_host="192.168.31.100",
                                       probe_target=f"127.0.0.1:{srv.server_port}")
            lines = live.probe_web(site, ("monitor", "Rahasia-123"))
        finally:
            srv.shutdown()
        text = "\n".join(lines)
        self.assertIn("httpPreview", text)
        self.assertIn("Port SDK iVMS 127.0.0.1:8001", text)
        self.assertIn("foto per detik", text)


class SdkModeTests(TestCase):
    def test_sdk_mode_config_has_no_password(self):
        site = Site.objects.create(site_id="S23-061", name="Teras Boyolali", router_number=61,
                                   nvr_host="192.168.91.100", probe_target="157.15.139.5:3941", channel_capacity=2)
        out = StringIO()
        call_command("live_view", "--aktifkan", "61:sdk", stdout=out)
        site.refresh_from_db()
        self.assertEqual((site.live_port, site.live_sdk), (8061, True))
        self.assertIn("port iVMS 8061", out.getvalue())
        text, count = live.build_config(("monitor", "Rahasia-123"))
        self.assertEqual(count, 2)
        self.assertNotIn("Rahasia-123", text)
        self.assertIn(f's{site.pk}c2: "exec:/usr/bin/python3 /srv/outlet23/deploy/hik_bridge.py --host 157.15.139.5 '
                      f'--port 8061 --channel 2 --output {{output}}"', text)
        self.assertIn('listen: "127.0.0.1:8554"', text)
        call_command("live_view", "--aktifkan", "61:5601", stdout=out)
        site.refresh_from_db()
        self.assertEqual((site.live_port, site.live_sdk), (5601, False))
        out = StringIO()
        call_command("live_view", "--alamat", "61", stdout=out)
        self.assertEqual(out.getvalue().strip(), "157.15.139.5:3941")

    def test_bridge_structs_match_sdk_layout(self):
        import ctypes
        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parents[2] / "deploy" / "hik_bridge.py"
        spec = importlib.util.spec_from_file_location("hik_bridge", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(ctypes.sizeof(mod.LoginInfo), 416)
        self.assertEqual(mod.LoginInfo.wPort.offset, 130)
        self.assertEqual(mod.LoginInfo.cbLoginResult.offset, 264)
        self.assertEqual(mod.PreviewInfo.hPlayWnd.offset, 16)


class RtspShortcutTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-061", name="Teras Boyolali", router_number=61,
                                        nvr_host="192.168.91.100", probe_target="157.15.139.5:3941",
                                        channel_capacity=4, channel_check=True)

    def test_rtsp_shortcut_uses_base_port_5540(self):
        out = StringIO()
        call_command("live_view", "--aktifkan", "61:rtsp", stdout=out)
        self.site.refresh_from_db()
        self.assertEqual((self.site.live_port, self.site.live_sdk), (5601, False))
        self.assertIn("video RTSP, port 5601", out.getvalue())

    def test_rtsp_explicit_override_and_kanal_output(self):
        call_command("live_view", "--aktifkan", "61:rtsp:5699", stdout=StringIO())
        self.site.refresh_from_db()
        self.assertEqual((self.site.live_port, self.site.live_sdk), (5699, False))
        out = StringIO()
        call_command("live_view", "--kanal", "61", stdout=out)
        self.assertEqual(out.getvalue().strip(), "1 2 3 4")

    def test_invalid_rtsp_port_raises(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command("live_view", "--aktifkan", "61:rtsp:70000")
