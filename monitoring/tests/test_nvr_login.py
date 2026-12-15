from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, nvr_admin, nvr_login
from monitoring import status as st
from monitoring.models import AuditLog, ChannelPoll, ChannelStatus, NvrTempLogin, Site
from monitoring.roles import ADMIN, OPERATOR

MON = ("monitor", "x")
PW = "Admin-Rahasia-9"
SERIAL_NEW = "DS-7608NI-K2/8P0820200101CCRRD94609125WCVU"  # SN pendek D94609125


def ok_result(serial=""):
    return channels.PollResult(ok=True, channels=[
        channels.Channel(channel=1, online=True, detail="connect", name="Kasir"),
        channels.Channel(channel=2, online=False, detail="netUnreachable", name="Gudang"),
    ], serial=serial, model="DS-7608NI-K2/8P")


def auth_result():
    return channels.PollResult(ok=False, error="Login akun monitor ditolak NVR", auth_rejected=True)


class Poller:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def __call__(self, address, creds, **kw):
        self.calls.append(creds)
        return self.results.pop(0)


class Base(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-050", name="Bali Malboro", router_number=50,
                                        nvr_host="192.168.50.100", probe_target="203.0.113.50:4050",
                                        nvr_sn="E11111111", channel_capacity=8, channel_check=True)
        self.now = timezone.now()
        # Pembacaan terakhir: login akun monitor ditolak (NVR baru, akun monitor belum ada).
        channels.save_result(self.site, auth_result(), self.now)


class TempLoginTests(Base):
    def test_encrypt_roundtrip_and_not_plain(self):
        token = nvr_login.encrypt(PW)
        self.assertNotIn(PW, token)
        self.assertEqual(nvr_login.decrypt(token), PW)
        with override_settings(SECRET_KEY="kunci-lain"):
            self.assertIsNone(nvr_login.decrypt(token))

    def test_login_failed_flag(self):
        poll = ChannelPoll.objects.get(site=self.site)
        self.assertTrue(channels.login_failed(poll))
        channels.save_result(self.site, ok_result(), self.now)
        self.assertFalse(channels.login_failed(ChannelPoll.objects.get(site=self.site)))

    def test_check_all_uses_temp_login_then_switches_back(self):
        nvr_login.save_temp(self.site, None, "admin", PW, self.now)
        ChannelPoll.objects.filter(site=self.site).update(retry_after=None)
        # Akun monitor baru dicoba lagi setelah 6 jam: sekarang langsung pakai akun sementara.
        poll = Poller(ok_result())
        channels.check_all(MON, poll=poll)
        self.assertEqual(poll.calls, [("admin", PW)])
        self.assertTrue(ChannelPoll.objects.get(site=self.site).ok)
        # 6 jam kemudian akun monitor dicoba dulu; masih ditolak -> akun sementara.
        NvrTempLogin.objects.filter(site=self.site).update(monitor_checked_at=self.now - timedelta(hours=7))
        poll = Poller(auth_result(), ok_result())
        channels.check_all(MON, poll=poll)
        self.assertEqual(poll.calls, [MON, ("admin", PW)])
        self.assertTrue(ChannelPoll.objects.get(site=self.site).ok)
        self.assertTrue(NvrTempLogin.objects.filter(site=self.site).exists())
        # Akun monitor sudah dibuat: kembali ke akun monitor, akun sementara dihapus.
        NvrTempLogin.objects.filter(site=self.site).update(monitor_checked_at=self.now - timedelta(hours=7))
        poll = Poller(ok_result())
        channels.check_all(MON, poll=poll)
        self.assertEqual(poll.calls, [MON])
        self.assertFalse(NvrTempLogin.objects.filter(site=self.site).exists())
        self.assertTrue(AuditLog.objects.filter(site=self.site, action="nvr_login",
                                                summary__contains="kembali memakai akun monitor").exists())

    def test_temp_login_rejected_message(self):
        nvr_login.save_temp(self.site, None, "admin", PW, self.now)
        ChannelPoll.objects.filter(site=self.site).update(retry_after=None)
        channels.check_all(MON, poll=Poller(auth_result()))
        poll = ChannelPoll.objects.get(site=self.site)
        self.assertEqual(poll.error, "Login akun sementara admin ditolak NVR")
        self.assertTrue(channels.login_failed(poll))


class ReloginViewTests(Base):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user("adm", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        self.op = User.objects.create_user("op", password="x-pass-12345")
        self.op.groups.add(Group.objects.get(name=OPERATOR))
        self.url = reverse("site_nvr_login", args=[self.site.pk])
        env = mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "x"})
        env.start()
        self.addCleanup(env.stop)

    def assert_no_password_leak(self):
        for log in AuditLog.objects.all():
            self.assertNotIn(PW, log.summary + str(log.changes))
        for t in NvrTempLogin.objects.all():
            self.assertNotIn(PW, t.password_enc)

    def test_button_on_detail_admin_only(self):
        self.client.force_login(self.admin)
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertContains(r, 'data-dialog="login-nvr"')
        self.assertContains(r, 'id="login-nvr"')
        self.client.force_login(self.op)
        r = self.client.get(reverse("site_detail", args=[self.site.pk]))
        self.assertNotContains(r, 'id="login-nvr"')
        self.assertEqual(self.client.post(self.url, {"username": "admin", "password": PW}).status_code, 403)

    def test_dashboard_payload_flags(self):
        self.client.force_login(self.admin)
        with mock.patch("monitoring.status.get_snapshot") as snap:
            snap.return_value = st.Snapshot(source="t", reachable=True, checked_at=timezone.now(),
                                            statuses={self.site.pk: st.SiteStatus(st.ONLINE)})
            data = self.client.get(reverse("status_api")).json()
        row = next(s for s in data["sites"] if s["pk"] == self.site.pk)
        self.assertTrue(data["can_admin"])
        self.assertTrue(row["chan"]["login_failed"])
        self.assertEqual(row["chan"]["temp_user"], "")

    def test_creates_monitor_and_rereads(self):
        self.client.force_login(self.admin)
        setup = mock.Mock(return_value=nvr_admin.SetupResult(True, "akun dibuat, Live View aktif", created=True,
                                                              live_view=True, poll=ok_result(SERIAL_NEW)))
        with mock.patch.object(nvr_admin, "setup_monitor", setup):
            r = self.client.post(self.url, {"username": "admin", "password": PW}, follow=True)
        setup.assert_called_once_with("203.0.113.50:4050", ("admin", PW), MON)
        self.assertContains(r, "Akun monitor siap")
        self.assertContains(r, "berbeda dengan SN di CMS")  # NVR baru, SN di CMS masih yang lama
        poll = ChannelPoll.objects.get(site=self.site)
        self.assertTrue(poll.ok)
        self.assertIsNone(poll.retry_after)
        self.assertEqual(ChannelStatus.objects.filter(site=self.site).count(), 2)
        self.assertFalse(NvrTempLogin.objects.exists())
        self.assert_no_password_leak()

    def test_wrong_password_and_limit(self):
        self.client.force_login(self.admin)
        setup = mock.Mock(return_value=nvr_admin.SetupResult(False, "password admin ditolak NVR", admin_rejected=True))
        with mock.patch.object(nvr_admin, "setup_monitor", setup):
            for _ in range(3):
                r = self.client.post(self.url, {"username": "admin", "password": PW}, follow=True)
            self.assertContains(r, "ditolak NVR")
            r = self.client.post(self.url, {"username": "admin", "password": PW}, follow=True)
        self.assertEqual(setup.call_count, 3)
        self.assertContains(r, "3 kali ditolak")
        self.assert_no_password_leak()

    def test_create_fails_offers_then_uses_temp(self):
        self.client.force_login(self.admin)
        fail = nvr_admin.SetupResult(False, "NVR menolak: HTTP 403")
        with mock.patch.object(nvr_admin, "setup_monitor", mock.Mock(return_value=fail)):
            r = self.client.post(self.url, {"username": "admin", "password": PW}, follow=True)
        self.assertContains(r, "Pakai akun ini sementara")
        self.assertFalse(NvrTempLogin.objects.exists())

        poll = Poller(ok_result())
        with mock.patch.object(nvr_admin, "setup_monitor", mock.Mock(return_value=fail)), \
                mock.patch.object(channels, "poll_nvr", poll):
            r = self.client.post(self.url, {"username": "admin", "password": PW, "use_temp": "1"}, follow=True)
        self.assertEqual(poll.calls, [("admin", PW)])
        self.assertContains(r, "memakai akun sementara admin")
        self.assertContains(r, "Memakai akun sementara")
        temp = NvrTempLogin.objects.get(site=self.site)
        self.assertEqual(nvr_login.decrypt(temp.password_enc), PW)
        self.assertTrue(ChannelPoll.objects.get(site=self.site).ok)
        self.assert_no_password_leak()
        # Snapshot memakai akun sementara.
        self.assertEqual(nvr_login.creds_for(self.site, MON), ("admin", PW))
        # Admin menghapus akun sementara.
        r = self.client.post(self.url, {"action": "hapus-sementara"}, follow=True)
        self.assertFalse(NvrTempLogin.objects.exists())
        self.assertEqual(nvr_login.creds_for(self.site, MON), MON)
