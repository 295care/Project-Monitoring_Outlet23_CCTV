from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings

from monitoring.models import Site
from monitoring.networks import check_address


def make(**kw):
    data = dict(site_id="S23-001", name="Contoh", router_number=1, nvr_host="192.168.31.100", nvr_port=80)
    data.update(kw)
    return Site(**data)


class NetworkTests(TestCase):
    def test_private_range_allowed(self):
        self.assertIsNone(check_address("192.168.31.100", 1))

    def test_outside_range_rejected(self):
        self.assertIn("di luar jaringan", check_address("10.0.0.5", 1))

    def test_class_b_only_for_router_156_and_up(self):
        self.assertIn("router 156", check_address("172.16.0.100", 155))
        self.assertIsNone(check_address("172.16.0.100", 156))
        self.assertIn("di luar jaringan", check_address("17.16.0.100", 156))

    def test_hostname_rejected(self):
        self.assertIn("IPv4", check_address("nvr.example.com", 1))

    @override_settings(APPROVED_NETWORKS=["10.20.0.0/16@156"])
    def test_networks_configurable(self):
        self.assertIsNone(check_address("10.20.0.100", 160))
        self.assertIsNotNone(check_address("192.168.1.1", 160))


class SiteValidationTests(TestCase):
    def test_valid_site(self):
        make(nvr_sn=" ab 123 ", camera_count=3, channel_capacity=4).full_clean()

    def test_sn_normalized(self):
        s = make(nvr_sn=" ab 123 ")
        s.full_clean()
        self.assertEqual(s.nvr_sn, "AB123")

    def test_duplicate_target_rejected(self):
        make().save()
        with self.assertRaises(ValidationError) as ctx:
            make(site_id="S23-002", router_number=2).full_clean()
        self.assertIn("nvr_host", ctx.exception.message_dict)

    def test_same_host_other_port_allowed(self):
        make().save()
        make(site_id="S23-002", router_number=2, nvr_port=8080).full_clean()

    def test_sn_used_by_other_site_rejected(self):
        make(nvr_sn="SN1").save()
        with self.assertRaises(ValidationError) as ctx:
            make(site_id="S23-002", router_number=2, nvr_host="192.168.32.100", nvr_sn="sn1").full_clean()
        self.assertIn("nvr_sn", ctx.exception.message_dict)

    def test_cameras_over_capacity_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            make(camera_count=5, channel_capacity=4).full_clean()
        self.assertIn("camera_count", ctx.exception.message_dict)

    def test_inactive_needs_reason(self):
        with self.assertRaises(ValidationError):
            make(is_active=False).full_clean()
        make(is_active=False, inactive_reason="Unit hilang").full_clean()

    def test_live_view_url_has_no_credentials(self):
        self.assertEqual(make().live_view_url, "http://192.168.31.100/")
        self.assertEqual(make(nvr_port=8080).live_view_url, "http://192.168.31.100:8080/")

    def test_live_view_url_prefers_public_probe_address(self):
        site = make(probe_target="157.15.139.5:3881")
        self.assertEqual(site.live_view_url, "http://157.15.139.5:3881/")
