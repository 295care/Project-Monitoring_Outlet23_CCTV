"""Kunci akun juga berlaku di /kelola-akun/, dan bisa dibuka dari VPS."""

from io import StringIO

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import TestCase

from monitoring.accounts import MAX_FAILED
from monitoring.models import AuditLog, UserSecurity

URL = "/kelola-akun/login/"
PW = "x-pass-12345"


class AdminLockoutTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser("root", password=PW)

    def login(self, password, username="root"):
        return self.client.post(URL, {"username": username, "password": password})

    def lock(self):
        for _ in range(MAX_FAILED):
            self.login("salah")

    def test_locked_after_failures_even_with_right_password(self):
        self.lock()
        self.assertTrue(UserSecurity.for_user(self.root).is_locked())
        self.assertContains(self.login(PW), "Akun terkunci")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_normal_login_and_counter_reset(self):
        self.login("salah")
        self.assertEqual(self.login(PW).status_code, 302)
        self.assertEqual(UserSecurity.for_user(self.root).failed_logins, 0)

    def test_non_staff_still_refused(self):
        User.objects.create_user("biasa", password=PW)
        self.assertEqual(self.login(PW, "biasa").status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_unlock_command(self):
        self.lock()
        out = StringIO()
        call_command("buka_kunci", "ROOT", stdout=out)
        self.assertIn("dibuka", out.getvalue())
        self.assertTrue(AuditLog.objects.filter(summary="Buka kunci root lewat VPS").exists())
        self.assertEqual(self.login(PW).status_code, 302)
        with self.assertRaises(CommandError):
            call_command("buka_kunci", "tidakada")
