"""Mode terang/gelap: pilihan disimpan per akun, logo tampil di header dan halaman Masuk."""

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from monitoring.models import UserSecurity
from monitoring.roles import VIEWER


class ThemeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("view", password="x-pass-12345")
        self.user.groups.add(Group.objects.get(name=VIEWER))

    def test_default_follows_device(self):
        self.client.force_login(self.user)
        html = self.client.get(reverse("dashboard")).content.decode()
        self.assertIn('data-pref="auto"', html)
        self.assertIn('class="theme-btn', html)
        self.assertIn("logo-295.png", html)

    def test_choice_saved_per_user(self):
        self.client.force_login(self.user)
        r = self.client.post(reverse("theme_api"), {"theme": "light"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(UserSecurity.for_user(self.user).theme, "light")
        self.assertIn('data-pref="light"', self.client.get(reverse("dashboard")).content.decode())
        other = User.objects.create_user("lain", password="x-pass-12345")
        other.groups.add(Group.objects.get(name=VIEWER))
        self.client.force_login(other)
        self.assertIn('data-pref="auto"', self.client.get(reverse("dashboard")).content.decode())

    def test_invalid_theme_rejected(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(reverse("theme_api"), {"theme": "pink"}).status_code, 400)
        self.assertEqual(self.client.get(reverse("theme_api")).status_code, 405)

    def test_requires_login(self):
        r = self.client.post(reverse("theme_api"), {"theme": "light"})
        self.assertNotEqual(r.status_code, 200)

    def test_login_page_has_logo_and_toggle(self):
        html = self.client.get(reverse("login")).content.decode()
        self.assertIn("logo-295.png", html)
        self.assertIn("login-theme", html)

    def test_tv_mode_always_dark(self):
        self.client.force_login(self.user)
        UserSecurity.objects.update_or_create(user=self.user, defaults={"theme": "light"})
        self.assertIn('data-pref="dark"', self.client.get(reverse("wall")).content.decode())
