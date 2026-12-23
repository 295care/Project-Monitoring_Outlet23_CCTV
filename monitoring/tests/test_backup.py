import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from monitoring import backup
from monitoring.models import AuditLog
from monitoring.roles import ADMIN, OPERATOR, set_role


class BackupTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.req = Path(tmp.name) / "hasil", Path(tmp.name) / "minta"
        self.dir.mkdir()
        self.req.mkdir()
        o = override_settings(BACKUP_DIR=str(self.dir), BACKUP_REQUEST_DIR=str(self.req))
        o.enable()
        self.addCleanup(o.disable)
        self.admin = User.objects.create_user("admin1", password="x")
        set_role(self.admin, ADMIN)
        self.op = User.objects.create_user("op1", password="x")
        set_role(self.op, OPERATOR)
        self.client.force_login(self.admin)
        self.url = reverse("settings_backup")

    def add(self, age=timedelta(hours=1), kind="otomatis", content=b"terenkripsi"):
        at = timezone.localtime(timezone.now() - age)
        p = self.dir / f"outlet23-{kind}-{at:%Y%m%d-%H%M%S}.dump.gpg"
        p.write_bytes(content)
        return p.name

    def status(self, state, age=timedelta(minutes=1), error=""):
        at = (timezone.now() - age).isoformat()
        (self.dir / "status.json").write_text(json.dumps({"state": state, "at": at, "error": error}))

    def test_admin_only(self):
        name = self.add()
        self.client.force_login(self.op)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url).status_code, 403)
        self.assertEqual(self.client.post(reverse("backup_download"), {"file": name}).status_code, 403)
        self.assertFalse((self.req / "sekarang").exists())

    def test_lists_newest_first_and_ignores_other_files(self):
        old, new = self.add(timedelta(days=2)), self.add(kind="manual")
        (self.dir / ".sementara-outlet23-manual-20260101-000000.dump.gpg").write_bytes(b"x")
        (self.dir / "lain.txt").write_bytes(b"x")
        self.assertEqual([e.name for e in backup.entries()], [new, old])
        self.assertContains(self.client.get(self.url), "Backup berjalan normal")

    def test_download_is_audited(self):
        name = self.add(content=b"isi-file")
        r = self.client.post(reverse("backup_download"), {"file": name})
        self.assertEqual(b"".join(r.streaming_content), b"isi-file")
        self.assertIn(name, r["Content-Disposition"])
        self.assertEqual(AuditLog.objects.get(action="backup").summary, f"Unduh backup {name}")

    def test_download_rejects_other_paths(self):
        (self.dir / "status.json").write_text("{}")
        for bad in ("status.json", "../minta/sekarang", "/etc/passwd", ""):
            self.assertEqual(self.client.post(reverse("backup_download"), {"file": bad}).status_code, 404)
        self.assertEqual(self.client.get(reverse("backup_download")).status_code, 405)

    def test_request_creates_flag_once(self):
        self.client.post(self.url)
        self.assertTrue((self.req / "sekarang").exists())
        r = self.client.post(self.url, follow=True)
        self.assertContains(r, "sedang diproses")
        self.assertEqual(AuditLog.objects.filter(action="backup").count(), 1)

    def test_request_refused_right_after_backup(self):
        self.add(timedelta(seconds=20))
        self.assertContains(self.client.post(self.url, follow=True), "baru saja dibuat")
        self.assertFalse((self.req / "sekarang").exists())

    def test_failed_and_interrupted_runs(self):
        self.add()
        self.status("gagal", error="Disk penuh")
        self.assertContains(self.client.get(self.url), "Disk penuh")
        self.status("jalan")
        self.assertTrue(backup.state()["running"])
        self.status("jalan", age=timedelta(hours=1))
        s = backup.state()
        self.assertTrue(s["failed"] and not s["busy"])

    def test_alert_on_other_pages_for_admin_only(self):
        self.add(timedelta(days=3))
        self.assertContains(self.client.get(reverse("dashboard")), "Buka menu Backup")
        self.client.force_login(self.op)
        self.assertNotContains(self.client.get(reverse("dashboard")), "Buka menu Backup")

    def test_not_installed(self):
        with override_settings(BACKUP_DIR=os.path.join(str(self.dir), "tidak-ada")):
            self.assertContains(self.client.get(self.url), "--pasang")
            self.assertNotContains(self.client.get(reverse("dashboard")), "Buka menu Backup")
            self.assertContains(self.client.post(self.url, follow=True), "belum dipasang")

    def drive(self, state="ok", age=timedelta(hours=1), error=""):
        (self.dir / "drive.json").write_text(json.dumps({
            "state": state, "error": error, "count": 3, "last_ok": (timezone.now() - age).isoformat()}))

    def test_drive_status(self):
        self.add()
        self.assertContains(self.client.get(self.url), "belum disambungkan")
        self.assertEqual(backup.state()["alert"], "")
        self.drive()
        self.assertContains(self.client.get(self.url), "lengkap")
        self.drive("gagal", error="Izin Google sudah habis")
        self.assertContains(self.client.get(self.url), "Izin Google sudah habis")
        self.assertIn("Google Drive gagal", backup.state()["alert"])
        self.drive(age=timedelta(days=3))
        self.assertIn("sudah lama", backup.state()["alert"])
