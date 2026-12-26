"""
Buat atau rapikan akun lihat-saja ("monitor") di banyak NVR Hikvision sekaligus, lewat ISAPI.

Dipakai oleh perintah konsol `akun_monitor` (sudo outlet23-akun-monitor). Password admin NVR
hanya diketik saat perintah dijalankan: tidak disimpan di kode, database, log, atau file.

Langkah per NVR:
1. Login admin dan baca daftar akun (/ISAPI/Security/users). Login ditolak -> berhenti di NVR itu
   (satu kali coba saja, supaya NVR tidak mengunci IP server).
2. Akun monitor belum ada -> dibuat dengan level Viewer. Sudah ada -> passwordnya tidak diubah.
3. Izin akun monitor: Remote Live View dan Remote Playback (untuk "Putar 30 detik terakhir")
   dinyalakan untuk semua kanal (/ISAPI/Security/UserPermission).
4. Uji login dengan akun monitor (baca status kanal).
"""

import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from xml.sax.saxutils import escape

from . import channels

USERS_PATH = "/ISAPI/Security/users"
PERM_PATH = "/ISAPI/Security/UserPermission"
TIMEOUT = 8


class AdminRejected(Exception):
    pass


class NvrError(Exception):
    pass


@dataclass
class SetupResult:
    ok: bool
    message: str
    created: bool = False
    live_view: bool = False
    admin_rejected: bool = False
    poll: object = None


def _request(opener, url, method="GET", body=None):
    data = body.encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/xml; charset=UTF-8")
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            return r.read(2_000_000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise AdminRejected() from e
        detail = ""
        try:
            detail = _status_text(e.read(4000).decode("utf-8", "replace"))
        except Exception:
            pass
        raise NvrError(f"HTTP {e.code}{': ' + detail if detail else ''}") from e


def _status_text(xml_text):
    """Ambil subStatusCode/statusString dari ResponseStatus Hikvision, kalau ada."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return ""
    return channels._text(root, "subStatusCode") or channels._text(root, "statusString")


def parse_users(xml_text):
    root = ET.fromstring(xml_text)
    out = []
    for node in root.iter():
        if channels._local(node.tag) != "User":
            continue
        try:
            uid = int(channels._text(node, "id"))
        except ValueError:
            continue
        out.append((uid, channels._text(node, "userName"), channels._text(node, "userLevel")))
    return out


def _user_xml(uid, name, password, admin_password=None):
    extra = f"<loginPassword>{escape(admin_password)}</loginPassword>" if admin_password else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<User version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
        f"<id>{uid}</id><userName>{escape(name)}</userName><password>{escape(password)}</password>"
        f"<userLevel>Viewer</userLevel>{extra}</User>"
    )


def _child(node, name, create=False):
    for c in node:
        if channels._local(c.tag) == name:
            return c
    if not create:
        return None
    ns = node.tag[: node.tag.index("}") + 1] if node.tag.startswith("{") else ""
    return ET.SubElement(node, ns + name)


def enable_live_view(perm_xml):
    """Nyalakan Remote Live View dan Remote Playback (semua kanal) di XML UserPermission.

    Playback dipakai untuk mengambil rekaman 30 detik sebelum kamera mati (baca-saja). Mengembalikan XML baru.
    """
    root = ET.fromstring(perm_xml)
    if root.tag.startswith("{"):
        ET.register_namespace("", root.tag[1: root.tag.index("}")])
    remote = _child(root, "remotePermission")
    if remote is None:
        raise NvrError("format izin akun tidak dikenali (remotePermission tidak ada)")
    for name in ("preview", "playBack"):
        _child(remote, name, create=True).text = "true"
    for node in remote.iter():
        if channels._local(node.tag) == "videoChannelPermission":
            for name in ("preview", "playBack"):
                _child(node, name, create=True).text = "true"
    return ET.tostring(root, encoding="unicode")


def _permission_id(opener, base, uid):
    root = ET.fromstring(_request(opener, base + PERM_PATH))
    for node in root.iter():
        if channels._local(node.tag) != "UserPermission":
            continue
        if channels._text(node, "userID") == str(uid):
            return channels._text(node, "id")
    return None


def setup_monitor(address, admin_creds, monitor_creds, dry_run=False):
    """Siapkan akun monitor di satu NVR. address = 'ip:port' (alamat probe)."""
    base = f"http://{address}"
    opener = channels._opener(base, admin_creds)
    mon_user, mon_pw = monitor_creds
    try:
        users = parse_users(_request(opener, base + USERS_PATH))
        found = next((u for u in users if u[1] == mon_user), None)
        if dry_run:
            return SetupResult(True, f"login admin OK, akun {mon_user} {'sudah ada' if found else 'belum ada'}")
        created = False
        if found is None:
            new_id = max([u[0] for u in users] + [1]) + 1
            try:
                _request(opener, base + USERS_PATH, "POST", _user_xml(new_id, mon_user, mon_pw, admin_creds[1]))
            except NvrError:
                # Firmware lama tidak mengenal loginPassword: coba sekali tanpa itu.
                _request(opener, base + USERS_PATH, "POST", _user_xml(new_id, mon_user, mon_pw))
            users = parse_users(_request(opener, base + USERS_PATH))
            found = next((u for u in users if u[1] == mon_user), None)
            if found is None:
                raise NvrError("akun monitor tidak muncul setelah dibuat")
            created = True
        live = False
        note = ""
        try:
            pid = _permission_id(opener, base, found[0])
            if pid:
                perm = _request(opener, f"{base}{PERM_PATH}/{pid}")
                _request(opener, f"{base}{PERM_PATH}/{pid}", "PUT", enable_live_view(perm))
                live = True
            else:
                note = "izin akun tidak ditemukan"
        except NvrError as e:
            note = f"izin Live View gagal diatur ({e})"
        poll = channels.poll_nvr(address, monitor_creds)
        if not poll.ok:
            return SetupResult(False, f"akun {'dibuat' if created else 'sudah ada'}, tapi uji login monitor gagal: {poll.error}",
                               created=created, live_view=live, poll=poll)
        up = sum(1 for c in poll.channels if c.online)
        parts = ["akun dibuat" if created else "akun sudah ada",
                 "Live View aktif" if live else (note or "Live View belum diatur"),
                 f"{up}/{len(poll.channels)} kamera aktif"]
        return SetupResult(True, ", ".join(parts), created=created, live_view=live, poll=poll)
    except AdminRejected:
        return SetupResult(False, "password admin ditolak NVR", admin_rejected=True)
    except NvrError as e:
        return SetupResult(False, f"NVR menolak: {e}")
    except ET.ParseError:
        return SetupResult(False, "jawaban NVR bukan XML yang dikenali")
    except (urllib.error.URLError, OSError) as e:
        return SetupResult(False, f"NVR tidak bisa dihubungi: {getattr(e, 'reason', e)}"[:200])


# --- Izin akun monitor untuk detail hardisk (S.M.A.R.T.) ------------------------------------

LOG_PERM, CONFIG_PERM = "logOrStateCheck", "parameterConfig"


@dataclass
class AccessResult:
    ok: bool                 # akun monitor sekarang bisa membaca detail hardisk
    message: str
    changed: bool = False    # izin di NVR diubah dan dibiarkan aktif
    admin_rejected: bool = False


def _allow(perm_xml, name):
    """XML UserPermission dengan satu izin remote dinyalakan."""
    root = ET.fromstring(perm_xml)
    if root.tag.startswith("{"):
        ET.register_namespace("", root.tag[1: root.tag.index("}")])
    remote = _child(root, "remotePermission")
    if remote is None:
        raise NvrError("format izin akun tidak dikenali (remotePermission tidak ada)")
    _child(remote, name, create=True).text = "true"
    return ET.tostring(root, encoding="unicode")


def _why_not(opener, url):
    """"" kalau url bisa dibaca, selain itu alasan penolakan NVR."""
    try:
        _request(opener, url)
        return ""
    except AdminRejected:
        return "HTTP 401"
    except NvrError as e:
        return str(e)


def fix_smart_access(address, admin_creds, monitor_creds, path, diagnose=False):
    """Beri akun monitor izin membaca detail hardisk (path = alamat status S.M.A.R.T.).

    Yang dinyalakan hanya izin "lihat log dan status", dan hanya dibiarkan aktif kalau memang membantu.
    diagnose: kalau itu belum cukup, coba juga izin "ubah pengaturan" dan akun admin untuk mencari
    penyebabnya. Izin ubah pengaturan selalu dikembalikan lagi, karena akun monitor harus tetap lihat-saja.
    """
    base = f"http://{address}"
    url = base + path

    def monitor_error():
        return _why_not(channels._opener(base, monitor_creds), url)

    try:
        first = monitor_error()
        if not first:
            return AccessResult(True, "akun monitor sudah bisa membaca detail hardisk")
        opener = channels._opener(base, admin_creds)
        user = next((u for u in parse_users(_request(opener, base + USERS_PATH)) if u[1] == monitor_creds[0]), None)
        if user is None:
            return AccessResult(False, "akun monitor tidak ada di NVR ini")
        pid = _permission_id(opener, base, user[0])
        if not pid:
            return AccessResult(False, "izin akun monitor tidak ditemukan")
        perm_url = f"{base}{PERM_PATH}/{pid}"
        original = _request(opener, perm_url)
        notes = [f"tanpa perubahan: {first}"]
        for name, label in [(LOG_PERM, "lihat log dan status")] + ([(CONFIG_PERM, "ubah pengaturan")] if diagnose else []):
            keep = False
            try:
                try:
                    _request(opener, perm_url, "PUT", _allow(original, name))
                except NvrError as e:
                    notes.append(f"izin {label}: tidak bisa dinyalakan ({e})")
                    continue
                error = monitor_error()
                if not error and name == LOG_PERM:
                    keep = True
                    return AccessResult(True, f"izin {label} dinyalakan, detail hardisk sekarang terbaca", changed=True)
                notes.append(f"izin {label}: {error or 'BISA, tetapi dikembalikan karena akun monitor harus lihat-saja'}")
            finally:
                if not keep:
                    _restore(opener, perm_url, original)
        if diagnose:
            notes.append(f"akun {admin_creds[0]}: {_why_not(opener, url) or 'BISA'}")
        return AccessResult(False, "; ".join(notes))
    except AdminRejected:
        return AccessResult(False, "password admin ditolak NVR", admin_rejected=True)
    except NvrError as e:
        return AccessResult(False, f"NVR menolak: {e}")
    except ET.ParseError:
        return AccessResult(False, "jawaban NVR bukan XML yang dikenali")
    except (urllib.error.URLError, OSError) as e:
        return AccessResult(False, f"NVR tidak bisa dihubungi: {getattr(e, 'reason', e)}"[:200])


def _restore(opener, perm_url, original):
    try:
        _request(opener, perm_url, "PUT", original)
    except (AdminRejected, NvrError, urllib.error.URLError, OSError) as e:
        raise NvrError(f"izin akun monitor GAGAL dikembalikan ({e}). Periksa izin akun monitor di web NVR") from e
