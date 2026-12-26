import re
import threading
from datetime import datetime, timedelta, timezone as dt_timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, rekaman
from monitoring.models import HddEvent, RecordingStatus, Site
from monitoring.roles import OPERATOR, VIEWER
from monitoring.services import dashboard_payload

NS = 'xmlns="http://www.hikvision.com/ver20/XMLSchema"'
WEEK = rekaman.DAYS


def storage(*hdds):
    items = "".join(f"<hdd><id>{i}</id><hddName>hdd{i}</hddName><status>{s}</status><capacity>1907729</capacity>"
                    f"<freeSpace>0</freeSpace><property>RW</property></hdd>" for i, s in enumerate(hdds, 1))
    return f'<?xml version="1.0"?><storage version="1.0" {NS}><hddList>{items}</hddList><nasList/></storage>'


def track(tid, enabled=True, mode="CMR", hours=("00:00:00", "24:00:00")):
    acts = "".join(
        f"<ScheduleAction><id>{i}</id><ScheduleActionStartTime><DayOfWeek>{d.title()}</DayOfWeek><TimeOfDay>{hours[0]}</TimeOfDay>"
        f"</ScheduleActionStartTime><ScheduleActionEndTime><DayOfWeek>{d.title()}</DayOfWeek><TimeOfDay>{hours[1]}</TimeOfDay>"
        f"</ScheduleActionEndTime><Actions><Record>true</Record><ActionRecordingMode>{mode}</ActionRecordingMode></Actions>"
        "</ScheduleAction>" for i, d in enumerate(WEEK, 1))
    return (f"<Track><id>{tid}</id><Channel>{tid}</Channel><Enable>true</Enable><TrackSchedule><ScheduleBlockList><ScheduleBlock>{acts}"
            "</ScheduleBlock></ScheduleBlockList></TrackSchedule><CustomExtensionList><CustomExtension><enableSchedule>"
            f"{str(enabled).lower()}</enableSchedule></CustomExtension></CustomExtensionList></Track>")


def tracks(*items):
    return f'<TrackList version="1.0" {NS}>{"".join(items)}</TrackList>'


class ParseTests(TestCase):
    def test_storage(self):
        ok = rekaman.parse_storage(storage("ok"))
        self.assertEqual((rekaman.hdd_state(ok), rekaman.capacity_text(ok)), ("normal", "2 TB"))
        self.assertEqual(rekaman.hdd_state(rekaman.parse_storage(storage())), "missing")
        self.assertEqual(rekaman.hdd_state(rekaman.parse_storage(storage("ok", "smartFailed"))), "error")
        self.assertEqual(rekaman.hdd_state(rekaman.parse_storage(storage("unformatted"))), "unformatted")
        self.assertEqual(rekaman.hdd_state(rekaman.parse_storage(storage("statusBaru"))), "unknown")

    def test_storage_other_xml_is_not_missing_hdd(self):
        with self.assertRaises(rekaman.ReadError):
            rekaman.parse_storage("<html><body>login</body></html>")

    def test_tracks(self):
        t = rekaman.parse_tracks(tracks(track(101), track(201, enabled=False), track(301, mode="MOTION")))
        self.assertEqual({k: v.enabled for k, v in t.items()}, {101: True, 201: False, 301: True})
        self.assertEqual((t[101].mode, t[301].mode), ("terus-menerus", "saat ada gerakan"))
        self.assertFalse(rekaman.parse_tracks(tracks("<Track><id>101</id><Enable>true</Enable></Track>"))[101].enabled)


class DecideTests(TestCase):
    now = datetime(2026, 12, 28, 0, 30)  # Senin 00.30: rentang 1 jam melewati pergantian minggu

    def decide(self, footage, sched, online=True, hdd=True):
        return rekaman.decide(online, footage, sched, hdd, self.now)

    def sched(self, **kw):
        return rekaman.parse_tracks(tracks(track(101, **kw)))[101]

    def test_reasons(self):
        full = self.sched()
        self.assertEqual(self.decide(True, full), "recording")
        self.assertEqual(self.decide(False, full), "no_footage")
        self.assertEqual(self.decide(False, self.sched(enabled=False)), "no_schedule")
        self.assertEqual(self.decide(None, self.sched(enabled=False)), "no_schedule")
        self.assertEqual(self.decide(False, self.sched(mode="MOTION")), "standby")
        self.assertEqual(self.decide(False, self.sched(hours=("08:00:00", "22:00:00"))), "outside")
        self.assertEqual(self.decide(False, full, hdd=False), "no_hdd")
        self.assertEqual(self.decide(False, full, online=False), "cam_down")

    def test_unknown_is_never_ok(self):
        self.assertEqual(self.decide(None, self.sched()), "scheduled")
        self.assertEqual(self.decide(False, None), "unknown")
        self.assertNotIn("scheduled", rekaman.REC_OK)
        self.assertNotIn("unknown", rekaman.REC_OK)


class Nvr(BaseHTTPRequestHandler):
    storage, tracks, recorded, search_code, seen = "", "", (), 200, []

    def log_message(self, *a):
        pass

    def _send(self, body, code=200):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        self.seen.append(self.path)
        if self.path.endswith("/System/time"):
            return self._send(f"<Time><localTime>{datetime.now(dt_timezone.utc) + timedelta(hours=7):%Y-%m-%dT%H:%M:%S}</localTime></Time>")
        body = self.storage if self.path.endswith("/Storage") else self.tracks
        return self._send(body, 200) if body else self._send("", 403)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        self.seen.append(self.path)
        if self.search_code != 200:
            return self._send("", self.search_code)
        tid = int(re.search(r"<trackID>(\d+)", body).group(1))
        if tid not in self.recorded:
            return self._send("<CMSearchResult/>")
        end = datetime.now(dt_timezone.utc) + timedelta(hours=7)
        self._send(f"<CMSearchResult><searchMatchItem><startTime>{end - timedelta(hours=1):%Y-%m-%dT%H:%M:%S}Z</startTime>"
                   f"<endTime>{end:%Y-%m-%dT%H:%M:%S}Z</endTime><playbackURI>rtsp://x</playbackURI></searchMatchItem></CMSearchResult>")


class ReadTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = HTTPServer(("127.0.0.1", 0), Nvr)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        super().tearDownClass()

    def read(self, online, **kw):
        attrs = {"storage": storage("ok"), "tracks": "", "recorded": (), "search_code": 200, "seen": [], **kw}
        with mock.patch.multiple(Nvr, **attrs):
            res = rekaman.read(f"127.0.0.1:{self.srv.server_port}", ("monitor", "x"), online)
            return res, list(Nvr.seen)

    def test_each_camera_gets_its_reason(self):
        res, _ = self.read({1: True, 2: True, 3: False, 4: True},
                           tracks=tracks(track(101), track(201, enabled=False), track(301)), recorded=(101,))
        self.assertEqual(res.state, "normal")
        self.assertEqual({k: v[0] for k, v in res.channels.items()},
                         {1: "recording", 2: "no_schedule", 3: "cam_down", 4: "unknown"})

    def test_missing_hdd(self):
        res, _ = self.read({1: True}, storage=storage(), tracks=tracks(track(101)))
        self.assertEqual((res.state, res.channels[1][0]), ("missing", "no_hdd"))

    def test_forbidden_stops_after_one_request(self):
        res, seen = self.read({1: True, 2: True}, storage="")
        self.assertEqual((res.state, res.channels, len(seen)), ("no_access", None, 1))

    def test_no_playback_permission_is_not_recording_proof(self):
        res, seen = self.read({1: True, 2: True}, tracks=tracks(track(101), track(201)), search_code=403)
        self.assertEqual({v[0] for v in res.channels.values()}, {"scheduled"})
        self.assertEqual(sum("search" in p for p in seen), 1)


class SaveAndPageTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1, nvr_host="192.168.31.100",
                                        probe_target="203.0.113.10:3881", channel_capacity=4, channel_check=True)
        Site.objects.update(created_at=timezone.now() - timedelta(days=1))
        self.now = timezone.now()
        channels.save_result(self.site, channels.PollResult(ok=True, channels=[
            channels.Channel(1, True, name="Kasir"), channels.Channel(2, True, name="Gudang")]), now=self.now)

    def save(self, state, chans=None, at=None):
        return rekaman.save(self.site, rekaman.ReadResult(state=state, channels=chans), at or self.now)

    def login(self, role):
        u = User.objects.create_user(role.lower(), password="x-pass-12345")
        u.groups.add(Group.objects.get(name=role))
        self.client.force_login(u)

    def test_problem_needs_two_reads_and_history_closes(self):
        t = self.now - timedelta(hours=1)
        self.save("normal", at=t)
        self.save("missing", at=t + timedelta(minutes=5))
        self.assertEqual(RecordingStatus.objects.get().hdd_state, "normal")
        self.save("missing", at=t + timedelta(minutes=10))
        self.assertEqual(RecordingStatus.objects.get().hdd_state, "missing")
        self.save("normal", at=t + timedelta(minutes=15))
        self.assertEqual(HddEvent.objects.get().ended_at, t + timedelta(minutes=15))
        self.assertIsNone(self.save(""))  # NVR putus di tengah jalan

    def test_dashboard_and_pages(self):
        self.save("normal", {1: ("recording", "terus-menerus"), 2: ("no_schedule", "")})
        d = dashboard_payload()
        self.assertEqual((d["counts"]["rec"], d["counts"]["rec_cam"], d["counts"]["cam"]), (1, 1, 0))
        rec = d["sites"][0]["rec"]
        self.assertEqual((rec["hdd"], rec["ok"], rec["known"]), ("HDD normal", 1, 2))
        self.assertEqual(rec["reasons"], ["CH2 Gudang: jadwal belum diatur"])
        self.login(OPERATOR)
        r = self.client.get(reverse("recording_page") + "?f=kamera")
        self.assertContains(r, "CH2 Gudang: jadwal belum diatur")
        self.assertNotContains(self.client.get(reverse("recording_page") + "?f=normal"), "Muntilan</a>")
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "Hardisk NVR")
        self.assertContains(r, "Tidak merekam")

    def test_hdd_problem_and_stale_data(self):
        self.save("missing", {1: ("no_hdd", ""), 2: ("no_hdd", "")})
        self.assertEqual(dashboard_payload()["counts"]["rec_hdd"], 1)
        RecordingStatus.objects.update(checked_at=self.now - timedelta(hours=1))
        d = dashboard_payload()
        self.assertEqual((d["counts"]["rec"], d["sites"][0]["rec"]), (0, None))

    def test_unconfirmed_recording_is_not_normal(self):
        self.save("normal", {1: ("scheduled", ""), 2: ("recording", "")})
        rows, counts = rekaman.overview([self.site], None)
        self.assertEqual((counts["normal"], counts["lain"]), (0, 1))

    def test_viewer_cannot_open_page_but_sees_cameras(self):
        self.save("normal", {1: ("recording", ""), 2: ("no_schedule", "")})
        self.login(VIEWER)
        self.assertIn(self.client.get(reverse("recording_page")).status_code, (302, 403))
        self.assertContains(self.client.get(reverse("site_cameras", args=[self.site.pk])), "jadwal belum diatur")

    def test_only_enabled_sites_are_read_and_recording_every_15_minutes(self):
        calls = []

        def reader(address, creds, online, with_recording):
            calls.append(with_recording)
            return rekaman.ReadResult(state="normal", channels={1: ("recording", "")} if with_recording else None)

        self.assertEqual(rekaman.check_all(("m", "p"), reader=reader), 0)
        call_command("cek_rekaman", aktifkan=["1"], stdout=StringIO())
        rekaman.check_all(("m", "p"), reader=reader, now=self.now)
        rekaman.check_all(("m", "p"), reader=reader, now=self.now + timedelta(minutes=5))
        rekaman.check_all(("m", "p"), reader=reader, now=self.now + timedelta(minutes=15))
        self.assertEqual(calls, [True, False, True])
        call_command("cek_rekaman", aktifkan=["semua"], stdout=StringIO())
        self.assertEqual(rekaman.scope(), "semua")

    def test_no_access_waits_before_retry(self):
        self.save("no_access")
        rekaman.set_scope("semua")
        self.assertEqual(rekaman.check_all(("m", "p"), reader=mock.Mock(side_effect=AssertionError)), 0)
