from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring import autofill, channels, nvr_admin
from monitoring import status as st
from monitoring.models import AuditLog, CameraFill, ChannelPoll, ChannelStatus, Site
from monitoring.roles import ADMIN, OPERATOR


def ok_result(model="DS-7608NI-K2/8P"):
    return channels.PollResult(ok=True, channels=[
        channels.Channel(channel=1, online=True, detail="connect", name="Kasir"),
        channels.Channel(channel=2, online=True, detail="connect", name="Gudang"),
        channels.Channel(channel=3, online=False, detail="netUnreachable", name="Depan"),
    ], model=model)


def fail_result():
    return channels.PollResult(ok=False, error="NVR tidak bisa dihubungi: timed out")


def auth_result():
    return channels.PollResult(ok=False, error="Login akun monitor ditolak NVR", auth_rejected=True)


class Poller:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, address, creds, **kw):
        self.calls.append(address)
        return self.results.pop(0)


CREDS = ("monitor", "x")


class AutofillTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-138", name="Rungkut SBY", router_number=138,
                                        nvr_host="192.168.238.100", probe_target="157.15.139.5:4018",
                                        camera_count=4)
        self.now = timezone.now()

    def run_fill(self, status, poll, minutes=0, force=False):
        return autofill.run(CREDS, now=self.now + timedelta(minutes=minutes), poll=poll,
                            statuses={self.site.pk: status}, force=force)

    def test_capacity_from_model(self):
        self.assertEqual(autofill.capacity_from_model("DS-7608NI-K2/8P"), 8)
        self.assertEqual(autofill.capacity_from_model("DS-7732NI-I4"), 32)
        self.assertEqual(autofill.capacity_from_model("DS-7104NI-Q1/M"), 4)
        self.assertEqual(autofill.capacity_from_model("iDS-9616NXI"), 16)
        self.assertIsNone(autofill.capacity_from_model("DS-7610NI"))
        self.assertIsNone(autofill.capacity_from_model(""))

    def test_incomplete_sites(self):
        self.assertTrue(autofill.is_incomplete(self.site))
        channels.save_result(self.site, ok_result())
        self.assertTrue(autofill.is_incomplete(self.site))  # belum dipantau per kanal
        Site.objects.filter(pk=self.site.pk).update(channel_check=True)
        self.assertFalse(autofill.is_incomplete(self.site))
        no_addr = Site.objects.create(site_id="S23-139", name="X", router_number=139, nvr_host="192.168.239.100")
        self.assertFalse(autofill.is_incomplete(no_addr))

    def test_offline_site_waits_then_fills_when_online(self):
        poll = Poller(ok_result())
        self.assertEqual(self.run_fill(st.OFFLINE, poll), [])
        fill = CameraFill.objects.get(site=self.site)
        self.assertEqual(fill.state, CameraFill.WAITING)
        self.assertEqual(poll.calls, [])

        done = self.run_fill(st.ONLINE, poll, minutes=5)
        self.assertEqual(len(done), 1)
        self.site.refresh_from_db()
        fill.refresh_from_db()
        self.assertEqual(fill.state, CameraFill.DONE)
        self.assertTrue(self.site.channel_check)
        self.assertEqual(self.site.channel_capacity, 8)
        self.assertEqual(ChannelStatus.objects.filter(site=self.site).count(), 3)
        self.assertFalse(autofill.is_incomplete(self.site))
        logs = list(AuditLog.objects.filter(site=self.site, action="camera_fill").values_list("summary", flat=True))
        self.assertTrue(any("online kembali" in s for s in logs))
        self.assertTrue(any("terisi otomatis: 2/3 kamera aktif" in s and "kapasitas 8 kanal" in s for s in logs))
        # Putaran berikutnya tidak membaca lagi lewat isi otomatis (cek_kanal yang mengambil alih).
        self.assertEqual(self.run_fill(st.ONLINE, poll, minutes=10), [])

    def test_unknown_status_does_nothing(self):
        poll = Poller()
        self.assertEqual(self.run_fill(st.UNKNOWN, poll), [])
        self.assertFalse(CameraFill.objects.filter(site=self.site).exists())

    def test_retries_on_schedule_then_gives_up(self):
        poll = Poller(*[fail_result()] * 6)
        self.run_fill(st.ONLINE, poll)
        fill = CameraFill.objects.get(site=self.site)
        self.assertEqual((fill.state, fill.attempts), (CameraFill.TRYING, 1))
        self.assertEqual(fill.next_try_at, self.now + timedelta(minutes=5))
        # Belum waktunya: tidak dicoba.
        self.assertEqual(self.run_fill(st.ONLINE, poll, minutes=3), [])
        elapsed = 0
        for delay in autofill.RETRY_MINUTES:
            elapsed += delay
            self.assertEqual(len(self.run_fill(st.ONLINE, poll, minutes=elapsed)), 1)
        fill.refresh_from_db()
        self.assertEqual((fill.state, fill.attempts), (CameraFill.FAILED, 6))
        self.assertEqual(elapsed, 105)  # sekitar 1 jam 45 menit
        self.assertTrue(AuditLog.objects.filter(site=self.site, summary__contains="gagal diambil otomatis").exists())
        # Gagal: tidak dicoba lagi sampai NVR offline lalu online lagi.
        self.assertEqual(self.run_fill(st.ONLINE, poll, minutes=200), [])
        self.run_fill(st.OFFLINE, poll, minutes=210)
        fill.refresh_from_db()
        self.assertEqual(fill.state, CameraFill.WAITING)

    def test_success_after_retry(self):
        poll = Poller(fail_result(), ok_result())
        self.run_fill(st.ONLINE, poll)
        self.run_fill(st.ONLINE, poll, minutes=5)
        fill = CameraFill.objects.get(site=self.site)
        self.assertEqual((fill.state, fill.attempts), (CameraFill.DONE, 2))

    def test_auth_rejected_pauses_and_asks_for_account(self):
        poll = Poller(auth_result())
        self.run_fill(st.ONLINE, poll)
        fill = CameraFill.objects.get(site=self.site)
        self.assertEqual(fill.state, CameraFill.NEED_ACCOUNT)
        self.assertEqual(fill.next_try_at, self.now + autofill.NEED_ACCOUNT_RETRY)
        self.assertIsNotNone(ChannelPoll.objects.get(site=self.site).retry_after)
        # Tidak ada login berulang dalam 12 jam.
        for m in (5, 60, 300):
            self.assertEqual(self.run_fill(st.ONLINE, poll, minutes=m), [])
        self.assertEqual(len(poll.calls), 1)
        self.assertIn("akun monitor", autofill.state_text(fill, self.site))
        self.assertIn("--router 138", autofill.state_text(fill, self.site))

    def test_opted_out_site_is_left_alone(self):
        autofill.set_opt_out(self.site, True)
        self.assertFalse(autofill.is_incomplete(self.site))
        self.assertEqual(self.run_fill(st.ONLINE, Poller()), [])

    def test_force_ignores_schedule(self):
        poll = Poller(fail_result(), ok_result())
        self.run_fill(st.ONLINE, poll)
        self.assertEqual(len(self.run_fill(st.ONLINE, poll, minutes=1, force=True)), 1)
        self.assertEqual(CameraFill.objects.get(site=self.site).state, CameraFill.DONE)

    def test_cek_kanal_runs_autofill(self):
        with mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "x"}), \
                mock.patch.object(channels, "poll_nvr", Poller(ok_result())), \
                mock.patch.object(autofill.channels, "check_all", return_value=[]), \
                mock.patch("monitoring.status.get_snapshot") as snap:
            snap.return_value = st.Snapshot(source="t", reachable=True, checked_at=self.now,
                                            statuses={self.site.pk: st.SiteStatus(st.ONLINE)})
            out = StringIO()
            call_command("cek_kanal", "--quiet", stdout=out)
        self.assertIn("Isi otomatis R138 Rungkut SBY: Selesai", out.getvalue())
        self.site.refresh_from_db()
        self.assertTrue(self.site.channel_check)


class AutofillViewTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-138", name="Rungkut SBY", router_number=138,
                                        nvr_host="192.168.238.100", probe_target="157.15.139.5:4018")
        self.admin = User.objects.create_user("adm", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        self.op = User.objects.create_user("op", password="x-pass-12345")
        self.op.groups.add(Group.objects.get(name=OPERATOR))
        self.url = reverse("site_camera_fill", args=[self.site.pk])
        self.env = mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "x"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_detail_shows_box_and_button_for_admin_only(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "Data kamera belum lengkap")
        self.assertContains(r, "Ambil data sekarang")
        self.client.force_login(self.op)
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "Data kamera belum lengkap")
        self.assertNotContains(r, "Ambil data sekarang")
        self.assertEqual(self.client.post(self.url).status_code, 403)

    def test_fill_now_button(self):
        self.client.force_login(self.admin)
        with mock.patch.object(channels, "poll_nvr", Poller(ok_result())):
            r = self.client.post(self.url, follow=True)
        self.assertContains(r, "berhasil diambil: 3 kanal terbaca")
        self.assertNotContains(r, "Data kamera belum lengkap")
        self.assertContains(r, "Kamera per kanal")
        log = AuditLog.objects.get(site=self.site, action="camera_fill")
        self.assertEqual(log.user, self.admin)
        self.assertIn("lewat tombol Ambil data sekarang", log.summary)

    def test_need_account_form_creates_monitor_account(self):
        self.client.force_login(self.admin)
        with mock.patch.object(channels, "poll_nvr", Poller(auth_result())):
            self.client.post(self.url)
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, "Buat akun monitor")
        self.assertContains(r, 'name="admin_password"')
        setup = mock.Mock(return_value=nvr_admin.SetupResult(True, "akun dibuat, Live View aktif", created=True,
                                                              live_view=True, poll=ok_result()))
        with mock.patch.object(nvr_admin, "setup_monitor", setup):
            r = self.client.post(self.url, {"admin_user": "admin", "admin_password": "Admin-Rahasia-9"}, follow=True)
        setup.assert_called_once_with("157.15.139.5:4018", ("admin", "Admin-Rahasia-9"), ("monitor", "x"))
        self.assertContains(r, "berhasil diambil")
        self.assertEqual(CameraFill.objects.get(site=self.site).state, CameraFill.DONE)
        self.assertTrue(AuditLog.objects.filter(site=self.site, action="monitor").exists())
        for log in AuditLog.objects.all():
            self.assertNotIn("Admin-Rahasia-9", log.summary + str(log.changes))

    def test_dashboard_marks_incomplete_online_site(self):
        self.client.force_login(self.admin)
        with mock.patch("monitoring.status.get_snapshot") as snap:
            snap.return_value = st.Snapshot(source="t", reachable=True, checked_at=timezone.now(),
                                            statuses={self.site.pk: st.SiteStatus(st.ONLINE)})
            data = self.client.get(reverse("status_api")).json()
        row = next(s for s in data["sites"] if s["pk"] == self.site.pk)
        self.assertEqual(row["fill"]["label"], "menunggu diambil")

    def test_unticking_channel_check_opts_out(self):
        Site.objects.filter(pk=self.site.pk).update(channel_check=True)
        self.site.refresh_from_db()
        autofill.set_opt_out(self.site, True)
        self.assertTrue(CameraFill.objects.get(site=self.site).opted_out)
        autofill.set_opt_out(self.site, False)
        self.assertFalse(CameraFill.objects.get(site=self.site).opted_out)
