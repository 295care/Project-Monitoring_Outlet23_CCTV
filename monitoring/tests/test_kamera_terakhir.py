import shutil
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone as dt_timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, kamera_terakhir as kt
from monitoring.models import ChannelClip, ChannelEvent, ChannelPoll, ChannelSnapshot, Site
from monitoring.roles import OPERATOR

JPEG = b"\xff\xd8\xff\xe0" + b"1" * 64 + b"\xff\xd9"
UTC = dt_timezone.utc


def result(online2):
    return channels.PollResult(ok=True, channels=[
        channels.Channel(1, True, "connect", "192.168.31.64", "HIKVISION", "Kasir"),
        channels.Channel(2, online2, "connect" if online2 else "netUnreachable", "192.168.31.65", "HIKVISION", "Gudang"),
    ])


def make_site(n=1):
    return Site.objects.create(site_id=f"S23-00{n}", name=f"Outlet {n}", router_number=n,
                               nvr_host=f"192.168.3{n}.100", probe_target=f"203.0.113.10:388{n}",
                               channel_capacity=4, channel_check=True)


class SnapshotCaptureTests(TestCase):
    def setUp(self):
        self.site = make_site()

    def test_event_remembers_last_seen_online(self):
        t0 = timezone.now()
        channels.save_result(self.site, result(True), now=t0)
        channels.save_result(self.site, result(False), now=t0 + timedelta(minutes=5))
        ev = ChannelEvent.objects.get()
        self.assertEqual(ev.last_seen_at, t0)
        self.assertEqual(ev.started_at, t0 + timedelta(minutes=5))

    def test_captures_only_online_channels_every_10_minutes(self):
        t0 = timezone.now()
        channels.save_result(self.site, result(False), now=t0)
        calls = []
        fetch = lambda addr, ch, creds: calls.append(ch) or JPEG
        self.assertEqual(kt.capture_all(("m", "p"), fetch=fetch, now=t0), 1)
        self.assertEqual(calls, [1])
        snap = ChannelSnapshot.objects.get(site=self.site, channel=1)
        self.assertEqual(bytes(snap.image), JPEG)
        # 5 menit kemudian belum diambil lagi
        channels.save_result(self.site, result(False), now=t0 + timedelta(minutes=5))
        kt.capture_all(("m", "p"), fetch=fetch, now=t0 + timedelta(minutes=5))
        self.assertEqual(calls, [1])
        channels.save_result(self.site, result(False), now=t0 + timedelta(minutes=10))
        kt.capture_all(("m", "p"), fetch=fetch, now=t0 + timedelta(minutes=10))
        self.assertEqual(calls, [1, 1])

    def test_last_image_kept_when_camera_dies(self):
        t0 = timezone.now()
        channels.save_result(self.site, result(True), now=t0)
        kt.capture_all(("m", "p"), fetch=lambda a, ch, c: JPEG, now=t0)
        channels.save_result(self.site, result(False), now=t0 + timedelta(minutes=15))
        kt.capture_all(("m", "p"), fetch=lambda a, ch, c: b"\xff\xd8NOVIDEO", now=t0 + timedelta(minutes=15))
        self.assertEqual(bytes(ChannelSnapshot.objects.get(channel=2).image), JPEG)
        self.assertEqual(ChannelSnapshot.objects.get(channel=2).taken_at, t0)

    def test_login_rejected_pauses_site(self):
        channels.save_result(self.site, result(True))

        def fetch(addr, ch, creds):
            raise channels.SnapshotError("ditolak", 401)
        self.assertEqual(kt.capture_all(("m", "p"), fetch=fetch), 0)
        self.assertIsNotNone(ChannelPoll.objects.get(site=self.site).retry_after)
        calls = []
        kt.capture_all(("m", "p"), fetch=lambda a, ch, c: calls.append(ch) or JPEG)
        self.assertEqual(calls, [])

    def test_stale_or_failed_poll_skipped(self):
        t0 = timezone.now()
        channels.save_result(self.site, result(True), now=t0 - timedelta(hours=1))
        calls = []
        kt.capture_all(("m", "p"), fetch=lambda a, ch, c: calls.append(ch) or JPEG, now=t0)
        self.assertEqual(calls, [])

    def test_store_from_view_only_online_and_throttled(self):
        t0 = timezone.now()
        channels.save_result(self.site, result(False), now=t0)
        self.assertFalse(kt.store_from_view(self.site, 2, JPEG, t0))
        self.assertTrue(kt.store_from_view(self.site, 1, JPEG, t0))
        self.assertFalse(kt.store_from_view(self.site, 1, JPEG, t0 + timedelta(seconds=20)))
        self.assertTrue(kt.store_from_view(self.site, 1, JPEG, t0 + timedelta(minutes=2)))


class ViewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.site = make_site()
        t0 = timezone.now() - timedelta(minutes=30)
        channels.save_result(self.site, result(True), now=t0)
        kt.store(self.site, 2, JPEG, t0)
        channels.save_result(self.site, result(False), now=t0 + timedelta(minutes=5))
        self.event = ChannelEvent.objects.get()
        u = User.objects.create_user("op", password="x-pass-12345")
        u.groups.add(Group.objects.get(name=OPERATOR))
        self.client.force_login(u)

    def test_detail_shows_last_image_and_clip_button(self):
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, reverse("site_channel_last", args=[self.site.pk, 2]))
        self.assertContains(r, "Gambar terakhir · ")
        self.assertContains(r, "Putar 30 detik terakhir")
        self.assertContains(r, reverse("site_channel_clip", args=[self.site.pk, self.event.pk]))
        self.assertContains(r, "kamera-mati.js")

    def test_last_image_served_from_server(self):
        r = self.client.get(reverse("site_channel_last", args=[self.site.pk, 2]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "image/jpeg")
        self.assertEqual(r.content, JPEG)
        self.assertEqual(self.client.get(reverse("site_channel_last", args=[self.site.pk, 3])).status_code, 404)

    def test_requires_login(self):
        self.client.logout()
        r = self.client.get(reverse("site_channel_last", args=[self.site.pk, 2]))
        self.assertEqual(r.status_code, 302)

    def test_clip_fetched_once_and_cached(self):
        calls = []

        def fake(site, event, creds):
            calls.append(event.pk)
            return b"MP4" * 500, event.started_at - timedelta(seconds=40), event.started_at - timedelta(seconds=10)
        url = reverse("site_channel_clip", args=[self.site.pk, self.event.pk])
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "m", "NVR_MONITOR_PASSWORD": "p"}), \
                mock.patch.object(kt, "fetch_clip", fake):
            r = self.client.get(url)
            r2 = self.client.get(url)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "video/mp4")
        self.assertIn("X-Clip-Start", r)
        self.assertEqual(r2.content, b"MP4" * 500)
        self.assertEqual(calls, [self.event.pk])
        self.assertEqual(ChannelClip.objects.count(), 1)

    def test_clip_not_on_hdd_message(self):
        calls = []

        def fake(site, event, creds):
            calls.append(1)
            raise kt.ClipError("Rekaman sebelum kamera mati tidak ditemukan di NVR.", 404, keep=True)
        url = reverse("site_channel_clip", args=[self.site.pk, self.event.pk])
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "m", "NVR_MONITOR_PASSWORD": "p"}), \
                mock.patch.object(kt, "fetch_clip", fake):
            r = self.client.get(url)
            r2 = self.client.get(url)
        self.assertEqual(r.status_code, 404)
        self.assertContains(r, "tidak ditemukan", status_code=404)
        self.assertEqual(r2.status_code, 404)
        self.assertEqual(calls, [1])   # tidak mencoba NVR lagi dalam 10 menit

    def test_clip_without_credentials(self):
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "", "NVR_MONITOR_PASSWORD": ""}):
            r = self.client.get(reverse("site_channel_clip", args=[self.site.pk, self.event.pk]))
        self.assertEqual(r.status_code, 503)

    def test_clip_of_other_site_404(self):
        other = make_site(2)
        r = self.client.get(reverse("site_channel_clip", args=[other.pk, self.event.pk]))
        self.assertEqual(r.status_code, 404)


class ParseTests(TestCase):
    OFF = timedelta(hours=7)

    def test_parse_time(self):
        want = datetime(2026, 12, 13, 7, 1, 0, tzinfo=UTC)
        self.assertEqual(kt.parse_time("2026-12-13T14:01:00Z", self.OFF), want)
        self.assertEqual(kt.parse_time("2026-12-13T14:01:00", self.OFF), want)
        self.assertEqual(kt.parse_time("2026-12-13T14:01:00+07:00", timedelta(0)), want)

    def test_search_and_choose_clip(self):
        xml = b"""<CMSearchResult xmlns="http://www.hikvision.com/ver20/XMLSchema"><responseStatusStrg>OK</responseStatusStrg>
<matchList><searchMatchItem><trackID>201</trackID><timeSpan><startTime>2026-12-13T13:00:00Z</startTime>
<endTime>2026-12-13T13:58:20Z</endTime></timeSpan><mediaSegmentDescriptor><playbackURI>rtsp://192.168.228.100/Streaming/tracks/201/?starttime=20261213T130000Z&amp;endtime=20261213T135820Z&amp;name=00000001&amp;size=999</playbackURI>
</mediaSegmentDescriptor></searchMatchItem></matchList></CMSearchResult>"""
        segs = kt.parse_search(xml, self.OFF)
        self.assertEqual(len(segs), 1)
        until = datetime(2026, 12, 13, 7, 2, 0, tzinfo=UTC)
        start, end, uri = kt.choose_clip(segs, until)
        self.assertEqual(end, datetime(2026, 12, 13, 6, 58, 20, tzinfo=UTC))
        self.assertEqual(end - start, timedelta(seconds=30))
        new = kt.playback_uri(uri, start, end, self.OFF)
        self.assertIn("starttime=20261213T135750Z", new)
        self.assertIn("endtime=20261213T135820Z", new)
        self.assertIn("name=00000001", new)

    def test_search_window_uses_last_seen(self):
        t = timezone.now()
        ev = ChannelEvent(channel=2, started_at=t, last_seen_at=t - timedelta(minutes=5))
        self.assertEqual(kt.search_window(ev), (t - timedelta(minutes=7), t + timedelta(minutes=1)))
        ev.last_seen_at = None
        self.assertEqual(kt.search_window(ev)[0], t - timedelta(minutes=12))

    def test_no_recording(self):
        self.assertIsNone(kt.choose_clip([], timezone.now()))


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg tidak terpasang")
class FakeNvrClipTests(TestCase):
    """Alur lengkap: jam NVR, search, download, ffmpeg -> MP4, terhadap NVR tiruan."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        tmp = Path(tempfile.mkdtemp())
        ps = tmp / "rek.ps"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10",
                        "-t", "4", "-c:v", "libx264", "-f", "mpeg", str(ps)], check=True)
        cls.ps = b"IMKH" + b"\0" * 36 + ps.read_bytes()
        shutil.rmtree(tmp)
        cls.seen = []
        outer = cls

        class Nvr(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, body, ctype="application/xml"):
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n).decode()

            def do_GET(self):
                if self.path == "/ISAPI/System/time":
                    now = datetime.now(UTC) + timedelta(hours=7)
                    return self._send(f"<Time><localTime>{now:%Y-%m-%dT%H:%M:%S}+07:00</localTime></Time>".encode())
                if self.path == "/ISAPI/ContentMgmt/download":
                    outer.seen.append(("download", self._body()))
                    return self._send(outer.ps, "video/mp2p")
                self.send_error(404)

            def do_POST(self):
                body = self._body()
                outer.seen.append(("search", body))
                end = outer.rec_end + timedelta(hours=7)
                xml = ("<CMSearchResult><matchList><searchMatchItem><timeSpan>"
                       f"<startTime>{end - timedelta(hours=1):%Y-%m-%dT%H:%M:%S}Z</startTime>"
                       f"<endTime>{end:%Y-%m-%dT%H:%M:%S}Z</endTime></timeSpan><mediaSegmentDescriptor>"
                       "<playbackURI>rtsp://10.0.0.1/Streaming/tracks/201/?starttime=X&amp;endtime=Y&amp;name=7</playbackURI>"
                       "</mediaSegmentDescriptor></searchMatchItem></matchList></CMSearchResult>")
                self._send(xml.encode() if "<trackID>201</trackID>" in body else b"<CMSearchResult/>")

        cls.server = HTTPServer(("127.0.0.1", 0), Nvr)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        super().tearDownClass()

    def test_fetch_clip_end_to_end(self):
        site = make_site()
        site.probe_target = f"127.0.0.1:{self.server.server_port}"
        t = timezone.now().replace(microsecond=0)
        type(self).rec_end = t - timedelta(minutes=3)
        ev = ChannelEvent.objects.create(site=site, channel=2, started_at=t, last_seen_at=t - timedelta(minutes=5))
        mp4, start, end = kt.fetch_clip(site, ev, ("m", "p"))
        self.assertEqual(mp4[4:8], b"ftyp")
        self.assertEqual(end, t - timedelta(minutes=3))
        self.assertEqual(end - start, timedelta(seconds=30))
        kinds = [k for k, _ in self.seen]
        self.assertIn("download", kinds)
        dl = [b for k, b in self.seen if k == "download"][-1]
        self.assertIn(f"starttime={(start.astimezone(UTC) + timedelta(hours=7)):%Y%m%dT%H%M%S}Z", dl)
        self.assertIn("&amp;name=7", dl)


class NvrOfflineTests(TestCase):
    """Site offline keseluruhan: gambar terakhir dan rekaman 30 detik per kanal."""

    def setUp(self):
        cache.clear()
        self.site = make_site()
        self.t0 = timezone.now() - timedelta(minutes=30)
        channels.save_result(self.site, result(True), now=self.t0)
        kt.store(self.site, 1, JPEG, self.t0)
        self.down = channels.PollResult(ok=False, error="NVR tidak bisa dihubungi: timed out")
        u = User.objects.create_user("op", password="x-pass-12345")
        u.groups.add(Group.objects.get(name=OPERATOR))
        self.client.force_login(u)

    def test_outage_opened_and_closed(self):
        from monitoring.models import NvrOutage
        channels.save_result(self.site, self.down, now=self.t0 + timedelta(minutes=5))
        channels.save_result(self.site, self.down, now=self.t0 + timedelta(minutes=10))
        o = NvrOutage.objects.get()
        self.assertEqual((o.started_at, o.last_seen_at), (self.t0 + timedelta(minutes=5), self.t0))
        self.assertIsNone(o.ended_at)
        self.assertEqual(ChannelEvent.objects.count(), 0)   # bukan kamera mati, tidak ada notifikasi kamera
        channels.save_result(self.site, result(True), now=self.t0 + timedelta(minutes=15))
        o.refresh_from_db()
        self.assertEqual(o.ended_at, self.t0 + timedelta(minutes=15))

    def test_login_rejected_is_not_outage(self):
        from monitoring.models import NvrOutage
        channels.save_result(self.site, channels.PollResult(ok=False, error="Login ditolak", auth_rejected=True))
        self.assertFalse(NvrOutage.objects.exists())

    def test_detail_shows_last_image_and_buttons_for_all_channels(self):
        from monitoring.models import NvrOutage
        channels.save_result(self.site, self.down, now=self.t0 + timedelta(minutes=5))
        o = NvrOutage.objects.get()
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "NVR tidak bisa dihubungi sejak", count=2)
        self.assertContains(r, reverse("site_channel_last", args=[self.site.pk, 1]))
        self.assertContains(r, "NVR offline")   # CH2 belum punya gambar
        for ch in (1, 2):
            self.assertContains(r, reverse("site_outage_clip", args=[self.site.pk, o.pk, ch]))
        self.assertNotContains(r, "data-snap=")  # tidak mencoba memuat foto dari NVR yang mati
        self.assertNotContains(r, "Live Grid")

    def test_clip_message_while_nvr_still_offline(self):
        from monitoring.models import NvrOutage
        channels.save_result(self.site, self.down, now=self.t0 + timedelta(minutes=5))
        o = NvrOutage.objects.get()

        def fake(site, target, creds):
            raise kt.ClipError("NVR tidak bisa dihubungi")
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "m", "NVR_MONITOR_PASSWORD": "p"}), \
                mock.patch.object(kt, "fetch_clip", fake):
            r = self.client.get(reverse("site_outage_clip", args=[self.site.pk, o.pk, 1]))
        self.assertEqual(r.status_code, 502)
        self.assertContains(r, "NVR masih offline", status_code=502)

    def test_clip_after_recovery_uses_outage_window(self):
        from monitoring.models import NvrOutage
        channels.save_result(self.site, self.down, now=self.t0 + timedelta(minutes=5))
        channels.save_result(self.site, result(True), now=self.t0 + timedelta(minutes=20))
        o = NvrOutage.objects.get()
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "30 detik sebelum NVR offline")
        seen = []

        def fake(site, target, creds):
            seen.append(kt.search_window(target))
            return b"MP4" * 500, target.started_at - timedelta(seconds=30), target.started_at
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "m", "NVR_MONITOR_PASSWORD": "p"}), \
                mock.patch.object(kt, "fetch_clip", fake):
            r = self.client.get(reverse("site_outage_clip", args=[self.site.pk, o.pk, 2]))
            r2 = self.client.get(reverse("site_outage_clip", args=[self.site.pk, o.pk, 2]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(seen, [(self.t0 - timedelta(minutes=2), self.t0 + timedelta(minutes=6))])
        self.assertEqual(ChannelClip.objects.get().channel, 2)
        self.assertEqual(self.client.get(reverse("site_outage_clip", args=[self.site.pk, o.pk, 9])).status_code, 404)
