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
        self.site.live_port = 5601
        self.site.save()
        html = self.client.get(reverse("site_cameras", args=[self.site.pk])).content.decode()
        self.assertIn(f'data-live="s{self.site.pk}c1"', html)
        self.assertIn("live.js", html)
