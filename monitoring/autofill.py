"""
Isi otomatis data kamera untuk NVR baru dan NVR yang offline sejak website dibuat.

Site "data belum lengkap" = site aktif dengan alamat publik yang belum dipantau per kanal
atau belum pernah terbaca kanalnya. Tiap 5 menit (bersama cek_kanal):

1. Site yang offline ditandai "menunggu". Begitu terlihat online, data kamera langsung diambil
   lewat akun monitor (baca-saja): kanal, status tiap kamera, SN kamera, SN dan model NVR.
2. Gagal karena NVR belum stabil -> dicoba lagi 5, 10, 15, 30, 45 menit kemudian (sekitar 1 jam 45 menit).
3. Login akun monitor ditolak (biasanya akun belum dibuat di NVR itu) -> tidak dicoba berulang
   (supaya IP server tidak dikunci NVR), hanya sekali tiap 12 jam. Admin bisa membuat akunnya
   dari detail site atau lewat: sudo outlet23-akun-monitor --router N.
4. Setiap kejadian dicatat di Audit log site.

Foto kamera tidak disimpan: foto diambil langsung dari NVR saat halaman kamera dibuka,
jadi otomatis muncul begitu data kanal terisi.
"""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from . import channels
from .models import CHANNEL_CHOICES, CameraFill, ChannelStatus, Site

RETRY_MINUTES = (5, 10, 15, 30, 45)
NEED_ACCOUNT_RETRY = timedelta(hours=12)

# Model NVR Hikvision: DS-7608NI-K2 -> 8 kanal, DS-7732NI -> 32, DS-7104NI -> 4, DS-9616NI -> 16.
_MODEL_CH = re.compile(r"^I?DS-[79]\d(\d{2})", re.I)


def capacity_from_model(model):
    m = _MODEL_CH.match((model or "").strip())
    if not m:
        return None
    n = int(m.group(1))
    return n if n in dict(CHANNEL_CHOICES) else None


def incomplete_sites(qs=None):
    """Site aktif dengan alamat publik yang data kameranya belum ada."""
    qs = qs if qs is not None else Site.objects.all()
    has_rows = Exists(ChannelStatus.objects.filter(site=OuterRef("pk")))
    return (qs.filter(is_active=True, closed_on__isnull=True).exclude(probe_target="")
            .annotate(_has_rows=has_rows).filter(Q(channel_check=False) | Q(_has_rows=False))
            .exclude(camera_fill__opted_out=True))


def is_incomplete(site):
    return incomplete_sites(Site.objects.filter(pk=site.pk)).exists()


def _fill_for(site):
    try:
        return site.camera_fill
    except CameraFill.DoesNotExist:
        return CameraFill(site=site)


def state_text(fill, site=None):
    """Kalimat singkat untuk dashboard dan detail site."""
    if fill is None or fill.pk is None:
        return "Diambil otomatis dalam 5 menit saat NVR online."
    nxt = timezone.localtime(fill.next_try_at).strftime("%H.%M") if fill.next_try_at else ""
    if fill.state == CameraFill.WAITING:
        return "Menunggu NVR online. Data kamera diambil otomatis begitu NVR merespons."
    if fill.state == CameraFill.TRYING:
        if not fill.attempts:
            return "Sedang diambil otomatis."
        return (f"Percobaan ke-{fill.attempts} gagal: {fill.last_error}. "
                f"Dicoba lagi sekitar {nxt} WIB." if nxt else f"Percobaan ke-{fill.attempts} gagal: {fill.last_error}.")
    if fill.state == CameraFill.NEED_ACCOUNT:
        router = f" --router {site.router_number}" if site else ""
        return ("Login akun monitor ditolak NVR ini, kemungkinan akunnya belum dibuat. "
                f"Admin bisa membuatnya di bawah, atau lewat konsol: sudo outlet23-akun-monitor{router}.")
    if fill.state == CameraFill.FAILED:
        return f"Gagal setelah {fill.attempts} kali percobaan: {fill.last_error}."
    return ""


def short_state(fill):
    if fill is None or fill.pk is None or fill.state == CameraFill.WAITING:
        return "menunggu diambil"
    return {
        CameraFill.TRYING: "sedang diambil",
        CameraFill.NEED_ACCOUNT: "perlu akun monitor",
        CameraFill.FAILED: "gagal diambil",
    }.get(fill.state, "menunggu diambil")


def apply_result(site, fill, res, now=None, user=None, how="otomatis"):
    """Simpan hasil baca NVR untuk site yang sedang diisi. Mengembalikan fill."""
    from .services import record_audit

    now = now or timezone.now()
    fill.attempts += 1
    fill.last_try_at = now
    if res.ok:
        if not site.channel_check:
            site.channel_check = True
            site.save(update_fields=["channel_check", "updated_at"])
        channels.save_result(site, res, now)
        extra = []
        cap = capacity_from_model(res.model)
        if site.channel_capacity is None and cap:
            site.channel_capacity = cap
            site.save(update_fields=["channel_capacity", "updated_at"])
            extra.append(f"kapasitas {cap} kanal dari model {res.model}")
        up = sum(1 for c in res.channels if c.online)
        fill.state, fill.done_at, fill.next_try_at, fill.last_error = CameraFill.DONE, now, None, ""
        fill.save()
        record_audit(user, "camera_fill", site,
                     f"Data kamera {site} terisi {how}: {up}/{len(res.channels)} kamera aktif"
                     + (f", {', '.join(extra)}" if extra else ""),
                     {"channels": len(res.channels), "online": up, "attempt": fill.attempts,
                      "nvr_model": res.model, "capacity": site.channel_capacity})
        return fill

    fill.last_error = (res.error or "gagal")[:200]
    if res.auth_rejected:
        channels.save_result(site, res, now)  # jeda login bersama cek kanal dan foto
        first = fill.state != CameraFill.NEED_ACCOUNT
        fill.state, fill.next_try_at = CameraFill.NEED_ACCOUNT, now + NEED_ACCOUNT_RETRY
        fill.save()
        if first:
            record_audit(user, "camera_fill", site,
                         f"Data kamera {site} belum bisa diambil: login akun monitor ditolak NVR "
                         "(kemungkinan akun monitor belum dibuat di NVR ini)",
                         {"attempt": fill.attempts, "error": fill.last_error})
        return fill
    if user is not None:
        # Percobaan manual: jadwal otomatis yang sedang berjalan tetap dipakai.
        if fill.state != CameraFill.TRYING:
            fill.state, fill.next_try_at = CameraFill.FAILED, None
        fill.save()
        return fill
    if fill.attempts > len(RETRY_MINUTES):
        fill.state, fill.next_try_at = CameraFill.FAILED, None
        fill.save()
        record_audit(None, "camera_fill", site,
                     f"Data kamera {site} gagal diambil otomatis setelah {fill.attempts} kali: {fill.last_error}",
                     {"attempt": fill.attempts, "error": fill.last_error})
        return fill
    fill.state = CameraFill.TRYING
    fill.next_try_at = now + timedelta(minutes=RETRY_MINUTES[fill.attempts - 1])
    fill.save()
    return fill


def _start(site, fill, now, first_seen):
    from .services import record_audit

    fill.state, fill.attempts, fill.online_at = CameraFill.TRYING, 0, now
    fill.next_try_at, fill.last_error, fill.done_at = now, "", None
    fill.save()
    text = (f"NVR {site} terlihat online, data kamera masih kosong: diambil otomatis"
            if first_seen else f"NVR {site} online kembali, data kamera masih kosong: diambil otomatis")
    record_audit(None, "camera_fill", site, text, {"event": "online"})


def run(creds, now=None, poll=None, statuses=None, force=False, workers=8):
    """Satu putaran isi otomatis. Mengembalikan [(site, fill)] untuk site yang dicoba.

    statuses: {site.pk: status} (untuk uji); default dibaca dari sumber status dashboard.
    force: coba semua site belum lengkap yang online sekarang juga, abaikan jadwal.
    """
    from . import status as st
    from .services import monitored_sites

    now = now or timezone.now()
    poll = poll or channels.poll_nvr
    # Site yang sudah dipantau per kanal dibaca ulang oleh cek_kanal sendiri tiap 5 menit.
    sites = list(incomplete_sites().filter(channel_check=False).select_related("camera_fill", "channel_poll"))
    if not sites:
        return []
    if statuses is None:
        snap = st.get_snapshot(monitored_sites(), use_cache=False)
        if not snap.reachable:
            return []
        statuses = {pk: s.status for pk, s in snap.statuses.items()}

    due = []
    for site in sites:
        fill = _fill_for(site)
        state = statuses.get(site.pk)
        if state == st.OFFLINE:
            if fill.pk is None or fill.state != CameraFill.WAITING:
                fill.state, fill.attempts, fill.next_try_at, fill.online_at = CameraFill.WAITING, 0, None, None
                fill.save()
            continue
        if state != st.ONLINE:
            continue  # belum terverifikasi: tunggu hasil probe berikutnya
        p = getattr(site, "channel_poll", None)
        if p and p.retry_after and p.retry_after > now and not force:
            continue  # jeda setelah login ditolak
        if fill.pk is None or fill.state == CameraFill.WAITING:
            _start(site, fill, now, first_seen=fill.pk is None)
        if force or (fill.state in (CameraFill.TRYING, CameraFill.NEED_ACCOUNT)
                     and fill.next_try_at and fill.next_try_at <= now):
            due.append((site, fill))

    if not due:
        return []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(due)))) as ex:
        results = list(ex.map(lambda sf: poll(sf[0].probe_target, creds), due))
    out = []
    for (site, fill), res in zip(due, results):
        out.append((site, apply_result(site, fill, res, now)))
    return out


def fill_now(site, creds, user, poll=None, now=None):
    """Tombol "Ambil data sekarang" (admin). Mengembalikan (fill, res)."""
    poll = poll or channels.poll_nvr
    now = now or timezone.now()
    fill = _fill_for(site)
    if fill.pk is None:
        fill.online_at = now
    res = poll(site.probe_target, creds)
    return apply_result(site, fill, res, now, user=user, how="lewat tombol Ambil data sekarang"), res


def setup_and_fill(site, admin_creds, creds, user, setup=None, now=None):
    """Buat akun monitor di NVR site ini memakai password admin (tidak disimpan), lalu isi datanya."""
    from . import nvr_admin
    from .services import record_audit

    setup = setup or nvr_admin.setup_monitor
    now = now or timezone.now()
    res = setup(site.probe_target, admin_creds, creds)
    fill = _fill_for(site)
    if res.ok or res.created:
        record_audit(user, "monitor", site, f"Akun monitor disiapkan lewat website untuk {site}: {res.message}",
                     {"created": res.created, "live_view": res.live_view})
    if res.ok and res.poll is not None:
        if fill.pk is None:
            fill.online_at = now
        fill = apply_result(site, fill, res.poll, now, user=user, how="setelah akun monitor dibuat")
    return fill, res


def set_opt_out(site, off):
    """Dipanggil saat admin menyalakan/mematikan "Pantau kamera per kanal" sendiri."""
    fill = _fill_for(site)
    if fill.pk is None and not off:
        return
    fill.opted_out = off
    fill.save()
