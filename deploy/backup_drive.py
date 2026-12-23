#!/usr/bin/env python3
"""Salinan backup di Google Drive. Dipanggil sebagai root oleh outlet23-backup.

  hubungkan   minta izin Google sekali (kode diketik di browser perangkat lain)
  unggah      unggah file backup yang belum ada di Drive, lalu rapikan yang lama
  lepas       cabut izin; file yang sudah ada di Drive dibiarkan

Izin yang diminta hanya drive.file: program ini cuma bisa melihat file yang dibuatnya sendiri.
Hanya memakai pustaka bawaan Python.
"""

import fcntl
import getpass
import hashlib
import http.client
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

CONFIG = "/etc/outlet23/backup-drive.json"
DIR = "/var/backups/outlet23"
LOCK = "/run/outlet23-backup-drive.lock"
GROUP = "outlet23"
AUTH = "https://oauth2.googleapis.com"
API = "https://www.googleapis.com"
SCOPE = "https://www.googleapis.com/auth/drive.file"
FOLDER = "Backup CMS Outlet 23"
FOLDER_MIME = "application/vnd.google-apps.folder"
NAME_RE = re.compile(r"^outlet23-(otomatis|manual)-\d{8}-\d{6}\.dump\.gpg$")
# Harus lebih banyak dari yang disimpan di VPS, supaya file lama tidak diunggah ulang.
KEEP = {"otomatis": 90, "manual": 10}
TRIES = 3
RETRY_WAIT = 10


class DriveError(Exception):
    pass


def _open(req):
    """Kirim permintaan; gangguan sementara dicoba lagi. Mengembalikan (status, header, isi)."""
    for attempt in range(1, TRIES + 1):
        try:
            if hasattr(req.data, "seek"):
                req.data.seek(0)
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code not in (429, 500, 502, 503, 504) or attempt == TRIES:
                return e.code, e.headers, body
        except (OSError, http.client.HTTPException) as e:
            if attempt == TRIES:
                raise DriveError(f"Google tidak bisa dihubungi ({type(e).__name__}).") from e
        time.sleep(RETRY_WAIT * attempt)


def _json(body):
    try:
        data = json.loads(body)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _form(path, **fields):
    code, _, body = _open(urllib.request.Request(AUTH + path, data=urllib.parse.urlencode(fields).encode()))
    return code, _json(body)


def _reason(data):
    err = data.get("error")
    return str(err.get("message", "") if isinstance(err, dict) else data.get("error_description") or err or "")[:200]


class Drive:
    def __init__(self, config):
        self.config = config
        code, data = _form("/token", client_id=config["client_id"], client_secret=config["client_secret"],
                           refresh_token=config["refresh_token"], grant_type="refresh_token")
        if data.get("error") == "invalid_grant":
            raise DriveError("Izin Google sudah habis atau dicabut. Jalankan di VPS: sudo outlet23-backup --drive")
        if code != 200 or "access_token" not in data:
            raise DriveError(f"Google menolak login ({code}). {_reason(data)}")
        self.token = data["access_token"]

    def request(self, method, url, payload=None, headers=None, data=None):
        h = {"Authorization": f"Bearer {self.token}", **(headers or {})}
        if payload is not None:
            data = json.dumps(payload).encode()
            h["Content-Type"] = "application/json; charset=UTF-8"
        code, head, body = _open(urllib.request.Request(url, data=data, headers=h, method=method))
        out = _json(body)
        if code >= 400 and code != 404:
            raise DriveError(f"Google Drive menolak permintaan ({code}). {_reason(out)}")
        return code, head, out

    def folder(self):
        fid = self.config.get("folder_id")
        if fid:
            code, _, data = self.request("GET", f"{API}/drive/v3/files/{fid}?fields=id,trashed")
            if code == 200 and not data.get("trashed"):
                return fid
        code, _, data = self.request("POST", f"{API}/drive/v3/files?fields=id",
                                     {"name": FOLDER, "mimeType": FOLDER_MIME})
        if "id" not in data:
            raise DriveError(f"Folder di Google Drive tidak bisa dibuat ({code}).")
        self.config["folder_id"] = data["id"]
        save_config(self.config)
        return data["id"]

    def files(self, folder):
        found, page = [], ""
        while True:
            q = {"q": f"'{folder}' in parents and trashed = false", "pageSize": 1000,
                 "fields": "nextPageToken,files(id,name)"}
            if page:
                q["pageToken"] = page
            code, _, data = self.request("GET", f"{API}/drive/v3/files?{urllib.parse.urlencode(q)}")
            if code != 200:
                raise DriveError("Daftar file di Google Drive tidak bisa dibaca.")
            found += [f for f in data.get("files", []) if NAME_RE.match(f["name"])]
            page = data.get("nextPageToken", "")
            if not page:
                return found

    def upload(self, folder, path):
        size = os.path.getsize(path)
        md5 = hashlib.md5(usedforsecurity=False)
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                md5.update(chunk)
        _, head, _ = self.request(
            "POST", f"{API}/upload/drive/v3/files?uploadType=resumable&fields=id,md5Checksum",
            {"name": os.path.basename(path), "parents": [folder]},
            {"X-Upload-Content-Type": "application/octet-stream", "X-Upload-Content-Length": str(size)})
        session = head.get("Location")
        if not session:
            raise DriveError("Google Drive tidak menerima unggahan.")
        with open(path, "rb") as f:
            _, _, data = self.request("PUT", session, data=f, headers={
                "Content-Length": str(size), "Content-Type": "application/octet-stream"})
        if "id" not in data:
            raise DriveError("Unggahan ke Google Drive terputus.")
        if data.get("md5Checksum") != md5.hexdigest():
            self.trash(data["id"])
            raise DriveError("File di Google Drive tidak sama dengan aslinya; unggahan dibatalkan.")
        return data["id"]

    def trash(self, file_id):
        # Masuk Sampah Drive (30 hari), bukan dihapus permanen.
        self.request("PATCH", f"{API}/drive/v3/files/{file_id}", {"trashed": True})


def _write(path, data, mode, group=None):
    tmp = f"{path}.baru"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    if group:
        shutil.chown(tmp, group=group)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def save_config(config):
    _write(CONFIG, config, 0o600)


def load_config():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except (OSError, ValueError):
        raise DriveError("Google Drive belum disambungkan. Jalankan: sudo outlet23-backup --drive") from None


def _status_path():
    return os.path.join(DIR, "drive.json")


def write_status(state, error="", ok=None, count=None):
    """Status untuk halaman Pengaturan > Backup (tanpa kode rahasia)."""
    try:
        with open(_status_path()) as f:
            old = json.load(f)
    except (OSError, ValueError):
        old = {}
    _write(_status_path(), {
        "state": state, "at": datetime.now(timezone.utc).isoformat(), "error": error,
        "last_ok": ok or old.get("last_ok", ""), "count": old.get("count", 0) if count is None else count,
    }, 0o640, GROUP)


def sync():
    config = load_config()
    with open(LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            drive = Drive(config)
            folder = drive.folder()
            remote = drive.files(folder)
            have = {f["name"] for f in remote}
            for name in sorted(n for n in os.listdir(DIR) if NAME_RE.match(n) and n not in have):
                print(f"==> Mengunggah {name} ke Google Drive")
                remote.append({"id": drive.upload(folder, os.path.join(DIR, name)), "name": name})
            left = len(remote)
            for kind, keep in KEEP.items():
                same = sorted((f for f in remote if NAME_RE.match(f["name"])[1] == kind),
                              key=lambda f: f["name"], reverse=True)
                for f in same[keep:]:
                    drive.trash(f["id"])
                    left -= 1
        except DriveError as e:
            write_status("gagal", str(e))
            raise
        except Exception as e:
            write_status("gagal", f"Kesalahan tidak terduga ({type(e).__name__}).")
            raise
        write_status("ok", ok=datetime.now(timezone.utc).isoformat(), count=left)
    print(f"==> Google Drive sudah lengkap: {left} file di folder \"{FOLDER}\".")


def connect():
    print("Client ID dan Client Secret dibuat di Google Cloud Console (lihat PANDUAN-VPS.md).")
    client_id = input("Client ID: ").strip()
    if not client_id.endswith(".apps.googleusercontent.com"):
        raise DriveError("Client ID harus berakhiran .apps.googleusercontent.com")
    secret = getpass.getpass("Client Secret (tidak tampil): ").strip()
    if not secret:
        raise DriveError("Client Secret kosong, dibatalkan.")
    code, dev = _form("/device/code", client_id=client_id, scope=SCOPE)
    if "device_code" not in dev:
        raise DriveError(f"Google menolak Client ID ({code}). Pastikan jenisnya "
                         f"\"TVs and Limited Input devices\". {_reason(dev)}")
    print(f"\nBuka {dev.get('verification_url', 'https://www.google.com/device')} di HP atau laptop,")
    print(f"login dengan akun Google untuk backup, lalu ketik kode ini:  {dev['user_code']}\n")
    print("Menunggu persetujuan...", flush=True)
    wait, end = int(dev.get("interval", 5)), time.monotonic() + int(dev.get("expires_in", 1800))
    while time.monotonic() < end:
        time.sleep(wait)
        code, tok = _form("/token", client_id=client_id, client_secret=secret, device_code=dev["device_code"],
                          grant_type="urn:ietf:params:oauth:grant-type:device_code")
        if code == 200:
            break
        err = tok.get("error")
        if err == "slow_down":
            wait += 5
        elif err == "access_denied":
            raise DriveError("Izin ditolak di browser.")
        elif err != "authorization_pending":
            raise DriveError(f"Google menolak ({code}). {_reason(tok)}")
    else:
        raise DriveError("Waktu habis. Jalankan lagi.")
    if "refresh_token" not in tok or SCOPE not in tok.get("scope", SCOPE).split():
        raise DriveError("Izin Google Drive tidak diberikan. Ulangi dan setujui akses file.")
    config = {"client_id": client_id, "client_secret": secret, "refresh_token": tok["refresh_token"]}
    try:
        old = load_config()
        if old.get("client_id") == client_id and old.get("folder_id"):
            config["folder_id"] = old["folder_id"]
    except DriveError:
        pass
    save_config(config)
    print("==> Google Drive tersambung.")


def disconnect():
    config = load_config()
    code, _ = _form("/revoke", token=config["refresh_token"])
    for path in (CONFIG, _status_path()):
        if os.path.exists(path):
            os.unlink(path)
    print("==> Google Drive dilepas. File yang sudah ada di Drive tidak dihapus.")
    if code != 200:
        print("    Izin belum tercabut di sisi Google; hapus sendiri di https://myaccount.google.com/connections")


def main(argv):
    actions = {"hubungkan": connect, "unggah": sync, "lepas": disconnect}
    if len(argv) != 2 or argv[1] not in actions:
        print(__doc__)
        return 1
    try:
        actions[argv[1]]()
    except DriveError as e:
        print(f"GAGAL: {e}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nDibatalkan.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
