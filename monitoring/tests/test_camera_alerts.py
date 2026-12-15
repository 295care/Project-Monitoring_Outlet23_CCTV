"""Kanal maksimal NVR, status Kamera bermasalah, notifikasi Telegram, dan Riwayat kamera."""

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from monitoring import channels, history, notify, reports, services
from monitoring.models import AuditLog, ChannelEvent, ChannelPoll, ChannelStatus, Site
from monitoring.roles import ADMIN


def poll(online, model="DS-7608NI-K2/8P"):
    """Hasil baca NVR tiruan: daftar status per kanal (True = normal)."""
    return channels.PollResult(ok=True, model=model, channels=[
        channels.Channel(i + 1, up, "connect" if up else "offline", f"192.168.1.{60 + i}", "HIKVISION", f"Cam{i + 1}")
        for i, up in enumerate(online)])


class CapacityTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-013", name="Boyolali", router_number=13,
                                        nvr_host="192.168.43.100", probe_target="203.0.113.13:3813",
                                        channel_check=True)

    def test_model_names(self):
        self.assertEqual(channels.capacity_from_model("DS-7608NI-K2/8P"), 8)
        self.assertEqual(channels.capacity_from_model("DS-7104NI-Q1/4P/M"), 4)
        self.assertEqual(channels.capacity_from_model("NVR-108MH-C/8P"), 8)
        self.assertEqual(channels.capacity_from_model("NVR-216MH-C"), 16)
        self.assertIsNone(channels.capacity_from_model("XYZ"))

    def test_capacity_and_used_filled_from_nvr(self):
        channels.save_result(self.site, poll([True] * 6))
        self.site.refresh_from_db()
        self.assertEqual(self.site.channel_capacity, 8)
        self.assertEqual(self.site.camera_count, 6)
        log = AuditLog.objects.get(site=self.site, action="channel_auto")
        self.assertIn("8 kanal", log.summary)
        s = channels.site_summary(self.site, self.site.channel_capacity)
        self.assertEqual((s["up"], s["total"], s["capacity"], s["empty"]), (6, 6, 8, 2))
        # Baca berikutnya tanpa perubahan: tidak ada audit baru.
        channels.save_result(self.site, poll([True] * 6))
        self.assertEqual(AuditLog.objects.filter(site=self.site, action="channel_auto").count(), 1)

    def test_wrong_cms_capacity_corrected(self):
        Site.objects.filter(pk=self.site.pk).update(channel_capacity=4, camera_count=4)
        self.site.refresh_from_db()
        channels.save_result(self.site, poll([True] * 5))
        self.site.refresh_from_db()
        self.assertEqual((self.site.channel_capacity, self.site.camera_count), (8, 5))

    def test_unknown_model_keeps_capacity(self):
        Site.objects.filter(pk=self.site.pk).update(channel_capacity=16)
        self.site.refresh_from_db()
        channels.save_result(self.site, poll([True] * 3, model="Unknown"))
        self.site.refresh_from_db()
        self.assertEqual((self.site.channel_capacity, self.site.camera_count), (16, 3))

    def test_empty_channels_not_dead(self):
        channels.save_result(self.site, poll([True] * 5))
        s = channels.site_summary(self.site, 8)
        self.assertIsNone(channels.camera_issue(s))


class CameraIssueDashboardTests(TestCase):
    def setUp(self):
        cache.clear()
        call_command("load_sample_data", stdout=StringIO())
        self.site = Site.objects.get(router_number=1)  # online di data contoh
        Site.objects.filter(pk=self.site.pk).update(channel_check=True, probe_target="203.0.113.1:3801")
        self.site.refresh_from_db()

    def row(self):
        cache.clear()
        data = services.dashboard_payload()
        return data, next(r for r in data["sites"] if r["pk"] == self.site.pk)

    def test_status_cam_issue(self):
        channels.save_result(self.site, poll([True, False, True, False]))
        data, r = self.row()
        self.assertEqual(r["status"], "online")  # tetap online
        self.assertEqual(r["cam_issue"]["text"], "2 dari 4 kamera mati")
        self.assertEqual(data["counts"]["cam"], 1)
        self.assertEqual(r["chan"]["capacity"], 8)
        self.assertEqual(r["chan"]["empty"], 4)

    def test_no_issue_when_all_up_or_stale(self):
        channels.save_result(self.site, poll([True] * 4))
        self.assertIsNone(self.row()[1]["cam_issue"])
        channels.save_result(self.site, poll([True, False]), now=timezone.now() - timedelta(hours=2))
        self.assertIsNone(self.row()[1]["cam_issue"])  # data lama tidak dipakai

    def test_wall_and_dashboard_pages(self):
        admin = User.objects.create_user("adm", password="x-pass-12345")
        admin.groups.add(Group.objects.get(name=ADMIN))
        self.client.force_login(admin)
        self.assertContains(self.client.get(reverse("dashboard")), "KAMERA BERMASALAH")
        self.assertContains(self.client.get(reverse("wall")), "KAMERA BERMASALAH")

    def test_nvr_pdf_status(self):
        channels.save_result(self.site, poll([True, False, True, False]))
        _, rows = reports.nvr_rows()
        r = next(x for x in rows if x["site"].pk == self.site.pk)
        self.assertEqual(r["state"], "cam")
        self.assertIn("2 dari 4 kamera mati", r["status"])
        self.assertTrue(reports.nvr_list_pdf("adm").startswith(b"%PDF"))


@override_settings(CAMERA_ALERT_MINUTES=10, PUBLIC_URL="https://cms23.example")
class NotifyTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(site_id="S23-013", name="Boyolali", router_number=13,
                                        nvr_host="192.168.43.100", probe_target="203.0.113.13:3813",
                                        channel_check=True)
        self.t0 = timezone.now() - timedelta(hours=1)
        self.sent = []
        self.cfg = ("123:abc", "-100")

    def send(self, cfg, text):
        self.sent.append(text)

    def at(self, minutes):
        return self.t0 + timedelta(minutes=minutes)

    def test_down_after_threshold_then_recovery(self):
        channels.save_result(self.site, poll([True] * 6), now=self.at(0))
        channels.save_result(self.site, poll([True, False, True, True, False, True]), now=self.at(5))
        notify.run(now=self.at(10), cfg=self.cfg, send=self.send)
        self.assertEqual(self.sent, [])  # baru 5 menit
        channels.save_result(self.site, poll([True, False, True, True, False, True]), now=self.at(15))
        res = notify.run(now=self.at(15), cfg=self.cfg, send=self.send)
        self.assertEqual(res.sent, 1)
        self.assertIn("KAMERA MATI · R13 Boyolali", self.sent[0])
        self.assertIn("2 dari 6 kamera mati", self.sent[0])
        self.assertIn("CH2 Cam2", self.sent[0])
        self.assertIn("https://cms23.example/kamera/", self.sent[0])
        notify.run(now=self.at(20), cfg=self.cfg, send=self.send)
        self.assertEqual(len(self.sent), 1)  # tidak dikirim ulang
        channels.save_result(self.site, poll([True] * 6), now=self.at(30))
        notify.run(now=self.at(30), cfg=self.cfg, send=self.send)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("KAMERA PULIH", self.sent[1])
        self.assertIn("mati selama 25 m", self.sent[1])
        self.assertIn("Sekarang 6/6 kamera normal", self.sent[1])

    def test_flicker_not_sent(self):
        channels.save_result(self.site, poll([True, True]), now=self.at(0))
        channels.save_result(self.site, poll([True, False]), now=self.at(5))
        channels.save_result(self.site, poll([True, True]), now=self.at(10))
        notify.run(now=self.at(30), cfg=self.cfg, send=self.send)
        self.assertEqual(self.sent, [])

    def test_nvr_unreachable_waits(self):
        channels.save_result(self.site, poll([True, False]), now=self.at(0))
        channels.save_result(self.site, channels.PollResult(ok=False, error="NVR tidak bisa dihubungi"), now=self.at(20))
        notify.run(now=self.at(20), cfg=self.cfg, send=self.send)
        self.assertEqual(self.sent, [])
        channels.save_result(self.site, poll([True, False]), now=self.at(25))
        notify.run(now=self.at(25), cfg=self.cfg, send=self.send)
        self.assertEqual(len(self.sent), 1)

    def test_send_error_retried_next_run(self):
        channels.save_result(self.site, poll([True, False]), now=self.at(0))
        channels.save_result(self.site, poll([True, False]), now=self.at(15))

        def fail(cfg, text):
            raise notify.SendError("Telegram tidak bisa dihubungi")
        res = notify.run(now=self.at(15), cfg=self.cfg, send=fail)
        self.assertEqual(res.sent, 0)
        self.assertTrue(res.errors)
        notify.run(now=self.at(20), cfg=self.cfg, send=self.send)
        self.assertEqual(len(self.sent), 1)

    def test_unconfigured_marks_skip(self):
        channels.save_result(self.site, poll([True, False]), now=self.at(0))
        channels.save_result(self.site, poll([True, False]), now=self.at(15))
        with mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}):
            res = notify.run(now=self.at(15))
        self.assertFalse(res.configured)
        self.assertTrue(ChannelEvent.objects.get().notify_skip)
        notify.run(now=self.at(20), cfg=self.cfg, send=self.send)
        self.assertEqual(self.sent, [])  # tidak membanjiri grup saat bot baru diatur

    def test_summary_and_command(self):
        channels.save_result(self.site, poll([True, False, False]))
        text = notify.summary_text()
        self.assertIn("2 kamera mati di 1 site", text)
        self.assertIn("R13 Boyolali: 2/3 mati", text)
        out = StringIO()
        call_command("notif_telegram", "--lihat", stdout=out)
        self.assertIn("RINGKASAN KAMERA", out.getvalue())

    def test_send_long_splits(self):
        notify.send_long(self.cfg, "\n".join(["x" * 100] * 100), send=self.send)
        self.assertGreater(len(self.sent), 1)
        self.assertTrue(all(len(t) <= notify.MAX_TEXT for t in self.sent))


@override_settings(CAMERA_ALERT_MINUTES=10)
class CameraHistoryTests(TestCase):
    def setUp(self):
        cache.clear()
        call_command("load_sample_data", stdout=StringIO())
        self.site = Site.objects.get(router_number=1)
        self.user = User.objects.create_user("adm", password="x-pass-12345")
        self.user.groups.add(Group.objects.get(name=ADMIN))
        now = timezone.now()
        ChannelStatus.objects.create(site=self.site, channel=2, name="Gudang", online=False, since=now, checked_at=now)
        ChannelEvent.objects.create(site=self.site, channel=2, name="Gudang", detail="Kamera tidak terhubung",
                                    started_at=now - timedelta(hours=2), ended_at=now - timedelta(hours=1))
        ChannelEvent.objects.create(site=self.site, channel=3, name="Kasir", started_at=now - timedelta(minutes=40))
        ChannelEvent.objects.create(site=self.site, channel=4, started_at=now - timedelta(minutes=30),
                                    ended_at=now - timedelta(minutes=27))  # kedipan, tidak dihitung

    def test_summary(self):
        period = history.Period.parse("hari", "", timezone.localdate())
        d = history.camera_summary(period, timezone.now())
        self.assertEqual(len(d["rows"]), 1)
        row = d["rows"][0]
        self.assertEqual(row.cameras, 2)
        self.assertEqual(row.down_now_label, "CH3")
        self.assertIn("CH2 Gudang", row.channels_label)
        self.assertEqual(d["down_now"], 1)

    def test_pages(self):
        self.client.force_login(self.user)
        r = self.client.get(reverse("history_cameras"), {"p": "hari"})
        self.assertContains(r, "Riwayat kamera")
        self.assertContains(r, "2 kamera")
        self.assertContains(r, "masih mati: CH3")
        csv = self.client.get(reverse("history_cameras"), {"p": "hari", "csv": "1"})
        self.assertIn("Gudang", csv.content.decode("utf-8-sig"))
        r = self.client.get(reverse("history"), {"p": "hari"})
        self.assertContains(r, "Kamera mati")
        r = self.client.get(reverse("history_site", args=[self.site.pk]), {"p": "hari"})
        self.assertContains(r, "Riwayat kamera mati")
        self.assertContains(r, "CH3 Kasir")

    def test_offline_pdf_has_camera_section(self):
        period = reports.ReportPeriod(timezone.localdate(), timezone.localdate() + timedelta(days=1), "hari")
        data = reports.offline_report_data(period)
        self.assertEqual(data["cams"][0].cameras, 2)
        self.assertTrue(reports.offline_report_pdf(period, "adm").startswith(b"%PDF"))
