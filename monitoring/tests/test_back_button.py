"""Tombol kembali di detail site mengikuti halaman asal pengguna."""

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from monitoring.models import Site
from monitoring.roles import OPERATOR


class BackButtonTests(TestCase):
    def setUp(self):
        u = User.objects.create_user("op", password="x-pass-12345")
        u.groups.add(Group.objects.get(name=OPERATOR))
        self.client.force_login(u)
        self.site = Site.objects.create(site_id="S23-001", name="Site 1", router_number=1, nvr_host="192.168.31.100")
        self.url = reverse("site_detail", args=[self.site.pk])

    def back(self, query=""):
        html = self.client.get(self.url + query).content.decode()
        self.assertNotIn("← Kelola Site", html)
        return html

    def test_default_goes_to_site_list(self):
        html = self.back()
        self.assertIn(f'href="{reverse("site_list")}" data-back', html)
        self.assertIn("Kembali ke Kelola Site", html)

    def test_from_dashboard(self):
        html = self.back("?dari=dashboard")
        self.assertIn(f'href="{reverse("dashboard")}" data-back', html)
        self.assertIn("Kembali ke Dashboard", html)

    def test_remembered_after_form_redirect_and_reset_by_site_list(self):
        self.back("?dari=dashboard")
        self.assertIn("Kembali ke Dashboard", self.back())  # mis. setelah simpan maintenance
        self.back("?dari=sites")
        self.assertIn("Kembali ke Kelola Site", self.back())

    def test_memory_is_per_site(self):
        self.back("?dari=dashboard")
        other = Site.objects.create(site_id="S23-002", name="Site 2", router_number=2, nvr_host="192.168.32.100")
        html = self.client.get(reverse("site_detail", args=[other.pk])).content.decode()
        self.assertIn("Kembali ke Kelola Site", html)

    def test_unknown_value_is_ignored(self):
        html = self.back("?dari=https://evil.example/")
        self.assertNotIn("evil", html.split("data-back")[0][-200:])
        self.assertIn("Kembali ke Kelola Site", html)

    def test_archived_site_goes_to_archive(self):
        self.site.closed_on = timezone.localdate()
        self.site.save()
        html = self.back()
        self.assertIn(f'href="{reverse("site_list")}?tab=arsip" data-back', html)
        self.assertIn("Kembali ke Arsip site", html)

    def test_site_list_links_carry_origin(self):
        html = self.client.get(reverse("site_list")).content.decode()
        self.assertIn(self.url + "?dari=sites", html)
