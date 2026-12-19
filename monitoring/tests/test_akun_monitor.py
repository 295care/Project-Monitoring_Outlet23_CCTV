import hashlib
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from unittest import mock

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from monitoring import nvr_admin
from monitoring.models import AuditLog, ChannelPoll, Site
from monitoring.roles import ADMIN
from monitoring.tests.test_channels import NAMES_XML, STATUS_XML

NS = "http://www.hikvision.com/ver20/XMLSchema"
PERM_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<UserPermission version="2.0" xmlns="{NS}"><id>2</id><userID>2</userID><userType>viewer</userType>
<localPermission><preview>true</preview></localPermission>
<remotePermission><preview>false</preview><playBack>false</playBack>
<videoChannelPermissionList>
<videoChannelPermission><id>1</id><preview>false</preview><playBack>false</playBack></videoChannelPermission>
<videoChannelPermission><id>2</id><preview>false</preview><playBack>false</playBack></videoChannelPermission>
</videoChannelPermissionList></remotePermission></UserPermission>"""


class AdminNvr(BaseHTTPRequestHandler):
    """NVR tiruan: Digest auth (semua metode), daftar akun, izin akun, status kanal."""
    realm, nonce = "nvrtest", "abc123"
    accounts = {}
    users = []
    perm = ""
    failed_logins = 0
    writes = []

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/xml"):
        self.send_response(code)
        if code == 401:
            self.send_header("WWW-Authenticate", f'Digest realm="{self.realm}", qop="auth", nonce="{self.nonce}"')
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _who(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Digest "):
            return None
        p = {k.strip(): v.strip().strip('"') for k, v in (x.split("=", 1) for x in auth[7:].split(","))}
        pw = self.accounts.get(p.get("username"))
        if pw is None:
            type(self).failed_logins += 1
            return None
        ha1 = hashlib.md5(f"{p['username']}:{self.realm}:{pw}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{self.command}:{p['uri']}".encode()).hexdigest()
        want = hashlib.md5(f"{ha1}:{self.nonce}:{p['nc']}:{p['cnonce']}:auth:{ha2}".encode()).hexdigest()
        if p.get("response") != want:
            type(self).failed_logins += 1
            return None
        return p["username"]

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n).decode() if n else ""

    def handle_any(self):
        who = self._who()
        body = self._body()
        if who is None:
            return self._send(401)
        path = self.path
        if path.startswith("/ISAPI/ContentMgmt/InputProxy/channels/status"):
            return self._send(200, STATUS_XML.encode())
        if path.startswith("/ISAPI/ContentMgmt/InputProxy/channels"):
            return self._send(200, NAMES_XML.encode())
        if path.startswith("/ISAPI/System/deviceInfo"):
            return self._send(404)
        if who != "admin":
            return self._send(403)
        cls = type(self)
        if path == "/ISAPI/Security/users" and self.command == "GET":
            xml = "".join(f"<User><id>{i}</id><userName>{n}</userName><userLevel>{lv}</userLevel></User>" for i, n, lv in cls.users)
            return self._send(200, f'<UserList xmlns="{NS}">{xml}</UserList>'.encode())
        if path == "/ISAPI/Security/users" and self.command == "POST":
            cls.writes.append(("POST", body))
            uid = int(re.search(r"<id>(\d+)</id>", body).group(1))
            name = re.search(r"<userName>(.*?)</userName>", body).group(1)
            pw = re.search(r"<password>(.*?)</password>", body).group(1)
            cls.users.append((uid, name, "viewer"))
            cls.accounts[name] = pw.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
            return self._send(200, b"<ResponseStatus><statusCode>1</statusCode></ResponseStatus>")
        if path == "/ISAPI/Security/UserPermission" and self.command == "GET":
            return self._send(200, f'<UserPermissionList xmlns="{NS}">{cls.perm.split("?>", 1)[1]}</UserPermissionList>'.encode())
        if path == "/ISAPI/Security/UserPermission/2":
            if self.command == "PUT":
                cls.writes.append(("PUT", body))
                cls.perm = '<?xml version="1.0" encoding="UTF-8"?>' + body
                return self._send(200, b"<ResponseStatus><statusCode>1</statusCode></ResponseStatus>")
            return self._send(200, cls.perm.encode())
        return self._send(404)

    do_GET = do_POST = do_PUT = handle_any


class AkunMonitorTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), AdminNvr)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.addr = f"127.0.0.1:{cls.srv.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        super().tearDownClass()

    def setUp(self):
        AdminNvr.accounts = {"admin": "Admin-Rahasia1"}
        AdminNvr.users = [(1, "admin", "Administrator")]
        AdminNvr.perm = PERM_XML
        AdminNvr.failed_logins = 0
        AdminNvr.writes = []
        self.site = Site.objects.create(site_id="S23-031", name="Uji Massal", router_number=31,
                                        nvr_host="192.168.61.100", probe_target=self.addr, channel_capacity=4)
        env = mock.patch.dict("os.environ", {"NVR_MONITOR_USER": "monitor", "NVR_MONITOR_PASSWORD": "Mon<itor&1"})
        env.start()
        self.addCleanup(env.stop)

    def run_cmd(self, passwords, *args):
        out = StringIO()
        with mock.patch("getpass.getpass", side_effect=passwords):
            call_command("akun_monitor", *args, stdout=out)
        return out.getvalue()

    def test_enable_live_view_xml(self):
        xml = nvr_admin.enable_live_view(PERM_XML)
        self.assertNotIn("ns0:", xml)
        self.assertEqual(xml.count("<preview>true</preview>"), 4)  # lokal + remote + 2 kanal
        # Playback ikut dinyalakan untuk "Putar 30 detik terakhir" (lokal tidak disentuh).
        self.assertEqual(xml.count("<playBack>true</playBack>"), 3)  # remote + 2 kanal
        self.assertNotIn("<playBack>false</playBack>", xml)

    def test_creates_account_sets_live_view_and_enables_site(self):
        out = self.run_cmd(["Admin-Rahasia1"])
        self.assertIn("akun dibuat, Live View aktif, 1/2 kamera aktif", out)
        self.assertEqual(AdminNvr.accounts["monitor"], "Mon<itor&1")
        self.assertIn("<userLevel>Viewer</userLevel>", AdminNvr.writes[0][1])
        self.assertIn("<loginPassword>Admin-Rahasia1</loginPassword>", AdminNvr.writes[0][1])
        self.site.refresh_from_db()
        self.assertTrue(self.site.channel_check)
        self.assertTrue(ChannelPoll.objects.get(site=self.site).ok)
        log = AuditLog.objects.get(action="monitor")
        self.assertNotIn("Rahasia", str(log.summary) + str(log.changes))
        self.assertNotIn("Admin-Rahasia1", out)

    def test_existing_account_keeps_password(self):
        AdminNvr.users.append((2, "monitor", "viewer"))
        AdminNvr.accounts["monitor"] = "Mon<itor&1"
        out = self.run_cmd(["Admin-Rahasia1"])
        self.assertIn("akun sudah ada, Live View aktif", out)
        self.assertEqual([w[0] for w in AdminNvr.writes], ["PUT"])

    def test_dry_run_changes_nothing(self):
        out = self.run_cmd(["Admin-Rahasia1"], "--coba")
        self.assertIn("login admin OK, akun monitor belum ada", out)
        self.assertEqual(AdminNvr.writes, [])
        self.site.refresh_from_db()
        self.assertFalse(self.site.channel_check)

    def test_wrong_admin_password_one_attempt(self):
        out = self.run_cmd(["salah"])
        self.assertIn("password admin ditolak NVR", out)
        self.assertEqual(AdminNvr.failed_logins, 1)
        self.assertEqual(AdminNvr.writes, [])

    def test_stops_after_three_rejections(self):
        for r in (32, 33, 34, 35):
            Site.objects.create(site_id=f"S23-0{r}", name=f"Lain {r}", router_number=r,
                                nvr_host=f"192.168.{30 + r}.100", probe_target=f"203.0.113.{r}:80")
        rejected = nvr_admin.SetupResult(False, "password admin ditolak NVR", admin_rejected=True)
        with mock.patch("monitoring.nvr_admin.setup_monitor", return_value=rejected) as m:
            out = self.run_cmd(["salah"])
        self.assertIn("Dihentikan", out)
        self.assertEqual(m.call_count, 3)

    def test_special_password_per_router(self):
        AdminNvr.accounts["admin"] = "Khusus-31"
        out = self.run_cmd(["umum-salah", "Khusus-31"], "--beda", "31")
        self.assertIn("akun dibuat", out)


class SiteFormAutoTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm2", password="x-pass-12345")
        self.admin.groups.add(Group.objects.get(name=ADMIN))
        Site.objects.create(site_id="S23-001", name="Muntilan", router_number=1,
                            nvr_host="192.168.31.100", probe_target="203.0.113.5:3881")

    def test_only_name_and_router_needed(self):
        self.client.force_login(self.admin)
        r = self.client.post(reverse("site_create"), {"name": "Outlet Baru", "router_number": 57, "is_active": "on"})
        self.assertEqual(r.status_code, 302, r.content.decode()[:2000])
        s = Site.objects.get(router_number=57)
        self.assertEqual((s.nvr_host, s.nvr_port, s.probe_target, s.nvr_sn), ("192.168.87.100", 80, "203.0.113.5:3937", ""))

    def test_class_b_routers(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("site_create"), {"name": "Baru B", "router_number": 160, "is_active": "on"})
        s = Site.objects.get(router_number=160)
        self.assertEqual((s.nvr_host, s.probe_target), ("172.16.5.100", "203.0.113.5:4040"))

    def test_manual_values_win(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("site_create"), {"name": "Manual", "router_number": 58, "nvr_host": "192.168.200.100",
                                                  "nvr_port": 8080, "probe_target": "203.0.113.9:5000", "is_active": "on"})
        s = Site.objects.get(router_number=58)
        self.assertEqual((s.nvr_host, s.nvr_port, s.probe_target), ("192.168.200.100", 8080, "203.0.113.9:5000"))
