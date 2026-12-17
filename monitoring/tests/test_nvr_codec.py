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


def main_chan(codec="H.264", smart="false", profile="<H264Profile>Main</H264Profile>", with_smart=True):
    sc = f"<SmartCodec><enabled>{smart}</enabled></SmartCodec>" if with_smart else ""
    return (f"<StreamingChannel {NS}><id>101</id><Video><videoCodecType>{codec}</videoCodecType>"
            f"<videoResolutionWidth>2560</videoResolutionWidth>{profile}{sc}</Video></StreamingChannel>")


class MainStreamTests(SimpleTestCase):
    def test_mainstream_ids(self):
        self.assertEqual(nvr_codec.mainstream_ids(LIST), [101, 201])

    def test_to_h265plus(self):
        out = nvr_codec.to_h265plus(main_chan())
        self.assertEqual(nvr_codec.read_codec(out), ("H.265", True))
        self.assertIn("<H265Profile>Main</H265Profile>", out)
        self.assertNotIn("H264Profile", out)
        self.assertIn("<videoResolutionWidth>2560</videoResolutionWidth>", out)
        self.assertFalse(nvr_codec.needs_h265plus(out))

    def test_needs_h265plus(self):
        self.assertTrue(nvr_codec.needs_h265plus(main_chan(codec="H.265", smart="false", profile="")))
        self.assertFalse(nvr_codec.needs_h265plus(main_chan(codec="H.265", smart="true", profile="")))
        # Kamera tanpa Smart Codec: H.265 biasa sudah cukup.
        self.assertFalse(nvr_codec.needs_h265plus(main_chan(codec="H.265", profile="", with_smart=False)))

    def test_fix_mainstreams_only_puts_main(self):
        states = {101: main_chan(), 201: main_chan(with_smart=False)}
        calls = []

        def fake(opener, url, method="GET", body=None):
            calls.append((method, url))
            if url.endswith("/channels"):
                return LIST
            sid = int(url.rsplit("/", 1)[1])
            if method == "PUT":
                states[sid] = body
                return "<ResponseStatus><statusString>OK</statusString></ResponseStatus>"
            return states[sid]

        with mock.patch.object(nvr_codec, "_request", side_effect=fake):
            res = nvr_codec.fix_mainstreams("1.2.3.4:80", ("admin", "x"), apply=True)
        self.assertEqual(sorted(u.rsplit("/", 1)[1] for m, u in calls if m == "PUT"), ["101", "201"])
        self.assertEqual([r.after for r in res.rows], ["H.265 + Smart Codec", "H.265"])
        self.assertEqual(nvr_codec.summary(res, nvr_codec.MAIN),
                         "2 main-stream diubah ke H.265+ (1 kamera tidak mendukung H.265+, memakai H.265 biasa)")


class SetCodecsTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-150", name="Ubud", router_number=150, nvr_host="h150",
                                        probe_target="1.2.3.4:4030", channel_capacity=8)

    def test_both_streams(self):
        from monitoring import nvr_login
        from monitoring.models import AuditLog
        main = nvr_codec.NvrResult(True, rows=[nvr_codec.ChannelResult(101, "H.264", "H.265 + Smart Codec", changed=True)])
        sub = nvr_codec.NvrResult(True, rows=[nvr_codec.ChannelResult(102, "H.264", "H.264")])
        out = nvr_login.set_codecs(self.site, None, "admin", "x", fix_main=lambda *a, **k: main,
                                   fix_sub=lambda *a, **k: sub)
        self.assertTrue(out.ok)
        self.assertEqual(out.message, "1 main-stream diubah ke H.265+; semua sub-stream sudah H.264.")
        log = AuditLog.objects.get(site=self.site, action="stream_codec")
        self.assertIn("H.265+", log.summary)

    def test_rejected_tries_once_and_counts(self):
        from monitoring import nvr_login
        seen = []

        def rejected(*a, **k):
            seen.append(1)
            return nvr_codec.NvrResult(False, "login admin ditolak", admin_rejected=True)
        out = nvr_login.set_codecs(self.site, None, "admin", "salah", fix_main=rejected, fix_sub=rejected)
        self.assertFalse(out.ok)
        self.assertEqual(len(seen), 1)
        self.assertIn("ditolak", out.message)
        self.assertEqual(nvr_login.recent_rejects(self.site), 1)


class CodecViewTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from monitoring.roles import ADMIN, set_role
        self.site = Site.objects.create(site_id="S23-151", name="Kuta", router_number=151, nvr_host="h151",
                                        probe_target="1.2.3.4:4031", channel_capacity=8)
        self.admin = User.objects.create_user("adm", password="pw-panjang-123")
        set_role(self.admin, ADMIN)

    def test_admin_post_calls_set_codecs(self):
        from monitoring import nvr_login
        self.client.force_login(self.admin)
        with mock.patch.object(nvr_login, "set_codecs", return_value=nvr_login.Outcome(True, "OK.")) as m:
            r = self.client.post(f"/sites/{self.site.pk}/codec-nvr/",
                                 {"username": "admin", "password": "x", "main_h265": "1"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(m.call_args.kwargs, {"main": True, "sub": False})

    def test_detail_shows_button_for_admin(self):
        self.client.force_login(self.admin)
        r = self.client.get(f"/sites/{self.site.pk}/")
        self.assertContains(r, 'data-dialog="atur-codec"')
