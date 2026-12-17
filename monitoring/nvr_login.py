"""
Login ulang NVR saat status kamera "gagal baca" karena login akun monitor ditolak.

Kejadian umum: NVR baru dipasang (ganti NVR), akun monitor belum ada di NVR itu.
Admin mengisi username dan password NVR (mis. admin) di website:

1. Akun itu dipakai untuk membuat akun monitor di NVR (alur yang sama dengan nvr_admin.setup_monitor),
   lalu kanal langsung dibaca ulang dengan akun monitor. Password tidak disimpan.
2. Kalau akun monitor gagal dibuat tetapi login akun itu berhasil membaca kanal, Admin boleh memilih
   memakai akun itu SEMENTARA untuk site ini saja. Password disimpan terenkripsi (Fernet, kunci
   diturunkan dari DJANGO_SECRET_KEY), tidak pernah ditampilkan, dan tidak masuk log maupun audit.
3. Selama akun sementara dipakai, akun monitor dicoba lagi tiap MONITOR_RECHECK. Begitu akun monitor
   bisa login, akun sementara dihapus otomatis dan dicatat di Audit log.

Setiap login hanya dicoba satu kali (OneShotDigest), dan login ulang yang ditolak dibatasi
MAX_REJECTS kali per REJECT_WINDOW per site, supaya NVR tidak mengunci IP server.
"""

import base64
import hashlib
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from . import channels

MONITOR_RECHECK = timedelta(hours=6)
REJECT_WINDOW = timedelta(minutes=30)
MAX_REJECTS = 3
TEMP, MONITOR = "temp", "monitor"


# --- Enkripsi password akun sementara ---------------------------------------------

def _fernet():
    from cryptography.fernet import Fernet

    digest = hashlib.sha256(b"outlet23-nvr-temp-login:" + settings.SECRET_KEY.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(password):
    return _fernet().encrypt(password.encode("utf-8")).decode("ascii")


def decrypt(token):
    """Password asli, atau None kalau tidak bisa dibuka (mis. DJANGO_SECRET_KEY diganti)."""
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


# --- Akun sementara ---------------------------------------------------------------

def active(site):
    from .models import NvrTempLogin

    return NvrTempLogin.objects.filter(site=site).first()


def creds_for(site, monitor_creds):
    """Akun yang dipakai untuk site ini: akun sementara kalau ada (dan bisa dibuka), selain itu akun monitor."""
    temp = active(site)
    if temp is not None:
        pw = decrypt(temp.password_enc)
        if pw is not None:
            return (temp.username, pw)
    return monitor_creds


def save_temp(site, user, username, password, now=None):
    from .models import NvrTempLogin

    now = now or timezone.now()
    NvrTempLogin.objects.update_or_create(site=site, defaults={
        "username": username, "password_enc": encrypt(password), "created_by": user if user and user.is_authenticated else None,
        "created_at": now, "last_ok_at": now, "monitor_checked_at": now,
    })


def clear(site, user, why):
    """Hapus akun sementara site ini (kembali ke akun monitor). Mengembalikan True kalau ada yang dihapus."""
    from .models import NvrTempLogin
    from .services import record_audit

    temp = NvrTempLogin.objects.filter(site=site).first()
    if temp is None:
        return False
    temp.delete()
    record_audit(user, "nvr_login", site, f"Akun sementara {temp.username} untuk {site} dihapus: {why}",
                 {"temp_user": temp.username, "event": "temp_cleared"})
    return True


# --- Dipakai cek kanal dan isi otomatis (tiap 5 menit) -----------------------------

def plan(site, monitor_creds, now=None):
    """Urutan akun yang dicoba untuk satu site: [(jenis, creds)]. Dibuat di thread utama (akses database)."""
    now = now or timezone.now()
    temp = active(site)
    if temp is None:
        return [(MONITOR, monitor_creds)]
    out = []
    if monitor_creds and (temp.monitor_checked_at is None or now - temp.monitor_checked_at >= MONITOR_RECHECK):
        out.append((MONITOR, monitor_creds))
    pw = decrypt(temp.password_enc)
    if pw is not None:
        out.append((TEMP, (temp.username, pw)))
    return out or [(MONITOR, monitor_creds)]


def poll_plan(address, steps, poll, **kw):
    """Jalankan rencana login (aman di thread, tanpa database). Mengembalikan (jenis, hasil, jenis yang dicoba)."""
    tried = []
    res = None
    for i, (kind, creds) in enumerate(steps):
        tried.append(kind)
        res = poll(address, creds, **kw)
        # Akun monitor ditolak -> lanjut ke akun sementara; selain itu (berhasil / NVR tidak terjangkau) berhenti.
        if res.ok or not res.auth_rejected or i == len(steps) - 1:
            return kind, res, tried
    return steps[-1][0], res, tried


def settle(site, kind, res, tried, now=None):
    """Catat hasil pemakaian akun sementara. Dipanggil di thread utama sebelum save_result."""
    from .models import NvrTempLogin

    now = now or timezone.now()
    temp = NvrTempLogin.objects.filter(site=site).first()
    if temp is None:
        return res
    if kind == MONITOR and res.ok:
        clear(site, None, "akun monitor sudah bisa login lagi, kembali memakai akun monitor")
        return res
    fields = {}
    if MONITOR in tried:
        fields["monitor_checked_at"] = now
    if kind == TEMP:
        if res.ok:
            fields["last_ok_at"] = now
        elif res.auth_rejected:
            res.error = f"Login akun sementara {temp.username} ditolak NVR"
    if fields:
        NvrTempLogin.objects.filter(pk=temp.pk).update(**fields)
    return res


def poll_site(site, monitor_creds, poll=None, now=None, **kw):
    """plan + poll_plan + settle untuk satu site (tanpa thread)."""
    poll = poll or channels.poll_nvr
    kind, res, tried = poll_plan(site.probe_target, plan(site, monitor_creds, now), poll, **kw)
    return settle(site, kind, res, tried, now)


# --- Form "Login ulang NVR" (Admin) -----------------------------------------------

@dataclass
class Outcome:
    ok: bool
    message: str
    temp: bool = False          # sekarang memakai akun sementara
    offer_temp: bool = False    # akun monitor gagal dibuat; akun sementara bisa dipilih
    sn_note: str = ""
    blocked: bool = False       # terlalu banyak login ditolak


def recent_rejects(site, now=None):
    from .models import AuditLog

    now = now or timezone.now()
    return AuditLog.objects.filter(site=site, action="nvr_login", at__gte=now - REJECT_WINDOW,
                                   changes__event="rejected").count()


def sn_note(site, res):
    """Kalimat peringatan kalau SN NVR yang terbaca berbeda dengan SN di CMS."""
    if not res or not res.serial:
        return ""
    site.refresh_from_db(fields=["nvr_sn"])
    if channels.same_nvr(site.nvr_sn, res.serial):
        return ""
    short = channels.short_serial(res.serial) or res.serial
    return (f"SN NVR yang terbaca ({short}) berbeda dengan SN di CMS ({site.nvr_sn or 'kosong'}). "
            "Kalau NVR memang diganti, catat lewat tombol Ganti NVR. Kalau tidak dicatat, pergantian dicatat "
            "otomatis setelah SN yang sama terbaca lagi di pengecekan berikutnya.")


def _apply(site, res, user, how, now):
    from . import autofill

    if autofill.is_incomplete(site):
        fill = autofill._fill_for(site)
        if fill.pk is None:
            fill.online_at = now
        autofill.apply_result(site, fill, res, now, user=user, how=how)
    else:
        channels.save_result(site, res, now)


def fix_codec(site, user, username, password, fix=None, kind="sub", how="Login ulang NVR"):
    """Ubah codec satu jenis stream selagi akun admin tersedia. Gagal di sini tidak menggagalkan login ulang.

    kind "sub": sub-stream ke H.264 (live video di browser butuh H.264; NVR baru biasanya masih H.265/H.264+).
    kind "main": main-stream ke H.265+ supaya rekaman di hard disk NVR bertahan lebih lama.
    """
    from . import nvr_codec
    from .services import record_audit

    fix = fix or (nvr_codec.fix_mainstreams if kind == nvr_codec.MAIN else nvr_codec.fix_substreams)
    name = "Main-stream" if kind == nvr_codec.MAIN else "Sub-stream"
    try:
        res = fix(site.probe_target, (username, password), apply=True)
    except Exception as e:  # jaringan putus, XML aneh: login ulang tetap dianggap berhasil
        return f"{name.lower()} belum diubah ({type(e).__name__})"
    text = nvr_codec.summary(res, kind)
    changed = [f"R{site.router_number}/{r.stream}" for r in res.rows if r.changed]
    if changed:
        target = nvr_codec.TARGETS[kind][3]
        record_audit(user, "stream_codec", site, f"{name} {site} diubah ke {target} lewat {how} ({username})"[:255],
                     {"streams": changed, "stream": kind})
    if res.admin_rejected:
        record_audit(user, "nvr_login", site, f"Atur codec NVR {site} ditolak: username atau password {username} salah",
                     {"event": "rejected", "login_user": username})
    return text


def set_codecs(site, user, username, password, main=True, sub=True, fix_main=None, fix_sub=None, now=None):
    """Form "Atur codec NVR" (Admin): main-stream ke H.265+ dan/atau sub-stream ke H.264.

    Password hanya dipakai di memori. Login ditolak dibatasi sama seperti Login ulang NVR.
    """
    from . import nvr_codec

    now = now or timezone.now()
    if recent_rejects(site, now) >= MAX_REJECTS:
        return Outcome(False, f"Login ke NVR ini sudah {MAX_REJECTS} kali ditolak dalam 30 menit terakhir. "
                              "Tunggu dulu supaya NVR tidak mengunci IP server, lalu periksa lagi username dan password.",
                       blocked=True)
    parts = []
    before = recent_rejects(site, now)
    if main:
        parts.append(fix_codec(site, user, username, password, fix_main, nvr_codec.MAIN, "Atur codec NVR"))
    # Main-stream sudah ditolak login: jangan coba lagi untuk sub-stream (satu kali coba saja).
    if sub and recent_rejects(site, now) == before:
        parts.append(fix_codec(site, user, username, password, fix_sub, nvr_codec.SUB, "Atur codec NVR"))
    if recent_rejects(site, now) > before:
        return Outcome(False, f"Username atau password {username} ditolak NVR. Periksa lagi (login dicoba satu kali saja).")
    text = "; ".join(parts)
    ok = not any("belum diubah" in p or "gagal diubah" in p for p in parts)
    return Outcome(ok, text[:1].upper() + text[1:] + ".")


def relogin(site, user, username, password, monitor_creds, allow_temp=False, setup=None, poll=None, now=None,
            codec=None, main_h265=False, codec_main=None):
    """Login ulang NVR site ini. Password hanya dipakai di memori, kecuali akun sementara dipilih."""
    from . import nvr_admin
    from .services import record_audit

    setup = setup or nvr_admin.setup_monitor
    poll = poll or channels.poll_nvr
    now = now or timezone.now()

    if recent_rejects(site, now) >= MAX_REJECTS:
        return Outcome(False, f"Login ke NVR ini sudah {MAX_REJECTS} kali ditolak dalam 30 menit terakhir. "
                              "Tunggu dulu supaya NVR tidak mengunci IP server, lalu periksa lagi username dan password.",
                       blocked=True)

    res = setup(site.probe_target, (username, password), monitor_creds)
    if res.ok and res.poll is not None:
        record_audit(user, "monitor", site, f"Akun monitor disiapkan lewat Login ulang NVR ({username}) untuk {site}: {res.message}",
                     {"created": res.created, "live_view": res.live_view, "login_user": username})
        clear(site, user, "akun monitor sudah dibuat dan bisa login")
        _apply(site, res.poll, user, f"lewat Login ulang NVR ({username})", now)
        codec_text = fix_codec(site, user, username, password, codec)
        if main_h265:
            codec_text += ". Rekaman: " + fix_codec(site, user, username, password, codec_main, "main")
        return Outcome(True, f"Akun monitor siap ({res.message}). Kamera sudah dibaca ulang. Live video: {codec_text}.",
                       sn_note=sn_note(site, res.poll))

    if res.admin_rejected:
        record_audit(user, "nvr_login", site, f"Login ulang NVR {site} ditolak: username atau password {username} salah",
                     {"event": "rejected", "login_user": username})
        return Outcome(False, f"Username atau password {username} ditolak NVR. Periksa lagi (login dicoba satu kali saja).")
    if res.message.startswith("NVR tidak bisa dihubungi"):
        return Outcome(False, res.message)

    why = res.message
    if res.created:
        record_audit(user, "monitor", site, f"Akun monitor dibuat lewat Login ulang NVR ({username}) untuk {site}: {why}",
                     {"created": True, "live_view": res.live_view, "login_user": username})
    if not allow_temp:
        return Outcome(False, f"Akun monitor belum bisa disiapkan: {why}. Kalau perlu, centang "
                              "\"Pakai akun ini sementara\" lalu kirim lagi.", offer_temp=True)

    p = poll(site.probe_target, (username, password))
    if not p.ok:
        if p.auth_rejected:
            record_audit(user, "nvr_login", site, f"Login ulang NVR {site} ditolak: akun {username} tidak bisa membaca kanal",
                         {"event": "rejected", "login_user": username})
        return Outcome(False, f"Akun monitor belum bisa disiapkan ({why}), dan akun {username} juga gagal membaca kanal: {p.error}.")
    save_temp(site, user, username, password, now)
    record_audit(user, "nvr_login", site,
                 f"{site} sementara dibaca memakai akun {username} (akun monitor gagal disiapkan: {why})"[:255],
                 {"event": "temp_saved", "login_user": username})
    _apply(site, p, user, f"memakai akun sementara {username}", now)
    return Outcome(True, f"Akun monitor belum bisa disiapkan ({why}). Kamera dibaca memakai akun sementara {username}; "
                         "otomatis kembali ke akun monitor begitu akun itu bisa login.", temp=True, sn_note=sn_note(site, p))
