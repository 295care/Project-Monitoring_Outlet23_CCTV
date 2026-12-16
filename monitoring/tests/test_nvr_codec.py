from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from monitoring import nvr_codec
from monitoring.models import Site
from monitoring.nvr_admin import AdminRejected

NS = 'xmlns="http://www.hikvision.com/ver20/XMLSchema"'
LIST = f"""<StreamingChannelList {NS}>
<StreamingChannel><id>101</id></StreamingChannel><StreamingChannel><id>102</id></StreamingChannel>
<StreamingChannel><id>201</id></StreamingChannel><StreamingChannel><id>202</id></StreamingChannel>
</StreamingChannelList>"""


def chan(codec="H.265", smart="true", profile="<H265Profile>Main</H265Profile>"):
    return (f"<StreamingChannel {NS}><id>102</id><Video><videoCodecType>{codec}</videoCodecType>"
            f"<videoResolutionWidth>640</videoResolutionWidth>{profile}"
            f"<SmartCodec><enabled>{smart}</enabled></SmartCodec></Video></StreamingChannel>")


class CodecTextTests(SimpleTestCase):
    def test_substream_ids(self):
        self.assertEqual(nvr_codec.substream_ids(LIST), [102, 202])

    def test_read_and_needs_change(self):
        self.assertEqual(nvr_codec.read_codec(chan()), ("H.265", True))
        self.assertTrue(nvr_codec.needs_change(chan(codec="H.264", smart="true")))
        self.assertFalse(nvr_codec.needs_change(chan(codec="H.264", smart="false", profile="")))

    def test_to_h264_keeps_other_fields(self):
        out = nvr_codec.to_h264(chan())
        self.assertEqual(nvr_codec.read_codec(out), ("H.264", False))
        self.assertIn("<H264Profile>Main</H264Profile>", out)
        self.assertNotIn("H265Profile", out)
        self.assertIn("<videoResolutionWidth>640</videoResolutionWidth>", out)
        self.assertIn(NS, out)


class FixTests(SimpleTestCase):
    def run_fake(self, apply, states):
        calls = []

        def fake(opener, url, method="GET", body=None):
            calls.append((method, url))
            if url.endswith("/channels"):
                return LIST
            sid = int(url.rsplit("/", 1)[1])
            if method == "PUT":
                states[sid] = body
                return "<ResponseStatus><statusCode>1</statusCode><statusString>OK</statusString></ResponseStatus>"
            return states[sid]

        with mock.patch.object(nvr_codec, "_request", side_effect=fake):
            return nvr_codec.fix_substreams("1.2.3.4:80", ("admin", "x"), apply=apply), calls

    def test_check_only_never_puts(self):
        res, calls = self.run_fake(False, {102: chan(), 202: chan(codec="H.264", smart="false", profile="")})
        self.assertTrue(res.ok)
        self.assertFalse(any(m == "PUT" for m, _ in calls))
        self.assertEqual([r.before for r in res.rows], ["H.265 + Smart Codec", "H.264"])

    def test_apply_changes_only_what_needs_it(self):
        states = {102: chan(), 202: chan(codec="H.264", smart="false", profile="")}
        res, calls = self.run_fake(True, states)
        self.assertEqual([u for m, u in calls if m == "PUT"], ["http://1.2.3.4:80/ISAPI/Streaming/channels/102"])
        self.assertTrue(res.rows[0].changed)
        self.assertEqual(res.rows[0].after, "H.264")

    def test_admin_rejected_stops(self):
        with mock.patch.object(nvr_codec, "_request", side_effect=AdminRejected()):
            res = nvr_codec.fix_substreams("1.2.3.4:80", ("admin", "x"), apply=True)
        self.assertFalse(res.ok)
        self.assertTrue(res.admin_rejected)


class CommandTests(TestCase):
    def setUp(self):
        for r in (23, 61, 102):
            Site.objects.create(site_id=f"S23-{r:03d}", name=f"Outlet {r}", router_number=r,
                                nvr_host=f"192.168.{r}.100", probe_target=f"10.0.0.{r}:80", channel_capacity=4)

    def test_semua_asks_again_for_rejected_nvr(self):
        seen = []

        def fake(address, creds, apply=False):
            seen.append((address, creds[1], apply))
            if address == "10.0.0.23:80" and creds[1] != "khusus":
                return nvr_codec.NvrResult(False, "login admin ditolak", admin_rejected=True)
            return nvr_codec.NvrResult(True, rows=[nvr_codec.ChannelResult(102, "H.265", "H.264", changed=True)])

        out = StringIO()
        with mock.patch.object(nvr_codec, "fix_substreams", side_effect=fake), \
                mock.patch("getpass.getpass", side_effect=["umum", "khusus"]):
            call_command("substream_h264", "--ubah", "--semua", stdout=out)
        self.assertEqual([p for _, p, _ in seen], ["umum", "umum", "umum", "khusus"])
        self.assertIn("Diubah ke H.264: 3 sub-stream", out.getvalue())

    def test_enter_skips_and_prints_retry_command(self):
        def fake(address, creds, apply=False):
            if address == "10.0.0.23:80":
                return nvr_codec.NvrResult(False, "login admin ditolak", admin_rejected=True)
            return nvr_codec.NvrResult(True)

        out = StringIO()
        with mock.patch.object(nvr_codec, "fix_substreams", side_effect=fake), \
                mock.patch("getpass.getpass", side_effect=["umum", ""]):
            call_command("substream_h264", "--ubah", "--semua", stdout=out)
        self.assertIn("sudo outlet23-h264 --ubah 23", out.getvalue())


class LiveSemuaTests(TestCase):
    def test_aktifkan_semua_sets_rtsp_port(self):
        a = Site.objects.create(site_id="S23-061", name="Teras", router_number=61, nvr_host="h61",
                                probe_target="1.2.3.4:3941", channel_capacity=4)
        b = Site.objects.create(site_id="S23-102", name="Mojo", router_number=102, nvr_host="h102",
                                probe_target="1.2.3.4:3982", channel_capacity=8, live_port=0)
        c = Site.objects.create(site_id="S23-005", name="Tanpa alamat", router_number=5, nvr_host="h5",
                                probe_target="", channel_capacity=4)
        out = StringIO()
        call_command("live_view", "--aktifkan-semua", stdout=out)
        for s in (a, b, c):
            s.refresh_from_db()
        self.assertEqual((a.live_port, b.live_port, c.live_port), (5601, 5642, None))
        self.assertIn("2 site", out.getvalue())


class ReloginCodecTests(TestCase):
    def test_fix_codec_summary_and_audit(self):
        from monitoring import nvr_login
        from monitoring.models import AuditLog
        site = Site.objects.create(site_id="S23-142", name="Tabanan", router_number=142, nvr_host="h142",
                                   probe_target="1.2.3.4:4022", channel_capacity=8)
        res = nvr_codec.NvrResult(True, rows=[nvr_codec.ChannelResult(502, "H.265", "H.264", changed=True),
                                              nvr_codec.ChannelResult(102, "H.264", "H.264")])
        text = nvr_login.fix_codec(site, None, "admin", "x", fix=lambda *a, **k: res)
        self.assertEqual(text, "1 sub-stream diubah ke H.264")
        self.assertTrue(AuditLog.objects.filter(site=site, action="stream_codec").exists())

    def test_fix_codec_never_raises(self):
        from monitoring import nvr_login
        site = Site.objects.create(site_id="S23-143", name="X", router_number=143, nvr_host="h143",
                                   probe_target="1.2.3.4:4023", channel_capacity=4)

        def boom(*a, **k):
            raise OSError("putus")
        self.assertIn("belum diubah", nvr_login.fix_codec(site, None, "admin", "x", fix=boom))
