"""
Membedakan site yang offline dengan site yang belum terpasang.

Dari sisi jaringan keduanya sama: web NVR tidak merespons. Petunjuk yang dipakai:

* Pernah online   site pernah terlihat online sejak dipantau (``Site.first_online_at``).
                  Jika sekarang tidak merespons, statusnya Offline biasa.
* Belum terpasang belum pernah online sejak dipantau dan SN NVR kosong, atau ditandai
                  Admin di Edit site. Tanda manual hilang sendiri saat NVR online pertama kali.
* Perlu dicek     belum pernah online sejak dipantau tetapi SN NVR sudah diisi
                  (mungkin belum dipasang, mungkin alamat/port salah).

Belum terpasang dan Perlu dicek tidak dihitung sebagai gangguan Offline.
Admin bisa memilih "Sudah terpasang" agar site yang belum pernah online tetap dihitung Offline.
"""

from django.db.models import Q

from . import status as st
from .models import Site

NOT_INSTALLED = "not_installed"
NEEDS_CHECK = "needs_check"

LABELS = {NOT_INSTALLED: "Belum terpasang", NEEDS_CHECK: "Perlu dicek"}


def classify(site, raw):
    """Status pemasangan untuk site aktif yang tidak online: (status, keterangan) atau None."""
    if raw == st.ONLINE:
        return None
    if site.install_state == Site.INSTALL_NOT:
        return NOT_INSTALLED, "Ditandai Admin: outlet belum dipasang"
    if site.install_state == Site.INSTALL_YES or site.first_online_at is not None:
        return None
    if not site.nvr_sn and raw in (st.OFFLINE, st.UNKNOWN):
        return NOT_INSTALLED, "Belum pernah online sejak dipantau · SN NVR kosong"
    if raw == st.OFFLINE:
        return NEEDS_CHECK, "Belum pernah online sejak dipantau, padahal SN NVR sudah ada"
    return None


def never_online_sites(qs=None):
    """Site aktif yang sampai sekarang dianggap Belum terpasang / Perlu dicek menurut data tersimpan.

    Selain first_online_at, kejadian offline yang pulih atau yang awalnya diketahui juga
    dianggap bukti NVR pernah online.
    """
    from django.db.models import Exists, OuterRef

    from .models import OfflineEvent

    qs = qs if qs is not None else Site.objects.filter(closed_on__isnull=True, is_active=True)
    evidence = Exists(OfflineEvent.objects.filter(site=OuterRef("pk")).filter(
        Q(start_unknown=False) | Q(ended_at__isnull=False)))
    return qs.annotate(_was_up=evidence).filter(Q(install_state=Site.INSTALL_NOT) | (
        Q(first_online_at__isnull=True, _was_up=False) & ~Q(install_state=Site.INSTALL_YES)))


def mark_online(sites, seen, now=None):
    """Catat site yang terlihat online.

    seen: {site.pk: waktu terlihat online}. Mengisi first_online_at yang masih kosong dan
    menghapus tanda manual "Belum terpasang" (dicatat di Audit log). Objek site di ``sites``
    ikut diperbarui supaya status yang dihitung setelahnya langsung benar.
    """
    from .services import record_audit

    cleared = []
    for site in sites:
        when = seen.get(site.pk)
        if when is None:
            continue
        fields = []
        if site.first_online_at is None or when < site.first_online_at:
            site.first_online_at = when
            fields.append("first_online_at")
        if site.install_state == Site.INSTALL_NOT:
            site.install_state = Site.INSTALL_AUTO
            fields.append("install_state")
        if not fields:
            continue
        # updated_at sengaja tidak ikut: ini bukan perubahan data oleh pengguna.
        Site.objects.filter(pk=site.pk).update(**{f: getattr(site, f) for f in fields})
        if "install_state" in fields:
            cleared.append(site)
            record_audit(None, "update", site,
                         f"NVR {site} online pertama kali: tanda Belum terpasang dihapus otomatis",
                         {"install_state": [Site.INSTALL_NOT, Site.INSTALL_AUTO]})
    return cleared


def mark_from_statuses(sites, statuses, now):
    """mark_online dari {pk: status} hasil snapshot (status mentah, bukan status dashboard)."""
    seen = {pk: now for pk, s in statuses.items() if s == st.ONLINE}
    return mark_online(sites, seen, now)
