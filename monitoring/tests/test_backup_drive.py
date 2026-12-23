"""Uji deploy/backup_drive.py dengan Google tiruan (tanpa internet)."""

import contextlib
import hashlib
import importlib.util
import io
import json
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import SkipTest, TestCase, mock
from urllib.parse import parse_qs, urlparse

try:
    import fcntl  # noqa: F401  (hanya ada di Linux/macOS; skripnya hanya jalan di VPS)
except ImportError:
    raise SkipTest("backup_drive.py hanya untuk Linux")

SRC = Path(__file__).resolve().parents[2] / "deploy" / "backup_drive.py"
spec = importlib.util.spec_from_file_location("backup_drive", SRC)
bd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bd)

NAME = "outlet23-otomatis-202612{:02d}-023000.dump.gpg"


class FakeGoogle(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, data=None, headers=()):
        body = json.dumps(data or {}).encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def handle_any(self):
        g, path, body = self.server.g, urlparse(self.path), self.body()
        if path.path == "/device/code":
            return self.reply(200, {"device_code": "dc", "user_code": "ABCD-EFGH", "interval": 0, "expires_in": 30})
        if path.path == "/token":
            f = parse_qs(body.decode())
            if f["grant_type"][0] == "refresh_token":
                if g["revoked"]:
                    return self.reply(400, {"error": "invalid_grant"})
                return self.reply(200, {"access_token": "at"})
            if g["pending"]:
                g["pending"] -= 1
                return self.reply(428, {"error": "authorization_pending"})
            return self.reply(200, {"access_token": "at", "refresh_token": "rt", "scope": bd.SCOPE})
        if self.headers.get("Authorization") != "Bearer at":
            return self.reply(401)
        fid = path.path.rsplit("/", 1)[1]
        if self.command == "PUT":
            if g["fail_puts"]:
                g["fail_puts"] -= 1
                return self.reply(503)
            f = g["files"][fid]
            f["data"] = body
            f["trashed"] = False
            md5 = "salah" if g["corrupt"] else hashlib.md5(body).hexdigest()
            return self.reply(200, {"id": fid, "md5Checksum": md5})
        if self.command == "POST":
            meta = json.loads(body)
            new = f"id{len(g['files'])}"
            upload = path.path.startswith("/upload")
            g["files"][new] = {**meta, "trashed": upload}
            loc = [("Location", f"http://127.0.0.1:{self.server.server_port}/sesi/{new}")] if upload else []
            return self.reply(200, {"id": new}, loc)
        if self.command == "PATCH":
            g["files"][fid].update(json.loads(body))
            return self.reply(200, {"id": fid})
        if fid != "files":
            f = g["files"].get(fid)
            return self.reply(200, {"id": fid, "trashed": f["trashed"]}) if f else self.reply(404)
        parent = parse_qs(path.query)["q"][0].split("'")[1]
        return self.reply(200, {"files": [{"id": i, "name": f["name"]} for i, f in g["files"].items()
                                          if parent in f.get("parents", []) and not f["trashed"]]})

    do_GET = do_POST = do_PUT = do_PATCH = handle_any


class DriveTests(TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), FakeGoogle)
        self.g = self.srv.g = {"files": {}, "revoked": False, "pending": 0, "fail_puts": 0, "corrupt": False}
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.dir = root / "hasil"
        self.dir.mkdir()
        self.config = root / "drive-config.json"
        url = f"http://127.0.0.1:{self.srv.server_port}"
        p = mock.patch.multiple(bd, AUTH=url, API=url, DIR=str(self.dir), CONFIG=str(self.config),
                                LOCK=str(root / "lock"), GROUP=None, RETRY_WAIT=0)
        p.start()
        self.addCleanup(p.stop)

    def run_cmd(self, action):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = bd.main(["x", action])
        return code, out.getvalue()

    def connect(self):
        bd.save_config({"client_id": "c", "client_secret": "s", "refresh_token": "rt"})

    def add(self, day, data=b"isi"):
        (self.dir / NAME.format(day)).write_bytes(data)

    def names(self):
        return sorted(f["name"] for f in self.g["files"].values() if f.get("parents") and not f["trashed"])

    def status(self):
        return json.loads((self.dir / "drive.json").read_text())

    def test_connect_waits_for_approval_and_hides_secret(self):
        self.g["pending"] = 2
        with mock.patch("builtins.input", return_value="1.apps.googleusercontent.com"), \
                mock.patch.object(bd.getpass, "getpass", return_value="RAHASIA"):
            code, out = self.run_cmd("hubungkan")
        self.assertEqual(code, 0, out)
        self.assertIn("ABCD-EFGH", out)
        self.assertNotIn("RAHASIA", out)
        self.assertEqual(json.loads(self.config.read_text())["refresh_token"], "rt")
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)

    def test_uploads_only_missing_files(self):
        self.connect()
        self.add(1), self.add(2)
        (self.dir / "status.json").write_text("{}")
        self.assertEqual(self.run_cmd("unggah")[0], 0)
        self.assertEqual(self.names(), [NAME.format(1), NAME.format(2)])
        total = len(self.g["files"])
        self.add(3)
        self.assertEqual(self.run_cmd("unggah")[0], 0)
        self.assertEqual(len(self.g["files"]), total + 1)  # satu folder, satu file baru
        self.assertEqual((self.status()["state"], self.status()["count"]), ("ok", 3))

    def test_retries_with_full_content(self):
        self.connect()
        self.add(1, b"x" * 300_000)
        self.g["fail_puts"] = 2
        self.assertEqual(self.run_cmd("unggah")[0], 0)
        self.assertEqual([len(f["data"]) for f in self.g["files"].values() if "data" in f], [300_000])

    def test_corrupt_upload_is_not_kept(self):
        self.connect()
        self.add(1)
        self.g["corrupt"] = True
        self.assertEqual(self.run_cmd("unggah")[0], 1)
        self.assertEqual(self.names(), [])
        self.assertEqual(self.status()["state"], "gagal")

    def test_revoked_permission_keeps_last_success(self):
        self.connect()
        self.add(1)
        self.run_cmd("unggah")
        ok = self.status()["last_ok"]
        self.g["revoked"] = True
        code, out = self.run_cmd("unggah")
        self.assertEqual(code, 1)
        self.assertIn("--drive", out)
        self.assertEqual((self.status()["state"], self.status()["last_ok"]), ("gagal", ok))

    def test_old_files_go_to_trash_and_deleted_folder_is_recreated(self):
        self.connect()
        for d in range(1, 6):
            self.add(d)
        with mock.patch.dict(bd.KEEP, {"otomatis": 3}):
            self.run_cmd("unggah")
        self.assertEqual(self.names(), [NAME.format(d) for d in (3, 4, 5)])
        folder = json.loads(self.config.read_text())["folder_id"]
        self.g["files"][folder]["trashed"] = True
        self.assertEqual(self.run_cmd("unggah")[0], 0)
        self.assertNotEqual(json.loads(self.config.read_text())["folder_id"], folder)

    def test_not_connected(self):
        code, out = self.run_cmd("unggah")
        self.assertEqual(code, 1)
        self.assertIn("belum disambungkan", out)
