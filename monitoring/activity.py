"""
Log aktivitas akun: login, login gagal, logout, dan ganti password.

MAC address tidak ada di sini karena tidak pernah sampai ke server lewat internet.
Penggantinya: alamat IP, browser, jenis perangkat, dan kode perangkat. Kode perangkat
berasal dari cookie bertanda tangan yang ditanam di browser saat login, jadi laptop atau
HP yang sama tetap dikenali walau IP-nya berubah. Cookie dihapus atau mode penyamaran
terbaca sebagai perangkat baru.

Pencatatan memakai sinyal login Django, sehingga login lewat /kelola-akun/ ikut tercatat.
"""

import ipaddress
import logging
import re
import secrets
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed
from django.db import transaction
from django.db.models import F
from django.dispatch import receiver
from django.utils import timezone

from .models import UserActivity

log = logging.getLogger(__name__)

DEVICE_COOKIE = "cms_device"
DEVICE_COOKIE_AGE = 400 * 24 * 3600  # batas paling lama yang diterima browser
DEVICE_RE = re.compile(r"^[0-9a-f]{32}$")
# Login gagal berulang dari IP yang sama digabung jadi satu baris selama ini.
FAILED_MERGE = timedelta(minutes=10)
# Chrome/Edge mengirim model HP dan versi Windows hanya jika diminta lewat header ini.
ACCEPT_CH = "Sec-CH-UA-Model, Sec-CH-UA-Platform-Version"

BROWSERS = [
    (r"Edg(?:e|A|iOS)?/(\d+)", "Edge"),
    (r"(?:OPR|OPiOS)/(\d+)", "Opera"),
    (r"SamsungBrowser/(\d+)", "Samsung Internet"),
    (r"(?:Firefox|FxiOS)/(\d+)", "Firefox"),
    (r"(?:Chrome|CriOS)/(\d+)", "Chrome"),
    (r"Version/(\d+)[\d.]* (?:Mobile/\S+ )?Safari/", "Safari"),
]


def client_ip(request):
    """
    IP pengguna. Di VPS semua permintaan datang dari Nginx (127.0.0.1), yang selalu menimpa
    X-Real-IP dengan IP asli. Header itu hanya dipercaya jika pengirimnya memang server ini.
    X-Forwarded-For tidak dipakai karena bagian depannya bisa diisi sendiri oleh pengirim.
    """
    def parse(value):
        try:
            ip = ipaddress.ip_address((value or "").strip())
        except ValueError:
            return None
        return getattr(ip, "ipv4_mapped", None) or ip

    remote = parse(request.META.get("REMOTE_ADDR"))
    if remote is not None and remote.is_loopback:
        remote = parse(request.META.get("HTTP_X_REAL_IP")) or remote
    return str(remote) if remote is not None else None


def describe_device(user_agent, model="", platform_version=""):
    """(browser, perangkat) yang mudah dibaca, mis. ("Chrome 143", "HP Android · SM-A546E")."""
    ua = user_agent or ""
    browser = next((f"{name} {m.group(1)}" for rx, name in BROWSERS if (m := re.search(rx, ua))),
                   "Browser lain" if ua else "Tidak diketahui")
    model = re.sub(r"[^\w .()+-]", "", (model or "").strip().strip('"'))[:40].strip()
    major = re.match(r'"?(\d+)', platform_version or "")
    major = int(major.group(1)) if major else None
    if "iPhone" in ua:
        device = "iPhone"
    elif "iPad" in ua:
        device = "iPad"
    elif "Android" in ua:
        device = "HP Android" if "Mobile" in ua else "Tablet Android"
        if not model:
            m = re.search(r"Android [\d.]+; ([^;)]+?)(?: Build/[^;)]*)?[;)]", ua)
            model = m.group(1).strip()[:40] if m else ""
        # "K" = model disamarkan Chrome; Firefox menulis "Mobile"/"Tablet" di posisi model.
        if model and model not in ("K", "Mobile", "Tablet"):
            device += f" · {model}"
    elif "Windows" in ua:
        device = "Komputer Windows"
        if major:
            device += " 11" if major >= 13 else " 10"
    elif "CrOS" in ua:
        device = "Chromebook"
    elif "Macintosh" in ua:
        device = "Mac"
    elif "Linux" in ua:
        device = "Komputer Linux"
    else:
        device = "Tidak diketahui"
    return browser, device


def _device_id(request):
    value = request.get_signed_cookie(DEVICE_COOKIE, default="", max_age=DEVICE_COOKIE_AGE)
    return value if DEVICE_RE.match(value) else ""


def _safe(func):
    """Gagal mencatat log tidak boleh menggagalkan login."""
    @wraps(func)
    def wrapped(*args, **kwargs):
        try:
            with transaction.atomic():
                return func(*args, **kwargs)
        except Exception:
            log.exception("Log aktivitas gagal dicatat")
            return None
    return wrapped


def _fields(request):
    if request is None:
        return {}
    ua = request.META.get("HTTP_USER_AGENT", "")
    browser, device = describe_device(ua, request.META.get("HTTP_SEC_CH_UA_MODEL", ""),
                                      request.META.get("HTTP_SEC_CH_UA_PLATFORM_VERSION", ""))
    return {"ip": client_ip(request), "user_agent": ua[:300], "browser": browser, "device": device,
            "device_id": _device_id(request)}


@_safe
def record(kind, request, user=None, **extra):
    return UserActivity.objects.create(
        kind=kind, user=user, username=user.get_username() if user else "", **{**_fields(request), **extra})


@_safe
def record_failed(request, username, kind="failed"):
    """
    Login gagal. Username yang tidak terdaftar tidak disimpan, karena orang kadang
    mengetik password di kolom username.
    """
    user = get_user_model().objects.filter(username__iexact=(username or "").strip()).order_by("pk").first()
    fields = _fields(request)
    now = timezone.now()
    same = UserActivity.objects.filter(
        kind=kind, user=user, ip=fields.get("ip"), user_agent=fields.get("user_agent", ""),
        at__gte=now - FAILED_MERGE).first()
    if same:
        UserActivity.objects.filter(pk=same.pk).update(count=F("count") + 1, at=now)
        return
    UserActivity.objects.create(kind=kind, user=user, username=user.get_username() if user else "", **fields)


@receiver(user_logged_in, dispatch_uid="cms_activity_login")
def on_login(sender, request, user, **kwargs):
    @_safe
    def save():
        fields = _fields(request)
        device_id = fields.get("device_id") or secrets.token_hex(16)
        before = UserActivity.objects.filter(user=user, kind="login")
        # Login pertama sejak fitur ini ada menjadi patokan, bukan peringatan.
        new = before.exists() and not before.filter(device_id=device_id).exists()
        UserActivity.objects.create(kind="login", user=user, username=user.get_username(),
                                    **{**fields, "device_id": device_id, "new_device": new})
        if request is not None:
            request._cms_device_id = device_id
        # Data lama dihapus di sini supaya tidak perlu jadwal tersendiri.
        UserActivity.objects.filter(at__lt=timezone.now() - timedelta(days=settings.ACTIVITY_LOG_DAYS)).delete()
    save()


@receiver(user_logged_out, dispatch_uid="cms_activity_logout")
def on_logout(sender, request, user, **kwargs):
    if user is not None:
        record("logout", request, user)


@receiver(user_login_failed, dispatch_uid="cms_activity_failed")
def on_failed(sender, credentials, request=None, **kwargs):
    record_failed(request, credentials.get(get_user_model().USERNAME_FIELD) or credentials.get("username"))


class DeviceCookieMiddleware:
    """Tanam kode perangkat setelah login berhasil, dan minta info perangkat di halaman login."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        device_id = getattr(request, "_cms_device_id", None)
        if device_id:
            response.set_signed_cookie(DEVICE_COOKIE, device_id, max_age=DEVICE_COOKIE_AGE, httponly=True,
                                       samesite="Lax", secure=settings.SESSION_COOKIE_SECURE)
        if not request.user.is_authenticated:
            response.headers["Accept-CH"] = ACCEPT_CH
        return response
