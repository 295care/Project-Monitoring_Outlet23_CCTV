"""Alasan offline, arsip site, dan kelola pengguna."""

import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from monitoring import status as st
from monitoring.models import AuditLog, OfflineNote, OfflineReason, Site, UserSecurity
from monitoring.roles import ADMIN, OPERATOR, VIEWER, role_of


def make_user(username, role, password="x-pass-12345"):
    u = User.objects.create_user(username, password=password)
    u.groups.add(Group.objects.get(name=role))
    return u


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = make_user("adm", ADMIN)
        self.op = make_user("op", OPERATOR)
        self.viewer = make_user("vw", VIEWER)
        mk = lambda n, **kw: Site.objects.create(site_id=f"S23-{n:03d}", name=f"Site {n}", router_number=n,
                                                  nvr_host=f"192.168.{30 + n}.100",
                                                  first_online_at=timezone.now() - timedelta(days=3), **kw)
        self.a, self.b, self.c = mk(1), mk(2), mk(3)
        self.statuses = {self.a.pk: st.ONLINE, self.b.pk: st.OFFLINE, self.c.pk: st.OFFLINE}
        patcher = mock.patch.object(st, "get_snapshot", side_effect=self.fake_snapshot)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_snapshot(self, sites, use_cache=True):
        now = timezone.now()
        snap = st.Snapshot(source="prometheus", reachable=True, checked_at=now)
        for s in sites:
            status = self.statuses.get(s.pk, st.UNKNOWN)
            snap.statuses[s.pk] = st.SiteStatus(status, "x", since=now - timedelta(minutes=50) if status == st.OFFLINE else None)
        return snap

    def api(self):
        return self.client.get(reverse("status_api")).json()

    def row(self, data, site):
        return next(r for r in data["sites"] if r["pk"] == site.pk)

    def post_note(self, site, reason, note="", days=7):
        review = (timezone.localdate() + timedelta(days=days)).isoformat()
        return self.client.post(reverse("offline_note_api", args=[site.pk]),
                                {"reason": reason, "note": note, "review_on": review})


class OfflineNoteTests(Base):
    def test_excluded_reason_moves_site_to_known(self):
        self.client.force_login(self.op)
        r = self.post_note(self.b, "internet", "menunggu ISP")
        self.assertEqual(r.status_code, 200, r.content)
        data = self.api()
        self.assertEqual(data["counts"]["offline"], 1)
        self.assertEqual(data["counts"]["known"], 1)
        row = self.row(data, self.b)
        self.assertEqual(row["status"], "known")
        self.assertEqual(row["note"]["reason"], "Internet belum ready")
        self.assertEqual(row["note"]["by"], "op")
        self.assertTrue(AuditLog.objects.filter(action="note", site=self.b).exists())

    def test_not_excluded_reason_stays_offline(self):
        self.client.force_login(self.op)
        self.post_note(self.b, "teknisi")
        row = self.row(self.api(), self.b)
        self.assertEqual(row["status"], "offline")
        self.assertFalse(row["note"]["excluded"])

    def test_expired_review_counts_as_offline_again(self):
        OfflineNote.objects.create(site=self.b, reason=OfflineReason.objects.get(code="segel"),
                                   review_on=timezone.localdate() - timedelta(days=1))
        self.client.force_login(self.viewer)
        row = self.row(self.api(), self.b)
        self.assertEqual(row["status"], "offline")
        self.assertTrue(row["note"]["expired"])

    def test_validation(self):
        self.client.force_login(self.op)
        self.assertEqual(self.post_note(self.b, "lainnya", "abc").status_code, 400)
        self.assertEqual(self.post_note(self.b, "internet", days=91).status_code, 400)
        self.assertEqual(self.post_note(self.b, "internet", days=-1).status_code, 400)
        self.assertEqual(self.post_note(self.b, "tidak-ada").status_code, 400)
        self.assertEqual(self.post_note(self.b, "lainnya", "kabel dicabut tukang").status_code, 200)

    def test_viewer_cannot_write(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.post_note(self.b, "internet").status_code, 403)

    def test_replace_and_remove_keep_history(self):
        self.client.force_login(self.op)
        self.post_note(self.b, "internet")
        self.post_note(self.b, "teknisi", "teknisi dijadwalkan")
        self.assertEqual(OfflineNote.objects.filter(site=self.b, closed_at__isnull=True).count(), 1)
        r = self.client.post(reverse("offline_note_remove", args=[self.b.pk]))
        hist = r.json()["history"]
        self.assertEqual([h["open"] for h in hist], [False, False])
        self.assertEqual({OfflineNote.objects.get(pk=h["id"]).close_reason for h in hist}, {"replaced", "removed"})

    def test_auto_close_when_online(self):
        self.client.force_login(self.op)
        self.post_note(self.b, "internet")
        self.statuses[self.b.pk] = st.ONLINE
        data = self.api()
        self.assertIsNone(self.row(data, self.b)["note"])
        note = OfflineNote.objects.get(site=self.b)
        self.assertEqual(note.close_reason, "online")
        self.assertIsNotNone(note.closed_at)

    def test_wall_only_counts_unexplained_offline(self):
        self.client.force_login(self.op)
        self.post_note(self.b, "internet")
        statuses = [r["status"] for r in self.api()["sites"]]
        self.assertEqual(statuses.count("offline"), 1)  # mode TV hanya menampilkan status "offline"


class ReasonSettingsTests(Base):
    def test_admin_manages_reasons(self):
        self.client.force_login(self.admin)
        url = reverse("settings_reasons")
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, {"action": "add", "label": "Listrik padam", "default_review_days": 3, "excluded": ""})
        r = OfflineReason.objects.get(label="Listrik padam")
        self.assertFalse(r.excluded)
        lainnya = OfflineReason.objects.get(code="lainnya")
        self.assertGreater(lainnya.order, r.order)  # Lainnya tetap di akhir
        self.client.post(url, {"action": "rename", "pk": r.pk, "label": "Listrik PLN padam"})
        self.client.post(url, {"action": "excluded", "pk": r.pk})
        self.client.post(url, {"action": "days", "pk": r.pk, "days": 14})
        self.client.post(url, {"action": "up", "pk": r.pk})
        self.client.post(url, {"action": "active", "pk": r.pk})
        r.refresh_from_db()
        self.assertEqual((r.label, r.excluded, r.default_review_days, r.is_active), ("Listrik PLN padam", True, 14, False))
        self.assertEqual(AuditLog.objects.filter(action="reason").count(), 6)
        # alasan nonaktif tidak muncul di pilihan
        self.assertNotIn("Listrik PLN padam", [x["label"] for x in self.api()["reasons"]])

    def test_locked_reason_cannot_be_renamed_or_disabled(self):
        self.client.force_login(self.admin)
        lainnya = OfflineReason.objects.get(code="lainnya")
        self.client.post(reverse("settings_reasons"), {"action": "active", "pk": lainnya.pk})
        self.client.post(reverse("settings_reasons"), {"action": "rename", "pk": lainnya.pk, "label": "Lain"})
        lainnya.refresh_from_db()
        self.assertTrue(lainnya.is_active)
        self.assertEqual(lainnya.label, "Lainnya")

    def test_duplicate_reason_rejected(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse("settings_reasons"), {"action": "add", "label": "toko DISEGEL", "default_review_days": 7})
        self.assertContains(r, "sudah ada")


class ArchiveTests(Base):
    def close(self, site, **extra):
        data = {"reason": "tutup", "closed_on": timezone.localdate().isoformat(), "note": "", "confirm": "on", **extra}
        return self.client.post(reverse("site_close", args=[site.pk]), data)

    def test_gear_menu_close_item_admin_only(self):
        self.client.force_login(self.op)
        r = self.client.get(reverse("site_list"))
        self.assertContains(r, 'aria-label="Pengaturan site')
        self.assertContains(r, "#ganti-nvr")
        self.assertNotContains(r, "#tutup")
        self.client.force_login(self.admin)
        r = self.client.get(reverse("site_list"))
        self.assertContains(r, "#tutup")
        r = self.client.get(reverse("site_detail", args=[self.c.pk]))
        self.assertContains(r, 'id="riwayat"')
        self.assertContains(r, 'id="ganti-nvr"')
        self.assertContains(r, 'id="tutup"')

    def test_close_and_restore(self):
        self.client.force_login(self.admin)
        self.client.force_login(self.op)
        self.post_note(self.c, "internet")
        self.client.force_login(self.admin)
        self.assertEqual(self.close(self.c).status_code, 302)
        self.c.refresh_from_db()
        self.assertTrue(self.c.is_archived)
        data = self.api()
        self.assertNotIn(self.c.pk, [r["pk"] for r in data["sites"]])
        self.assertEqual(data["counts"]["total"], 2)
        self.assertEqual(OfflineNote.objects.get(site=self.c).close_reason, "archived")
        arsip = self.client.get(reverse("site_list") + "?tab=arsip")
        self.assertContains(arsip, "Site 3")
        self.assertContains(arsip, "Ada riwayat, tidak bisa dihapus")
        self.client.post(reverse("site_restore", args=[self.c.pk]))
        self.c.refresh_from_db()
        self.assertFalse(self.c.is_archived)
        self.assertEqual(set(AuditLog.objects.filter(site=self.c).values_list("action", flat=True)),
                         {"note", "close", "restore"})

    def test_close_requires_confirmation_and_reason(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.close(self.a, confirm="").status_code, 400)
        self.assertEqual(self.close(self.a, reason="lainnya").status_code, 400)
        future = (timezone.localdate() + timedelta(days=1)).isoformat()
        self.assertEqual(self.close(self.a, closed_on=future).status_code, 400)
        self.a.refresh_from_db()
        self.assertFalse(self.a.is_archived)

    def test_hard_delete_only_without_history(self):
        self.client.force_login(self.admin)
        url = reverse("site_delete", args=[self.a.pk])
        self.client.post(url, {"confirm_router": "99"})
        self.assertTrue(Site.objects.filter(pk=self.a.pk).exists())
        self.client.post(url, {"confirm_router": "1"})
        self.assertFalse(Site.objects.filter(pk=self.a.pk).exists())
        self.assertTrue(AuditLog.objects.filter(action="delete").exists())
        Site.objects.filter(pk=self.b.pk).update(source="import")
        self.client.post(reverse("site_delete", args=[self.b.pk]), {"confirm_router": "2"})
        self.assertTrue(Site.objects.filter(pk=self.b.pk).exists())

    def test_operator_cannot_close(self):
        self.client.force_login(self.op)
        self.assertEqual(self.close(self.a).status_code, 403)
        self.assertEqual(self.client.post(reverse("site_delete", args=[self.a.pk]), {"confirm_router": "1"}).status_code, 403)


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class UserManagementTests(Base):
    def add_user(self, username="ops.baru", role=OPERATOR):
        r = self.client.post(reverse("settings_users"), {"action": "add", "full_name": "Operator Baru",
                                                         "username": username, "role": role})
        m = re.search(r'<span class="pw">([^<]+)</span>', r.content.decode())
        return r, m.group(1) if m else None

    def test_add_user_with_temp_password_and_forced_change(self):
        self.client.force_login(self.admin)
        r, pw = self.add_user()
        self.assertEqual(len(pw), 12)
        u = User.objects.get(username="ops.baru")
        self.assertEqual(role_of(u), OPERATOR)
        self.assertEqual(u.first_name, "Operator Baru")
        self.assertTrue(UserSecurity.for_user(u).must_change_password)
        self.client.logout()
        self.assertTrue(self.client.login(username="ops.baru", password=pw))
        r = self.client.get(reverse("dashboard"))
        self.assertRedirects(r, reverse("password_change"), fetch_redirect_response=False)
        page = self.client.get(reverse("password_change"))
        self.assertContains(page, 'data-pw-rules data-username="ops.baru"')
        self.assertContains(page, "monitoring/password")
        r = self.client.post(reverse("password_change"), {"old_password": pw, "new_password1": "Kopi-Susu-2026!",
                                                          "new_password2": "Kopi-Susu-2026!"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(UserSecurity.for_user(u).must_change_password)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_username_rules(self):
        self.client.force_login(self.admin)
        r, pw = self.add_user(username="Fathiakmal")
        self.assertIsNotNone(pw)
        self.assertTrue(User.objects.filter(username="Fathiakmal").exists())
        r, pw = self.add_user(username="  fathiAKMAL ")
        self.assertIsNone(pw)
        self.assertContains(r, "sudah dipakai")
        r, pw = self.add_user(username="ADM")
        self.assertContains(r, "sudah dipakai")
        r, pw = self.add_user(username="   ")
        self.assertIsNone(pw)

    def test_login_ignores_case(self):
        make_user("Fathiakmal", VIEWER)
        r = self.client.post(reverse("login"), {"username": "fathiakmal", "password": "x-pass-12345"})
        self.assertEqual(r.status_code, 302)

    def test_lockout_and_unlock(self):
        url = reverse("login")
        for _ in range(5):
            self.client.post(url, {"username": "vw", "password": "salah-salah"})
        sec = UserSecurity.for_user(self.viewer)
        self.assertTrue(sec.is_locked())
        r = self.client.post(url, {"username": "vw", "password": "x-pass-12345"})
        self.assertContains(r, "Akun terkunci")
        self.client.force_login(self.admin)
        self.client.post(reverse("settings_users"), {"action": "unlock", "pk": self.viewer.pk})
        self.client.logout()
        r = self.client.post(url, {"username": "vw", "password": "x-pass-12345"})
        self.assertEqual(r.status_code, 302)

    def test_admin_guards(self):
        self.client.force_login(self.admin)
        url = reverse("settings_users")
        self.client.post(url, {"action": "toggle", "pk": self.admin.pk})
        self.client.post(url, {"action": "role", "pk": self.admin.pk, "role": VIEWER})
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)
        self.assertEqual(role_of(User.objects.get(pk=self.admin.pk)), ADMIN)
        # admin kedua boleh diturunkan selama masih ada admin aktif lain
        other = make_user("adm2", ADMIN)
        self.client.post(url, {"action": "role", "pk": other.pk, "role": VIEWER})
        self.assertEqual(role_of(User.objects.get(pk=other.pk)), VIEWER)

    def test_last_active_admin_is_protected(self):
        from monitoring.views import _active_admins
        self.assertEqual([u.username for u in _active_admins()], ["adm"])
        other = make_user("adm2", ADMIN)
        self.client.force_login(other)
        # adm2 menonaktifkan adm: boleh karena adm2 tetap admin aktif
        self.client.post(reverse("settings_users"), {"action": "toggle", "pk": self.admin.pk})
        self.assertEqual([u.username for u in _active_admins()], ["adm2"])
        # adm2 tidak bisa menurunkan/menonaktifkan diri sendiri, jadi selalu tersisa satu admin
        self.client.post(reverse("settings_users"), {"action": "toggle", "pk": other.pk})
        self.assertEqual([u.username for u in _active_admins()], ["adm2"])

    def test_deactivate_and_reset(self):
        self.client.force_login(self.admin)
        url = reverse("settings_users")
        self.client.post(url, {"action": "toggle", "pk": self.viewer.pk})
        self.viewer.refresh_from_db()
        self.assertFalse(self.viewer.is_active)
        self.client.post(url, {"action": "toggle", "pk": self.viewer.pk})
        r = self.client.post(url, {"action": "reset", "pk": self.viewer.pk})
        pw = re.search(r'<span class="pw">([^<]+)</span>', r.content.decode()).group(1)
        self.client.logout()
        self.assertTrue(self.client.login(username="vw", password=pw))
        self.assertTrue(UserSecurity.for_user(self.viewer).must_change_password)

    def test_non_admin_blocked(self):
        self.client.force_login(self.op)
        self.assertEqual(self.client.post(reverse("settings_users"), {"action": "toggle", "pk": self.viewer.pk}).status_code, 403)


class AssetVersionTests(TestCase):
    def test_static_urls_carry_version(self):
        from monitoring.templatetags.assets import asset
        url = asset("monitoring/app.css")
        self.assertRegex(url, r"app\.css\?v=[0-9a-f]{10}$")


class DataQualityTests(Base):
    def test_duplicate_names_flagged_in_api_and_site_list(self):
        Site.objects.filter(pk=self.c.pk).update(name=" site 1 ")
        self.client.force_login(self.op)
        data = self.api()
        self.assertEqual(self.row(data, self.a)["dup_with"], [3])
        self.assertEqual(self.row(data, self.b)["dup_with"], [])
        codes = [i["code"] for i in self.row(data, self.a)["issues"]]
        self.assertIn("name", codes)
        self.assertEqual(self.row(data, self.a)["level"], "yellow")
        r = self.client.get(reverse("site_list"))
        self.assertContains(r, "Juga dipakai Router 3")
        self.assertContains(r, "Perlu dicek · ")

    def test_conflicts_are_red_and_listed_first(self):
        for site, n in ((self.a, 1), (self.b, 2), (self.c, 3)):
            Site.objects.filter(pk=site.pk).update(nvr_sn=f"SN{n}", probe_target=f"203.0.113.10:388{n}",
                                                   camera_count=2, channel_capacity=4)
        # Bentrok yang lolos dari validasi (mis. data lama): SN sama.
        Site.objects.filter(pk=self.c.pk).update(nvr_sn="SN1")
        self.client.force_login(self.op)
        data = self.api()
        row_c = self.row(data, self.c)
        self.assertEqual(row_c["level"], "red")
        self.assertEqual(row_c["issues"][0]["code"], "sn")
        self.assertIn("Juga dipakai Router 1", [i["detail"] for i in row_c["issues"]])
        self.assertIsNone(self.row(data, self.b)["level"])
        self.assertEqual(data["counts"]["check"], 2)
        self.assertEqual(data["counts"]["check_red"], 2)
        r = self.client.get(reverse("site_list") + "?cek=1")
        self.assertEqual([s.pk for s in r.context["sites"]], [self.a.pk, self.c.pk])

    def test_over_capacity_and_expired_review(self):
        Site.objects.filter(pk=self.b.pk).update(camera_count=6, channel_capacity=4)
        self.client.force_login(self.op)
        self.post_note(self.b, "teknisi", days=1)
        OfflineNote.objects.filter(site=self.b).update(review_on=timezone.localdate() - timedelta(days=1))
        codes = {i["code"] for i in self.row(self.api(), self.b)["issues"]}
        self.assertTrue({"cams", "review"} <= codes)

    def test_form_rejects_duplicates_with_router_name(self):
        Site.objects.filter(pk=self.a.pk).update(nvr_sn="SN-A", probe_target="203.0.113.10:3881")
        dup = Site(site_id="S23-009", name="Baru", router_number=9, nvr_host=self.a.nvr_host,
                   probe_target="203.0.113.10:3881", nvr_sn="sn-a")
        with self.assertRaises(ValidationError) as ctx:
            dup.full_clean()
        errs = ctx.exception.message_dict
        self.assertIn("Router 1", errs["nvr_host"][0])
        self.assertIn("Router 1", errs["probe_target"][0])
        self.assertIn("Router 1", errs["nvr_sn"][0])
        same_router = Site(site_id="S23-010", name="X", router_number=1, nvr_host="192.168.99.100")
        with self.assertRaises(ValidationError) as ctx:
            same_router.full_clean()
        self.assertEqual(ctx.exception.message_dict["router_number"], ["Nomor router 1 sudah dipakai Site 1."])

    def test_archived_site_does_not_block_and_restore_checks_conflicts(self):
        Site.objects.filter(pk=self.a.pk).update(nvr_sn="SN-A", closed_on=timezone.localdate())
        new = Site(site_id="S23-009", name="Baru", router_number=9, nvr_host=self.a.nvr_host, nvr_sn="SN-A")
        new.full_clean()
        new.save()
        self.client.force_login(self.admin)
        r = self.client.post(reverse("site_restore", args=[self.a.pk]), follow=True)
        self.assertContains(r, "tidak bisa dipulihkan")
        self.a.refresh_from_db()
        self.assertTrue(self.a.is_archived)

    def test_check_sites_flags_ip_probe_and_router_duplicates(self):
        from monitoring import quality
        x = Site(pk=101, site_id="S23-101", name="A", router_number=5, nvr_host="192.168.35.100",
                 probe_target="203.0.113.10:3885", nvr_sn="S1")
        y = Site(pk=102, site_id="S23-102", name="B", router_number=5, nvr_host="192.168.35.100",
                 probe_target="203.0.113.10:3885", nvr_sn="S2")
        issues = quality.check_sites([x, y])
        self.assertEqual({i.code for i in issues[101] if i.level == quality.RED}, {"ip", "probe", "router"})
        self.assertIn("S23-102", next(i.detail for i in issues[101] if i.code == "router"))

    def test_empty_probe_only_flagged_for_prometheus(self):
        from types import SimpleNamespace
        from monitoring import quality
        x = Site(pk=101, site_id="S23-101", name="A", router_number=5, nvr_host="192.168.35.100", nvr_sn="S1")
        sample = SimpleNamespace(source="sample", targets=None)
        prom = SimpleNamespace(source="prometheus", targets=SimpleNamespace(matched_pks=set()))
        self.assertNotIn(101, quality.check_sites([x], sample))
        self.assertEqual([i.code for i in quality.check_sites([x], prom)[101]], ["no_probe"])

    def test_sample_data_has_demo_problems(self):
        from io import StringIO
        from django.core.management import call_command
        call_command("load_sample_data", "--reset", stdout=StringIO())
        self.client.force_login(self.op)
        data = self.api()
        self.assertGreaterEqual(data["counts"]["check_red"], 2)
        self.assertLess(data["counts"]["check"], 15)
