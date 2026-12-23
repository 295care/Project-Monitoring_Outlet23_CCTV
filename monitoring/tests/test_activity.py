"""Log aktivitas user: login, IP asli di balik Nginx, dan tanda perangkat baru."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from monitoring.activity import DEVICE_COOKIE, client_ip, describe_device
from monitoring.models import AuditLog, UserActivity

from .test_features import Base

WIN = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/143.0.0.0 Safari/537.36")
PW = "x-pass-12345"


class ClientIpTests(SimpleTestCase):
    def ip(self, remote, **headers):
        return client_ip(RequestFactory().get("/", REMOTE_ADDR=remote, **headers))

    def test_real_ip_from_nginx(self):
        self.assertEqual(self.ip("127.0.0.1", HTTP_X_REAL_IP="203.0.113.7"), "203.0.113.7")
        self.assertEqual(self.ip("127.0.0.1", HTTP_X_REAL_IP="2001:db8::5"), "2001:db8::5")

    def test_forged_headers_ignored(self):
        self.assertEqual(self.ip("198.51.100.9", HTTP_X_REAL_IP="203.0.113.7"), "198.51.100.9")
        self.assertEqual(self.ip("127.0.0.1", HTTP_X_FORWARDED_FOR="1.2.3.4, 203.0.113.7",
                                 HTTP_X_REAL_IP="203.0.113.7"), "203.0.113.7")

    def test_bad_values(self):
        self.assertEqual(self.ip("127.0.0.1", HTTP_X_REAL_IP="bukan-ip"), "127.0.0.1")
        self.assertIsNone(self.ip(""))


class DescribeDeviceTests(SimpleTestCase):
    def test_devices(self):
        android = "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36"
        iphone = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
                  "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1")
        self.assertEqual(describe_device(WIN), ("Chrome 143", "Komputer Windows"))
        self.assertEqual(describe_device(WIN, '""', '"15.0.0"'), ("Chrome 143", "Komputer Windows 11"))
        self.assertEqual(describe_device(WIN + " Edg/143.0.0.0", "", '"10.0.0"'), ("Edge 143", "Komputer Windows 10"))
        self.assertEqual(describe_device(android), ("Chrome 143", "HP Android"))
        self.assertEqual(describe_device(android, '"SM-A546E"'), ("Chrome 143", "HP Android · SM-A546E"))
        self.assertEqual(describe_device(iphone), ("Safari 18", "iPhone"))
        self.assertEqual(describe_device("Mozilla/5.0 (Android 14; Mobile; rv:133.0) Gecko/133.0 Firefox/133.0"),
                         ("Firefox 133", "HP Android"))
        self.assertEqual(describe_device(""), ("Tidak diketahui", "Tidak diketahui"))


class ActivityTests(Base):
    def login(self, username="op", password=PW, client=None, ip="203.0.113.7", **extra):
        return (client or self.client).post(reverse("login"), {"username": username, "password": password},
                                            HTTP_USER_AGENT=WIN, HTTP_X_REAL_IP=ip, **extra)

    def rows(self, kind):
        return list(UserActivity.objects.filter(kind=kind))

    def test_login_logout_recorded(self):
        self.assertEqual(self.login().status_code, 302)
        row, = self.rows("login")
        self.assertEqual((row.user, row.username, row.ip, row.browser, row.device),
                         (self.op, "op", "203.0.113.7", "Chrome 143", "Komputer Windows"))
        self.assertTrue(row.device_code)
        self.client.post(reverse("logout"), HTTP_X_REAL_IP="203.0.113.7")
        out, = self.rows("logout")
        self.assertEqual((out.user, out.device_id), (self.op, row.device_id))

    def test_new_device_flag(self):
        self.login()
        self.assertTrue(self.client.cookies[DEVICE_COOKIE]["httponly"])
        self.client.post(reverse("logout"))
        self.login(ip="198.51.100.9")  # perangkat sama, IP berubah
        self.login(client=self.client_class())  # browser lain
        self.assertEqual([r.new_device for r in self.rows("login")], [True, False, False])

    def test_forged_device_cookie_is_new(self):
        self.login()
        known = self.rows("login")[0].device_id
        other = self.client_class()
        other.cookies[DEVICE_COOKIE] = known  # tanpa tanda tangan server
        self.login(client=other)
        self.assertTrue(self.rows("login")[0].new_device)

    def test_failed_merged_and_locked(self):
        for _ in range(5):
            self.login(password="salah")
        row, = self.rows("failed")
        self.assertEqual((row.user, row.count, row.ip), (self.op, 5, "203.0.113.7"))
        self.login()
        self.assertEqual(self.rows("locked")[0].user, self.op)
        self.assertEqual(self.rows("login"), [])

    def test_unknown_username_not_stored(self):
        self.login(username="RahasiaSaya99")
        row, = self.rows("failed")
        self.assertEqual((row.username, row.user), ("", None))

    def test_django_admin_login_recorded(self):
        User.objects.create_superuser("root", password=PW)
        self.client.post("/kelola-akun/login/", {"username": "root", "password": PW}, HTTP_USER_AGENT=WIN)
        self.assertEqual(self.rows("login")[0].username, "root")

    def test_password_change_recorded(self):
        self.login()
        self.client.post(reverse("password_change"), {
            "old_password": PW, "new_password1": "Baru-sekali-991", "new_password2": "Baru-sekali-991"})
        self.assertEqual(len(self.rows("password")), 1)

    def test_log_failure_does_not_block_login(self):
        with mock.patch("monitoring.activity._fields", side_effect=RuntimeError), self.assertLogs("monitoring.activity"):
            self.assertEqual(self.login().status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    @override_settings(ACTIVITY_LOG_DAYS=30)
    def test_old_rows_pruned(self):
        UserActivity.objects.create(kind="login", username="lama", at=timezone.now() - timedelta(days=31))
        self.login()
        self.assertFalse(UserActivity.objects.filter(username="lama").exists())

    def test_page_admin_only(self):
        url = reverse("settings_activity")
        self.assertEqual(self.client.get(url).status_code, 302)
        for user, code in ((self.viewer, 403), (self.op, 403), (self.admin, 200)):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, code)

    def test_page_filters(self):
        self.login()
        self.login(username="vw", client=self.client_class(), ip="198.51.100.9")
        AuditLog.objects.create(user=self.op, action="update", site=self.a, summary="Kamera 3 jadi 4")
        self.client.force_login(self.admin)
        url = reverse("settings_activity")
        names = lambda **p: {r.username for r in self.client.get(url, p).context["page"]}
        self.assertEqual(names(user=self.op.pk), {"op"})
        self.assertEqual(names(q="198.51"), {"vw"})
        self.assertEqual(names(jenis="baru"), set())
        self.assertEqual(names(sampai="2020-01-01"), set())
        code = UserActivity.objects.get(username="vw").device_code
        self.assertEqual(names(q=code), {"vw"})
        self.assertContains(self.client.get(url, {"lihat": "data", "q": "kamera"}), "Kamera 3 jadi 4")
        self.assertEqual(self.client.get(url, {"dari": "x", "hal": "99", "user": "abc"}).status_code, 200)
