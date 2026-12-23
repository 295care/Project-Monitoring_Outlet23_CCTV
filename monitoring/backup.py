"""
Status backup database untuk menu Pengaturan > Backup (Admin).

Backup dibuat oleh `outlet23-backup` sebagai root (deploy/outlet23-backup), bukan oleh aplikasi web.
Aplikasi web hanya membaca folder hasilnya dan menaruh satu file permintaan yang dipantau systemd.
File backup terenkripsi, dan kuncinya tidak bisa dibaca aplikasi web.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.utils import timezone

NAME_RE = re.compile(r"^outlet23-(otomatis|manual)-(\d{8}-\d{6})\.dump\.gpg$")
KINDS = {"otomatis": "Otomatis", "manual": "Manual"}
STALE_AFTER = timedelta(hours=36)
# Proses yang tidak selesai selama ini dianggap gagal (mis. server mati di tengah jalan).
RUN_LIMIT = timedelta(minutes=30)
MIN_GAP = timedelta(minutes=2)


class BackupError(Exception):
    pass


@dataclass
class Entry:
    name: str
    kind: str
    at: datetime
    size: int

    @property
    def kind_label(self):
        return KINDS[self.kind]


def _dir():
    return Path(settings.BACKUP_DIR)


def _request_file():
    return Path(settings.BACKUP_REQUEST_DIR) / "sekarang"


def installed():
    return _dir().is_dir() and _request_file().parent.is_dir()


def entries():
    """File backup di server, terbaru dulu."""
    found = []
    try:
        for p in _dir().iterdir():
            m = NAME_RE.match(p.name)
            if m and p.is_file():
                # Jam di nama file selalu WIB (TIME_ZONE).
                at = timezone.make_aware(datetime.strptime(m[2], "%Y%m%d-%H%M%S"))
                found.append(Entry(p.name, m[1], at, p.stat().st_size))
    except OSError:
        return []
    return sorted(found, key=lambda e: e.at, reverse=True)


def _status():
    try:
        data = json.loads((_dir() / "status.json").read_text())
        return data["state"], datetime.fromisoformat(data["at"]), str(data.get("error", ""))
    except (OSError, ValueError, KeyError, TypeError):
        return "", None, ""


def drive_state(now=None):
    """Salinan di Google Drive (ditulis deploy/backup_drive.py), atau None jika belum disambungkan."""
    now = now or timezone.now()
    try:
        data = json.loads((_dir() / "drive.json").read_text())
        last_ok = datetime.fromisoformat(data["last_ok"]) if data.get("last_ok") else None
        failed = data["state"] != "ok"
        return {"failed": failed, "error": str(data.get("error", "")), "last_ok": last_ok,
                "count": int(data.get("count") or 0),
                "stale": last_ok is None or now - last_ok > STALE_AFTER}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def state(now=None):
    """Ringkasan untuk halaman Backup dan peringatan Admin."""
    now = now or timezone.now()
    if not installed():
        return {"installed": False, "alert": ""}
    files = entries()
    last = files[0] if files else None
    run, run_at, error = _status()
    running = run == "jalan" and now - run_at < RUN_LIMIT
    failed = run == "gagal" or (run == "jalan" and not running)
    waiting = _request_file().exists()
    stale = not running and (last is None or now - last.at > STALE_AFTER)
    if failed:
        alert = "Backup database terakhir gagal."
    elif stale:
        alert = ("Belum ada backup database." if last is None
                 else f"Backup database terakhir sudah lama ({timezone.localtime(last.at):%d/%m/%Y %H:%M}).")
    else:
        alert = ""
    drive = drive_state(now)
    if not alert and drive and drive["failed"]:
        alert = "Salinan backup ke Google Drive gagal."
    elif not alert and drive and drive["stale"]:
        alert = "Salinan backup ke Google Drive sudah lama tidak diperbarui."
    return {
        "drive": drive, "installed": True, "files": files, "last": last, "running": running, "waiting": waiting,
        "busy": running or waiting, "failed": failed, "failed_at": run_at if failed else None,
        "error": error or ("Proses berhenti di tengah jalan." if failed else ""),
        "stale": stale, "alert": alert, "total": sum(e.size for e in files),
    }


def request_now(now=None):
    """Minta backup dibuat. systemd (outlet23-backup-minta.path) yang menjalankannya sebagai root."""
    now = now or timezone.now()
    s = state(now)
    if not s["installed"]:
        raise BackupError("Backup belum dipasang di server ini.")
    if s["busy"]:
        raise BackupError("Backup sedang diproses. Tunggu sampai selesai.")
    if s["last"] and now - s["last"].at < MIN_GAP:
        raise BackupError("Backup baru saja dibuat. Coba lagi dalam 2 menit.")
    try:
        _request_file().touch()
    except OSError as e:
        raise BackupError("Permintaan tidak bisa disimpan di server.") from e


def find(name):
    """Path file backup dari daftar, atau None. Nama lain (termasuk path) ditolak."""
    return _dir() / name if any(e.name == name for e in entries()) else None
