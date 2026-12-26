from datetime import date, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q, Sum
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import dateformat, timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from . import autofill, backup, channels, hikconnect, kamera_terakhir, nvr_login, rekaman, smart
from . import history as hist
from . import quality
from . import reports
from . import status as st
from .accounts import LOCK_MINUTES, temp_password
from .forms import CloseSiteForm, MaintenanceForm, NvrSwapForm, OperatorSiteForm, ReasonAddForm, SiteForm, UserAddForm
from .models import REVIEW_DAY_CHOICES, AuditLog, ChannelPoll, HddSmart, HddTest, NvrRecord, OfflineReason, RecordingStatus, Site, UserActivity, UserSecurity
from .networks import approved_networks
from .roles import (ADMIN, RANK, ROLES, admin_required, is_admin, operator_required, role_of, set_role,
                    viewer_required)
from .services import (close_site, dashboard_payload, inventory_findings, monitored_sites, note_history,
                       record_audit, record_maintenance, remove_offline_note, restore_site, save_offline_note, site_checks, swap_nvr,
                       target_findings)

User = get_user_model()


@viewer_required
def dashboard(request):
    return render(request, "monitoring/dashboard.html", {"nav": "dashboard"})


@viewer_required
def wall(request):
    return render(request, "monitoring/wall.html")


@never_cache
@viewer_required
def status_api(request):
    return JsonResponse(dashboard_payload(user=request.user))


@require_POST
@viewer_required
def theme_api(request):
    """Simpan pilihan mode terang/gelap untuk akun ini."""
    theme = request.POST.get("theme", "")
    if theme not in ("", "light", "dark"):
        return JsonResponse({"ok": False}, status=400)
    sec = UserSecurity.for_user(request.user)
    sec.theme = theme
    sec.save(update_fields=["theme"])
    return JsonResponse({"ok": True, "theme": theme})


# --- Catatan offline (Operator, Admin) -----------------------------------------


@never_cache
@operator_required
def offline_note_api(request, pk):
    site = get_object_or_404(Site, pk=pk)
    if request.method == "POST":
        reason = OfflineReason.objects.filter(code=request.POST.get("reason", "")).first()
        try:
            review_on = date.fromisoformat(request.POST.get("review_on", ""))
        except ValueError:
            review_on = None
        with transaction.atomic():
            note, error = save_offline_note(site, request.user, reason, request.POST.get("note", ""), review_on)
        if error:
            return JsonResponse({"ok": False, "error": error}, status=400)
    return JsonResponse({"ok": True, "site": site.pk, "history": note_history(site)})


@require_POST
@operator_required
def offline_note_remove(request, pk):
    site = get_object_or_404(Site, pk=pk)
    with transaction.atomic():
        removed = remove_offline_note(site, request.user)
    return JsonResponse({"ok": removed, "history": note_history(site)}, status=200 if removed else 404)


# --- Kelola Site ------------------------------------------------------------------


@operator_required
def site_list(request):
    q = request.GET.get("q", "").strip()
    tab = "arsip" if request.GET.get("tab") == "arsip" else "aktif"
    base = Site.objects.filter(closed_on__isnull=(tab == "aktif"))
    sites = base
    if q:
        filt = (Q(name__icontains=q) | Q(nvr_sn__icontains=q) | Q(nvr_host__icontains=q)
                | Q(site_id__icontains=q) | Q(probe_target__icontains=q))
        if q.isdigit():
            filt |= Q(router_number=int(q))
        sites = sites.filter(filt)
    active = monitored_sites()
    check_only = tab == "aktif" and request.GET.get("cek") == "1"
    issues, check_summary, findings = {}, [], []
    if tab == "aktif":
        snap = st.get_snapshot(active)
        issues, check_summary = site_checks(active, snap)
        findings = inventory_findings(active) + target_findings(snap)
        sites = list(sites)
        for s in sites:
            s.issues = issues.get(s.pk, [])
            s.check_level = quality.top_level(s.issues)
        if check_only:
            sites = sorted((s for s in sites if s.issues),
                           key=lambda s: (-quality.RANK[s.check_level], s.router_number))
    archived = list(sites.select_related("closed_by")) if tab == "arsip" else []
    for s in archived:
        s.can_delete = not s.has_history()
    return render(request, "monitoring/site_list.html", {
        "nav": "sites", "tab": tab,
        "sites": sites if tab == "aktif" else archived,
        "q": q, "check_only": check_only, "check_total": len(issues), "check_summary": check_summary,
        "total": len(active),
        "archived_total": Site.objects.filter(closed_on__isnull=False).count(),
        "findings": findings,
        "audit": AuditLog.objects.select_related("user", "site")[:15],
    })


@admin_required
def platform_access(request):
    """Status Hik-Connect (Akses Platform) semua site aktif, dibaca dari NVR tiap 5 menit. Admin saja."""
    sites = monitored_sites()
    rows, counts = hikconnect.overview(sites, st.get_snapshot(sites))
    f = request.GET.get("f", "semua")
    if f not in dict(hikconnect.FILTERS):
        f = "semua"
    q = request.GET.get("q", "").strip().lower()
    if f != "semua":
        rows = [r for r in rows if r["key"] == f]
    if q:
        rows = [r for r in rows if q in r["site"].name.lower() or q in r["site"].site_id.lower()
                or q == str(r["site"].router_number) or q in (r["row"].server.lower() if r["row"] else "")]
    return render(request, "monitoring/platform_access.html", {
        "nav": "sites", "rows": rows, "counts": counts, "f": f, "q": q,
        "filters": [(k, label, counts[k]) for k, label in hikconnect.FILTERS],
    })


@operator_required
def recording_page(request):
    """Kondisi hardisk NVR dan kamera yang tidak merekam di semua site."""
    sites = monitored_sites()
    rows, counts = rekaman.overview(sites, st.get_snapshot(sites))
    f = request.GET.get("f", "semua")
    if f not in dict(rekaman.FILTERS):
        f = "semua"
    q = request.GET.get("q", "").strip().lower()
    if f != "semua":
        rows = [r for r in rows if f in r["keys"]]
    if q:
        rows = [r for r in rows if q in r["site"].name.lower() or q in r["site"].site_id.lower()
                or q == str(r["site"].router_number)]
    return render(request, "monitoring/recording.html", {
        "nav": "sites", "rows": rows, "f": f, "q": q,
        "filters": [(k, label, counts[k]) for k, label in rekaman.FILTERS],
    })


def _hdd_site(pk):
    return get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)


@operator_required
def site_hdd(request, pk):
    """Detail hardisk satu site: persentase kesehatan, data S.M.A.R.T., dan tes hardisk."""
    site = _hdd_site(pk)
    rec = RecordingStatus.objects.filter(site=site).first()
    row = HddSmart.objects.filter(site=site).first()
    has_data = bool(row and row.read_at)
    tests = list(site.hdd_tests.select_related("user")[:10])
    disk = rec.hdds[0] if rec and rec.hdds else {}
    return render(request, "monitoring/site_hdd.html", {
        "nav": "sites", "site": site, "rec": rec, "row": row, "has_data": has_data,
        "stale": has_data and timezone.now() - row.read_at > smart.FRESH_FOR,
        "enabled": smart.enabled(site),
        "health": smart.health(row, rec.hdd_state if rec else "") if has_data else None,
        "attributes": smart.attribute_rows(row) if has_data else [],
        "sectors": smart.count(row.attributes, smart.REALLOCATED) if has_data else None,
        "growth": smart.sector_growth(site, row),
        "size": rekaman.size_text(disk.get("capacity_mb")), "free": rekaman.size_text(disk.get("free_mb")),
        "tests": tests, "running": next((t for t in tests if t.status == HddTest.RUNNING), None),
        "last_test": next((t for t in tests if t.status != HddTest.RUNNING), None),
        "can_read": bool(site.probe_target and smart.hdd_id(site)),
    })


@require_POST
@operator_required
def site_hdd_refresh(request, pk):
    site = _hdd_site(pk)
    ok, text = smart.refresh(site, channels.credentials())
    (messages.success if ok else messages.error)(request, f"{site}: {text}")
    return redirect("site_hdd", pk=site.pk)


@require_POST
@admin_required
@sensitive_post_parameters("password")
def site_hdd_test(request, pk):
    """Mulai tes hardisk (Admin). Username/password admin NVR hanya dipakai sekali di memori, tidak disimpan."""
    site = _hdd_site(pk)
    username = (request.POST.get("username") or "").strip()[:32]
    password = request.POST.get("password", "")
    kind = request.POST.get("kind", "")
    if kind not in dict(HddTest.KINDS):
        ok, text = False, "Pilih jenis tes."
    elif not username or not password:
        ok, text = False, "Isi username dan password NVR."
    else:
        ok, text = smart.start_test(site, request.user, username, password, kind)
    del password
    (messages.success if ok else messages.error)(request, f"{site}: {text}")
    return redirect("site_hdd", pk=site.pk)


def _hik_url(site):
    return reverse("site_detail", args=[site.pk]) + "#hik-connect"


@require_POST
@admin_required
@never_cache
@sensitive_post_parameters("password")
def site_hik_code(request, pk):
    """Tampilkan kode verifikasi Hik-Connect yang sedang dipakai NVR (Admin).

    Dibaca langsung dari NVR, hanya ditampilkan di halaman ini, tidak disimpan. Tanpa password:
    dicoba dengan akun monitor; kalau NVR tidak memberikan kodenya, Admin diminta akun admin NVR.
    """
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)
    if not site.probe_target:
        messages.error(request, "Alamat publik site ini belum diisi.")
        return redirect(_hik_url(site))
    username = (request.POST.get("username") or "").strip()[:32]
    password = request.POST.get("password", "")
    admin = (username, password) if username and password else None
    try:
        code = hikconnect.show_code(site, request.user, admin_creds=admin, monitor_creds=channels.credentials())
    except hikconnect.CodeError as e:
        messages.error(request, f"Kode Hik-Connect {site}: {e}")
        return redirect(_hik_url(site))
    finally:
        del password, admin
    ctx = _detail_ctx(request, site)
    if code:
        ctx["hik_code"] = code
    else:
        ctx["hik_code_need_admin"] = True
    return render(request, "monitoring/site_detail.html", ctx)


@require_POST
@admin_required
@sensitive_post_parameters("password", "new_code", "new_code2")
def site_hik_code_change(request, pk):
    """Ganti kode verifikasi Hik-Connect di NVR (Admin). Password admin NVR hanya dipakai sekali."""
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)
    username = (request.POST.get("username") or "").strip()[:32]
    password = request.POST.get("password", "")
    new, again = request.POST.get("new_code", ""), request.POST.get("new_code2", "")
    try:
        if not site.probe_target:
            raise hikconnect.CodeError("alamat publik site ini belum diisi.")
        if not username or not password:
            raise hikconnect.CodeError("isi username dan password admin NVR.")
        if new != again:
            raise hikconnect.CodeError("kode baru dan ulangi kode baru tidak sama.")
        verified = hikconnect.set_code(site, request.user, (username, password), new)
    except hikconnect.CodeError as e:
        messages.error(request, f"Kode Hik-Connect {site} belum diganti: {e}")
        return redirect(_hik_url(site))
    finally:
        del password, new, again
    if verified:
        messages.success(request, f"Kode verifikasi Hik-Connect {site} sudah diganti dan terbaca ulang dari NVR. "
                                  "HP yang sudah menambahkan NVR ini akan diminta kode baru.")
    else:
        messages.warning(request, f"Kode Hik-Connect {site} sudah dikirim ke NVR, tapi tidak bisa dibaca ulang untuk "
                                  "dipastikan. Cek dengan tombol Tampilkan kode.")
    return redirect(_hik_url(site))


def _diff(form):
    changes = {}
    for name in form.changed_data:
        before = form.initial.get(name)
        after = form.cleaned_data.get(name)
        changes[name] = [str(before) if before is not None else None,
                         str(after) if after is not None else None]
    return changes


def _form_ctx(form, site, limited=False):
    networks = ", ".join(n.label() for n in approved_networks())
    return {"nav": "sites", "form": form, "site": site, "networks": networks, "limited": limited}


@admin_required
def site_create(request):
    form = SiteForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            site = form.save()
            NvrRecord.objects.create(
                site=site, sn=site.nvr_sn, channel_capacity=site.channel_capacity,
                camera_count=site.camera_count, reason="awal", recorded_by=request.user,
            )
            record_audit(request.user, "create", site, f"Tambah site {site} ({site.target})",
                         {k: v[1] for k, v in _diff(form).items()})
        messages.success(request, f"Site {site} disimpan. Statusnya Belum terverifikasi sampai pengecekan pertama selesai.")
        return redirect("site_detail", pk=site.pk)
    return render(request, "monitoring/site_form.html", _form_ctx(form, None))


@operator_required
def site_edit(request, pk):
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    limited = not is_admin(request.user)
    form_class = OperatorSiteForm if limited else SiteForm
    form = form_class(request.POST or None, instance=site)
    if request.method == "POST" and form.is_valid():
        changes = _diff(form)
        with transaction.atomic():
            site = form.save()
            if "channel_check" in form.changed_data:
                autofill.set_opt_out(site, not site.channel_check)
            if changes:
                record_audit(request.user, "update", site, f"Edit site {site}: {', '.join(changes)}", changes)
        messages.success(request, f"Perubahan {site} disimpan.")
        return redirect("site_detail", pk=site.pk)
    return render(request, "monitoring/site_form.html", _form_ctx(form, site, limited))


# Tombol kembali di detail site: ke halaman asal pengguna, bukan selalu ke Kelola Site.
# Hanya nilai dari daftar ini yang diterima, jadi tidak bisa dipakai untuk mengarahkan ke luar aplikasi.
BACK_TARGETS = {
    "dashboard": ("dashboard", "", "Dashboard", "dashboard"),
    "sites": ("site_list", "", "Kelola Site", "sites"),
    "arsip": ("site_list", "?tab=arsip", "Arsip site", "sites"),
}
BACK_SESSION_KEY = "site_back"


def _back_key(request, site):
    """Asal halaman dari ?dari=..., diingat per site di sesi agar tetap benar setelah simpan form."""
    key = request.GET.get("dari")
    if key in BACK_TARGETS:
        if request.method == "GET":
            request.session[BACK_SESSION_KEY] = {"pk": site.pk, "dari": key}
        return key
    saved = request.session.get(BACK_SESSION_KEY) or {}
    if saved.get("pk") == site.pk and saved.get("dari") in BACK_TARGETS:
        return saved["dari"]
    return "arsip" if site.is_archived else "sites"


def _back_ctx(request, site):
    key = _back_key(request, site)
    name, query, label, nav = BACK_TARGETS[key]
    return {"back_url": reverse(name) + query, "back_label": label, "nav": nav}


def _detail_ctx(request, site, swap_form=None, close_form=None, maint_form=None):
    return {
        "maint_form": maint_form or MaintenanceForm(site=site),
        **_back_ctx(request, site),
        "site": site,
        "history": site.nvr_history.select_related("recorded_by"),
        "notes": note_history(site),
        "swap_form": swap_form or NvrSwapForm(site=site),
        "close_form": close_form or CloseSiteForm(initial={"closed_on": timezone.localdate()}),
        "can_delete": not site.has_history(),
        "audit": AuditLog.objects.filter(site=site).select_related("user")[:20],
        **_channel_ctx(site),
        **_fill_ctx(site),
        **_hik_ctx(request, site),
    }


def _hik_ctx(request, site):
    """Kotak Hik-Connect di detail site (Admin saja)."""
    if not is_admin(request.user) or not site.channel_check:
        return {}
    from .models import HikConnectStatus

    return {"hik": HikConnectStatus.objects.filter(site=site).first(), "hik_events": hikconnect.site_events(site, 5)}


def _fill_ctx(site):
    """Kotak "Data kamera belum lengkap" untuk NVR baru / NVR yang lama offline."""
    if site.is_archived or not autofill.is_incomplete(site):
        return {}
    fill = autofill._fill_for(site)
    return {"fill_on": True, "fill": fill if fill.pk else None, "fill_text": autofill.state_text(fill, site),
            "fill_need_account": fill.state == fill.NEED_ACCOUNT}


def _channel_ctx(site):
    """Uji coba kamera per kanal: kotak per kanal + riwayat kamera mati."""
    if not site.channel_check:
        return {}
    rows = list(site.channels.all())
    alias = channels.aliases(site)
    last = kamera_terakhir.last_snapshots(site)
    open_events = {e.channel: e.pk for e in site.channel_events.filter(ended_at__isnull=True).order_by("started_at")}
    poll = ChannelPoll.objects.filter(site=site).first()
    # Site offline (NVR tidak bisa dihubungi): semua kanal tampil dengan gambar terakhir.
    outage = channels.open_outage(site) if poll and not poll.ok else None
    # Setelah NVR online lagi, rekaman sebelum NVR offline masih bisa diputar beberapa hari.
    past = None if outage else (site.nvr_outages.filter(ended_at__isnull=False,
                                                      started_at__gte=timezone.now() - kamera_terakhir.OUTAGE_SHOW)
                                .first())
    rec_row = RecordingStatus.objects.filter(site=site).first()
    rec = rekaman.summarize(rec_row, rows, alias)
    rec_on = bool(rec and rec["fresh"] and not outage)
    for r in rows:
        # None kalau belum pernah dicek atau datanya sudah lama.
        r.rec = rekaman.channel_view(r) if rec_on and rec["known"] else None
        r.label = alias.get(r.channel) or r.name
        r.alias = alias.get(r.channel, "")
        r.sn_label = channels.camera_short(r.camera_serial)
        # Kamera mati: gambar terakhir saat masih hidup + tombol "Putar 30 detik terakhir".
        r.nvr_down = outage is not None
        r.last_at = last.get(r.channel) if (outage or not r.online) else None
        r.event_id = open_events.get(r.channel) if not r.online and not outage else None
        r.clip_url = ""
        if outage:
            r.clip_url = reverse("site_outage_clip", args=[site.pk, outage.pk, r.channel])
        elif r.event_id:
            r.clip_url = reverse("site_channel_clip", args=[site.pk, r.event_id])
        r.past_clip_url = reverse("site_outage_clip", args=[site.pk, past.pk, r.channel]) if past and r.online else ""
    used = {r.channel for r in rows}
    empty = [n for n in range(1, (site.channel_capacity or 0) + 1) if n not in used]
    return {
        "chan_on": True,
        "chan_poll": poll,
        "nvr_outage": outage,
        "rec": rec,
        "rec_on": rec_on,
        "rec_row": rec_row,
        "rec_hdds": [{**h, "size": rekaman.size_text(h.get("capacity_mb")), "free": rekaman.size_text(h.get("free_mb")),
                      "label": dict(RecordingStatus.STATES).get(h.get("state"), "")} for h in rec_row.hdds] if rec_row else [],
        "hdd_events": site.hdd_events.all()[:5],
        "past_outage": past,
        "login_failed": channels.login_failed(poll),
        "temp_login": nvr_login.active(site),
        "sn_from_nvr": bool(poll and channels.same_nvr(site.nvr_sn, poll.nvr_serial)),
        "chan_rows": rows,
        "chan_up": sum(1 for r in rows if r.online),
        "chan_empty": empty,
        "chan_events": [_label_event(e, alias) for e in site.channel_events.all()[:15]],
        "cam_swaps": [_label_swap(x, alias) for x in site.camera_records.filter(is_swap=True)[:10]],
        "chan_names": [
            {"ch": n, "alias": alias.get(n, ""), "nvr": next((r.name for r in rows if r.channel == n), "")}
            for n in channels.channel_numbers(site)
        ],
    }


@viewer_required
def site_cameras(request, pk):
    """Halaman kamera hanya-lihat (semua peran, termasuk Viewer): foto per kanal, tanpa tombol ubah apa pun."""
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)
    ctx = {"site": site, "nav": "dashboard"}
    ctx.update(_channel_ctx(site))
    return render(request, "monitoring/site_cameras.html", ctx)


@never_cache
def live_auth(request):
    """Dipanggil nginx (auth_request) sebelum meneruskan /live/ws ke relay video.

    Hanya mengembalikan kode status: 204 boleh, 401 belum login, 403 tidak boleh.
    """
    from urllib.parse import parse_qs, urlsplit

    from . import live

    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    uri = request.META.get("HTTP_X_ORIGINAL_URI", "")
    src = (parse_qs(urlsplit(uri).query).get("src") or [""])[0]
    return HttpResponse(status=204 if live.allowed(request.user, src) else 403)


@viewer_required
@never_cache
def site_channel_snapshot(request, pk, ch):
    """Foto cuplikan satu kanal, diambil server dari NVR (akun monitor) dan diteruskan ke browser."""
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)
    if not 1 <= ch <= 64 or not site.probe_target:
        return HttpResponse(status=404)
    creds = channels.credentials()
    if creds is None:
        return HttpResponse("Akun monitor NVR belum diatur di server.", status=503, content_type="text/plain; charset=utf-8")
    try:
        # live=1: mode live lewat port web (uji coba), hanya untuk outlet live; cache 1 detik.
        is_live = request.GET.get("live") == "1" and site.live_port is not None
        creds = nvr_login.creds_for(site, creds)  # akun sementara dari Login ulang NVR, kalau ada
        data = channels.snapshot(site, ch, creds, hd=request.GET.get("hd") == "1", live=is_live)
    except channels.SnapshotError as e:
        return HttpResponse(str(e), status=e.status if e.status in (401, 403) else 502,
                            content_type="text/plain; charset=utf-8")
    if not is_live and request.GET.get("hd") != "1":
        kamera_terakhir.store_from_view(site, ch, data)  # sekalian jadi gambar terakhir kanal ini
    resp = HttpResponse(data, content_type="image/jpeg")
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


@viewer_required
def site_channel_last(request, pk, ch):
    """Gambar terakhir kanal saat kamera masih hidup (tersimpan di server, tanpa menghubungi NVR)."""
    from .models import ChannelSnapshot

    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)
    snap = get_object_or_404(ChannelSnapshot, site=site, channel=ch)
    resp = HttpResponse(bytes(snap.image), content_type="image/jpeg")
    resp["Cache-Control"] = "private, max-age=300"
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


def _clip_response(site, target, offline=False):
    from .models import ChannelClip

    text = "text/plain; charset=utf-8"
    clip = ChannelClip.objects.filter(**kamera_terakhir._clip_filter(target)).first()
    if clip is None:
        if not site.probe_target:
            return HttpResponse("Alamat publik site ini belum diisi.", status=404, content_type=text)
        creds = channels.credentials()
        if creds is None:
            return HttpResponse("Akun monitor NVR belum diatur di server.", status=503, content_type=text)
        try:
            clip = kamera_terakhir.clip_for(site, target, nvr_login.creds_for(site, creds))
        except kamera_terakhir.ClipError as e:
            msg = str(e)
            if offline and "tidak bisa dihubungi" in msg:
                msg = ("NVR masih offline, jadi rekaman belum bisa diambil. Rekamannya tetap tersimpan di HDD NVR: "
                       "tombol ini tetap ada beberapa hari setelah NVR online lagi.")
            return HttpResponse(msg, status=e.status if e.status in (401, 403, 404, 409, 503) else 502,
                                content_type=text)
    resp = HttpResponse(bytes(clip.video), content_type="video/mp4")
    resp["Cache-Control"] = "private, no-store"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["X-Clip-Start"] = dateformat.format(timezone.localtime(clip.clip_start), "j M Y H.i.s")
    resp["X-Clip-End"] = dateformat.format(timezone.localtime(clip.clip_end), "H.i.s")
    return resp


@viewer_required
@never_cache
def site_channel_clip(request, pk, event_id):
    """Rekaman 30 detik terakhir sebelum kamera mati (MP4), diambil dari HDD NVR saat diminta."""
    from .models import ChannelEvent

    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)
    event = get_object_or_404(ChannelEvent, pk=event_id, site=site)
    return _clip_response(site, event)


@viewer_required
@never_cache
def site_outage_clip(request, pk, outage_id, ch):
    """Rekaman 30 detik terakhir satu kanal sebelum NVR (seluruh site) offline."""
    from .models import NvrOutage

    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True, channel_check=True)
    outage = get_object_or_404(NvrOutage, pk=outage_id, site=site)
    if not site.channels.filter(channel=ch).exists():
        return HttpResponse(status=404)
    return _clip_response(site, kamera_terakhir.OutageChannel(outage, ch), offline=outage.ended_at is None)


@require_POST
@admin_required
def site_camera_fill(request, pk):
    """Tombol "Ambil data sekarang". Password admin NVR (opsional) hanya dipakai di memori untuk
    membuat akun monitor di NVR ini; tidak disimpan di database, log, maupun audit."""
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    url = reverse("site_detail", args=[site.pk]) + "#data-kamera"
    if not site.probe_target:
        messages.error(request, "Alamat publik site ini belum diisi.")
        return redirect(url)
    creds = channels.credentials()
    if creds is None:
        messages.error(request, "Akun monitor NVR belum diatur di server (sudo outlet23-nvr-monitor).")
        return redirect(url)
    poll = ChannelPoll.objects.filter(site=site).first()
    admin_pw = request.POST.get("admin_password", "")
    admin_user = (request.POST.get("admin_user") or "admin").strip()[:32]
    if poll and poll.retry_after and poll.retry_after > timezone.now() and not admin_pw:
        messages.error(request, "Login ke NVR ini baru saja ditolak. Coba lagi setelah "
                       f"{timezone.localtime(poll.retry_after):%H.%M} supaya IP server tidak dikunci NVR.")
        return redirect(url)
    with transaction.atomic():
        if admin_pw:
            fill, res = autofill.setup_and_fill(site, (admin_user, admin_pw), creds, request.user)
            ok, msg = res.ok, res.message
        else:
            fill, res = autofill.fill_now(site, creds, request.user)
            ok, msg = res.ok, res.error
    del admin_pw
    if ok:
        messages.success(request, f"Data kamera {site} berhasil diambil: {site.channels.count()} kanal terbaca.")
    else:
        messages.error(request, f"Data kamera {site} belum bisa diambil: {msg}")
    return redirect(url)


@require_POST
@admin_required
@sensitive_post_parameters("password")
def site_nvr_login(request, pk):
    """Form "Login ulang NVR" (Admin) saat status kamera gagal baca karena login akun monitor ditolak.

    Username/password NVR dipakai untuk membuat akun monitor lalu membaca ulang kamera. Password tidak
    disimpan, kecuali Admin memilih memakai akun ini sementara (terenkripsi, hanya untuk site ini).
    """
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    url = reverse("site_detail", args=[site.pk]) + "#kamera"
    if request.POST.get("action") == "hapus-sementara":
        with transaction.atomic():
            done = nvr_login.clear(site, request.user, "dihapus Admin, kembali memakai akun monitor")
        if done:
            messages.success(request, f"Akun sementara {site} dihapus. Kamera kembali dibaca memakai akun monitor.")
        return redirect(url)
    if not site.probe_target:
        messages.error(request, "Alamat publik site ini belum diisi.")
        return redirect(url)
    creds = channels.credentials()
    if creds is None:
        messages.error(request, "Akun monitor NVR belum diatur di server (sudo outlet23-nvr-monitor).")
        return redirect(url)
    username = (request.POST.get("username") or "").strip()[:32]
    password = request.POST.get("password", "")
    if not username or not password:
        messages.error(request, "Isi username dan password NVR.")
        return redirect(reverse("site_detail", args=[site.pk]) + "#login-nvr")
    with transaction.atomic():
        out = nvr_login.relogin(site, request.user, username, password, creds,
                                allow_temp=request.POST.get("use_temp") == "1",
                                main_h265=request.POST.get("main_h265") == "1")
    del password
    if out.ok:
        messages.success(request, f"{site}: {out.message}")
    else:
        messages.error(request, f"{site}: {out.message}")
    if out.sn_note:
        messages.warning(request, out.sn_note)
    return redirect(url)


@require_POST
@admin_required
@sensitive_post_parameters("password")
def site_nvr_codec(request, pk):
    """Form "Atur codec NVR" (Admin): main-stream ke H.265+ (rekaman lebih lama) dan/atau sub-stream ke H.264 (live).

    Username/password admin NVR hanya dipakai sekali di memori, tidak disimpan.
    """
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    url = reverse("site_detail", args=[site.pk])
    if not site.probe_target:
        messages.error(request, "Alamat publik site ini belum diisi.")
        return redirect(url)
    main = request.POST.get("main_h265") == "1"
    sub = request.POST.get("sub_h264") == "1"
    username = (request.POST.get("username") or "").strip()[:32]
    password = request.POST.get("password", "")
    if not main and not sub:
        messages.error(request, "Pilih minimal satu: main-stream atau sub-stream.")
        return redirect(url + "#atur-codec")
    if not username or not password:
        messages.error(request, "Isi username dan password NVR.")
        return redirect(url + "#atur-codec")
    with transaction.atomic():
        out = nvr_login.set_codecs(site, request.user, username, password, main=main, sub=sub)
    del password
    if out.ok:
        messages.success(request, f"{site}: {out.message}")
    else:
        messages.error(request, f"{site}: {out.message}")
    return redirect(url)


def _label_swap(x, alias):
    x.label = alias.get(x.channel, "")
    x.old_label = channels.camera_short(x.previous_serial)
    x.new_label = channels.camera_short(x.serial)
    return x


def _label_event(e, alias):
    e.label = alias.get(e.channel) or e.name
    return e


@require_POST
@operator_required
def site_channel_names(request, pk):
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    names = {}
    for n in channels.channel_numbers(site):
        key = f"ch{n}"
        if key in request.POST:
            names[n] = request.POST.get(key, "")
    with transaction.atomic():
        changed = channels.save_aliases(site, request.user, names)
    messages.success(request, f"Nama kanal {site} disimpan." if changed else "Tidak ada nama kanal yang berubah.")
    return redirect(reverse("site_detail", args=[site.pk]) + "#kamera")


@operator_required
def site_detail(request, pk):
    site = get_object_or_404(Site, pk=pk)
    return render(request, "monitoring/site_detail.html", _detail_ctx(request, site))


@require_POST
@operator_required
def site_swap_nvr(request, pk):
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    form = NvrSwapForm(request.POST, site=site)
    if form.is_valid():
        d = form.cleaned_data
        with transaction.atomic():
            swap_nvr(site, request.user, d["sn"], d["channel_capacity"], d["camera_count"], d["reason"], d["note"])
        messages.success(request, f"Pergantian NVR {site} dicatat. SN aktif sekarang {d['sn']}.")
        return redirect("site_detail", pk=site.pk)
    return render(request, "monitoring/site_detail.html", _detail_ctx(request, site, swap_form=form), status=400)


@require_POST
@operator_required
def site_maintenance(request, pk):
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    form = MaintenanceForm(request.POST, site=site)
    if form.is_valid():
        d = form.cleaned_data
        with transaction.atomic():
            record_maintenance(site, request.user, d["done_at"], d["kind"], d["technician"], d["note"], d["event"])
        messages.success(request, f"Maintenance {site} dicatat.")
        nxt = request.POST.get("next", "")
        if nxt.startswith(("/history/", "/sites/")) and "//" not in nxt:
            return redirect(nxt)
        return redirect("site_detail", pk=site.pk)
    return render(request, "monitoring/site_detail.html", _detail_ctx(request, site, maint_form=form), status=400)


# --- History ------------------------------------------------------------------------


def _period(request):
    today = timezone.localdate()
    return hist.Period.parse(request.GET.get("p", "bulan"), request.GET.get("d", ""), today), today


def _csv_response(name):
    resp = HttpResponse(content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{name}"'
    resp.write("\ufeff")  # BOM supaya Excel membaca UTF-8
    return resp


@viewer_required
def history(request):
    period, today = _period(request)
    now = timezone.now()
    q = request.GET.get("q", "").strip()
    sort = request.GET.get("urut", "offline")
    sort = sort if sort in hist.SORTS else "offline"
    data = hist.summarize(period, now, q)
    rows = sorted(data["rows"], key=hist.SORTS[sort])
    if request.GET.get("csv") == "1":
        resp = _csv_response(f"history-{period.kind}-{period.start.isoformat()}.csv")
        hist.write_summary_csv(resp, period, rows)
        return resp
    peak = max([r.count for r in rows] + [1])
    mpeak = max([r.maint for r in rows] + [1])
    cams = hist.camera_counts(period, now)
    for r in rows:
        r.bar = round(100 * r.count / peak)
        r.mbar = round(100 * r.maint / mpeak)
        r.cams = cams.get(r.site.pk, 0)
    return render(request, "monitoring/history.html", {
        "nav": "history", "period": period, "kinds": hist.KINDS, "today": today,
        "running": period.is_running(today), "future": period.is_future(today),
        "rows": rows, "q": q, "sort": sort, "d": data, "recorder": hist.recorder_state(now),
        "cam_minutes": settings.CAMERA_ALERT_MINUTES,
        "next_disabled": period.next.is_future(today),
    })


@viewer_required
def history_cameras(request):
    """Riwayat kamera: per site, kamera mana yang mati, kapan, dan berapa lama."""
    period, today = _period(request)
    now = timezone.now()
    q = request.GET.get("q", "").strip()
    sort = request.GET.get("urut", "kamera")
    sort = sort if sort in hist.CAM_SORTS else "kamera"
    data = hist.camera_summary(period, now, q)
    rows = sorted(data["rows"], key=hist.CAM_SORTS[sort])
    if request.GET.get("csv") == "1":
        resp = _csv_response(f"riwayat-kamera-{period.kind}-{period.start.isoformat()}.csv")
        hist.write_camera_csv(resp, period, rows)
        return resp
    peak = max([r.cameras for r in rows] + [1])
    for r in rows:
        r.bar = round(100 * r.cameras / peak)
    return render(request, "monitoring/history_cameras.html", {
        "nav": "history", "period": period, "kinds": hist.KINDS, "today": today,
        "running": period.is_running(today), "rows": rows, "q": q, "sort": sort, "d": data,
        "next_disabled": period.next.is_future(today),
    })


@viewer_required
def history_site(request, pk):
    site = get_object_or_404(Site, pk=pk)
    period, today = _period(request)
    now = timezone.now()
    data = hist.site_detail(site, period, now)
    if request.GET.get("csv") == "1":
        resp = _csv_response(f"history-{site.site_id}-{period.kind}-{period.start.isoformat()}.csv")
        hist.write_detail_csv(resp, site, period, data["timeline"])
        return resp
    show = request.GET.get("tampil", "semua")
    timeline = data["timeline"]
    if show == "offline":
        timeline = [t for t in timeline if t["type"] == "offline"]
    elif show == "maintenance":
        timeline = [t for t in timeline if t["type"] != "offline"]
    snap = st.get_snapshot(monitored_sites()) if not site.is_archived else None
    current = snap.statuses.get(site.pk) if snap else None
    return render(request, "monitoring/history_site.html", {
        "nav": "history", "site": site, "period": period, "kinds": hist.KINDS,
        "running": period.is_running(today), "d": data, "timeline": timeline, "show": show,
        "current": current, "next_disabled": period.next.is_future(today),
        "cam_minutes": settings.CAMERA_ALERT_MINUTES,
        "maint_form": MaintenanceForm(site=site) if not site.is_archived else None,
    })


# --- Laporan (khusus Admin) -----------------------------------------------------------

REPORT_KINDS = {"hari": "Harian", "minggu": "Mingguan", "bulan": "Bulanan", "rentang": "Rentang tanggal"}
REPORT_MAX_DAYS = 366


def _date(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _report_period(params, today):
    """ReportPeriod dari parameter form, atau (None, pesan galat)."""
    kind = params.get("p", "bulan")
    if kind == "rentang":
        lo, hi = _date(params.get("dari")), _date(params.get("sampai"))
        if not lo or not hi:
            return None, "Isi tanggal awal dan akhir rentang."
        if hi < lo:
            return None, "Tanggal akhir tidak boleh sebelum tanggal awal."
        if lo > today:
            return None, "Tanggal awal tidak boleh di masa depan."
        if (hi - lo).days + 1 > REPORT_MAX_DAYS:
            return None, f"Rentang paling panjang {REPORT_MAX_DAYS} hari."
        return reports.ReportPeriod(lo, hi + timedelta(days=1), "rentang"), None
    p = hist.Period.parse(kind, params.get("d", ""), today)
    if p.is_future(today):
        return None, "Periode itu belum dimulai."
    return reports.ReportPeriod(p.start, p.end, p.kind), None


def _pdf_response(content, name):
    resp = HttpResponse(content, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="{name}"'
    return resp


@never_cache
@admin_required
def reports_page(request):
    today = timezone.localdate()
    who = request.user.get_username()
    action = request.GET.get("unduh")
    error = None
    if action == "offline":
        period, error = _report_period(request.GET, today)
        if period:
            record_audit(request.user, "export", None, f"Unduh laporan offline PDF ({period.label})",
                         {"laporan": "offline", "dari": period.start.isoformat(),
                          "sampai": (period.end - timedelta(days=1)).isoformat()})
            return _pdf_response(reports.offline_report_pdf(period, who),
                                 f"laporan-offline-{period.kind}-{period.start.isoformat()}.pdf")
    elif action in ("nvr", "nvr_csv"):
        fmt = "PDF" if action == "nvr" else "CSV"
        record_audit(request.user, "export", None, f"Unduh daftar NVR {fmt}", {"laporan": "nvr", "format": fmt})
        name = f"daftar-nvr-{today.isoformat()}"
        if action == "nvr":
            return _pdf_response(reports.nvr_list_pdf(who), name + ".pdf")
        resp = _csv_response(name + ".csv")
        reports.write_nvr_csv(resp)
        return resp
    first = today.replace(day=1)
    return render(request, "monitoring/reports.html", {
        "nav": "reports", "kinds": REPORT_KINDS, "today": today, "error": error,
        "kind": request.GET.get("p", "bulan") if error else "bulan",
        "d": request.GET.get("d") or today.isoformat(),
        "dari": request.GET.get("dari") or first.isoformat(), "sampai": request.GET.get("sampai") or today.isoformat(),
        "recent": AuditLog.objects.filter(action="export").select_related("user")[:10],
        "recorder": hist.recorder_state(timezone.now()),
    }, status=400 if error else 200)


@require_POST
@admin_required
def site_close(request, pk):
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=True)
    form = CloseSiteForm(request.POST)
    if form.is_valid():
        d = form.cleaned_data
        with transaction.atomic():
            close_site(site, request.user, d["reason"], d["closed_on"], d["note"].strip())
        messages.success(request, f"{site} ditutup permanen dan dipindah ke Arsip. Site tidak lagi dipantau.")
        return redirect("site_list")
    return render(request, "monitoring/site_detail.html", _detail_ctx(request, site, close_form=form), status=400)


@require_POST
@admin_required
def site_restore(request, pk):
    site = get_object_or_404(Site, pk=pk, closed_on__isnull=False)
    problems = site.conflicts()
    if problems:
        messages.error(request, f"{site} tidak bisa dipulihkan: " + "; ".join(problems)
                       + ". Perbaiki data site tersebut lebih dulu.")
        return redirect("site_detail", pk=site.pk)
    with transaction.atomic():
        restore_site(site, request.user)
    messages.success(request, f"{site} dipulihkan dan kembali dipantau. Statusnya Belum terverifikasi sampai pengecekan berikutnya.")
    return redirect("site_detail", pk=site.pk)


@require_POST
@admin_required
def site_delete(request, pk):
    site = get_object_or_404(Site, pk=pk)
    back = redirect(f"{_url('site_list')}?tab=arsip" if site.is_archived else _url("site_detail", pk=site.pk))
    if site.has_history():
        messages.error(request, f"{site} punya riwayat (impor, ganti NVR, atau catatan offline) sehingga tidak bisa "
                                "dihapus. Pakai Tutup permanen.")
        return back
    if request.POST.get("confirm_router", "").strip() != str(site.router_number):
        messages.error(request, f"Ketik nomor router {site.router_number} untuk konfirmasi hapus.")
        return back
    label = f"{site} ({site.target})"
    with transaction.atomic():
        site.delete()
        record_audit(request.user, "delete", None, f"Hapus permanen {label} · salah input, tanpa riwayat")
    messages.success(request, f"{label} dihapus permanen.")
    return redirect("site_list")


def _url(name, **kwargs):
    from django.urls import reverse
    return reverse(name, kwargs=kwargs or None)


# --- Pengaturan: alasan offline (Admin) -------------------------------------------


@admin_required
def settings_reasons(request):
    form = ReasonAddForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            form = ReasonAddForm(request.POST)
            if form.is_valid():
                d = form.cleaned_data
                from django.utils.text import slugify
                code = slugify(d["label"])[:30] or "alasan"
                base, i = code, 2
                while OfflineReason.objects.filter(code=code).exists():
                    code, i = f"{base}-{i}", i + 1
                locked = OfflineReason.objects.filter(is_locked=True).order_by("order").first()
                last = OfflineReason.objects.exclude(is_locked=True).order_by("-order").first()
                order = (last.order + 1) if last else 1
                if locked and order >= locked.order:
                    locked.order = order + 1
                    locked.save(update_fields=["order"])
                OfflineReason.objects.create(code=code, label=d["label"], excluded=d["excluded"],
                                             default_review_days=d["default_review_days"], order=order)
                record_audit(request.user, "reason", None,
                             f'Tambah alasan "{d["label"]}"' + ("" if d["excluded"] else " · tidak dikecualikan dari Offline")
                             + f' · default +{d["default_review_days"]} hari')
                messages.success(request, f'"{d["label"]}" ditambahkan dan langsung muncul di form catatan.')
                return redirect("settings_reasons")
        else:
            _reason_action(request, action)
            return redirect("settings_reasons")
    reasons = list(OfflineReason.objects.all())
    from django.db.models import Count
    uses = dict(OfflineReason.objects.annotate(n=Count("notes", filter=Q(notes__closed_at__isnull=True)))
                .values_list("pk", "n"))
    for r in reasons:
        r.uses = uses.get(r.pk, 0)
    return render(request, "monitoring/settings_reasons.html", {
        "nav": "settings", "tab": "reasons", "reasons": reasons, "form": form,
        "day_choices": REVIEW_DAY_CHOICES,
        "active_count": sum(r.is_active for r in reasons), "inactive_count": sum(not r.is_active for r in reasons),
        "audit": AuditLog.objects.filter(action="reason").select_related("user")[:8],
    })


def _reason_action(request, action):
    r = OfflineReason.objects.filter(pk=request.POST.get("pk")).first()
    if r is None:
        return
    log = lambda text: record_audit(request.user, "reason", None, text)
    if action in ("up", "down"):
        ordered = list(OfflineReason.objects.all())
        i = ordered.index(r)
        j = i - 1 if action == "up" else i + 1
        if 0 <= j < len(ordered):
            ordered[i], ordered[j] = ordered[j], ordered[i]
            for n, item in enumerate(ordered, start=1):
                if item.order != n * 10:
                    item.order = n * 10
                    item.save(update_fields=["order"])
            log(f'Ubah urutan: "{r.label}" ke posisi {j + 1}')
    elif action == "rename" and not r.is_locked:
        new = " ".join(request.POST.get("label", "").split())[:60]
        if len(new) < 3 or OfflineReason.objects.filter(label__iexact=new).exclude(pk=r.pk).exists():
            messages.error(request, "Nama kosong, terlalu pendek, atau sudah dipakai alasan lain.")
        elif new != r.label:
            log(f'Ubah nama "{r.label}" menjadi "{new}"')
            r.label = new
            r.save(update_fields=["label"])
    elif action == "excluded":
        r.excluded = not r.excluded
        r.save(update_fields=["excluded"])
        log(f'"{r.label}" ' + ("dikecualikan" if r.excluded else "tidak lagi dikecualikan") + " dari hitungan Offline")
    elif action == "days":
        try:
            days = int(request.POST.get("days", ""))
        except ValueError:
            return
        if days in dict(REVIEW_DAY_CHOICES):
            r.default_review_days = days
            r.save(update_fields=["default_review_days"])
            log(f'Default tinjau ulang "{r.label}" menjadi +{days} hari')
    elif action == "active" and not r.is_locked:
        r.is_active = not r.is_active
        r.save(update_fields=["is_active"])
        open_uses = r.notes.filter(closed_at__isnull=True).count()
        log(("Aktifkan" if r.is_active else "Nonaktifkan") + f' alasan "{r.label}"'
            + (f" · {open_uses} catatan aktif tetap tersimpan" if not r.is_active and open_uses else ""))


# --- Pengaturan: pengguna (Admin) -----------------------------------------------


def _active_admins():
    return [u for u in User.objects.filter(is_active=True).prefetch_related("groups") if role_of(u) == ADMIN]


def _user_rows(me):
    now = timezone.now()
    secs = {s.user_id: s for s in UserSecurity.objects.all()}
    rows = []
    for u in User.objects.prefetch_related("groups").order_by("-is_active", "username"):
        sec = secs.get(u.pk)
        if not u.is_active:
            status, note = "Nonaktif", ""
        elif sec and sec.is_locked(now):
            status, note = "Terkunci", f"terbuka otomatis {timezone.localtime(sec.locked_until):%H.%M}"
        elif sec and sec.must_change_password:
            status, note = "Wajib ganti password", "Password sementara belum diganti"
        else:
            status, note = "Aktif", ""
        last = timezone.localtime(u.last_login) if u.last_login else None
        rows.append({
            "u": u, "role": role_of(u) or "", "status": status, "status_note": note,
            "locked": status == "Terkunci", "is_me": u.pk == me.pk,
            "last": f"{last.day} {['Jan','Feb','Mar','Apr','Mei','Jun','Jul','Agu','Sep','Okt','Nov','Des'][last.month-1]} {last:%H.%M}" if last else "Belum pernah",
        })
    rows.sort(key=lambda r: (not r["u"].is_active, -RANK.get(r["role"], 0), r["u"].username))
    return rows


@never_cache
@admin_required
def settings_users(request):
    form = UserAddForm()
    notice = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            form = UserAddForm(request.POST)
            if form.is_valid():
                d = form.cleaned_data
                pw = temp_password()
                with transaction.atomic():
                    user = User.objects.create_user(d["username"], password=pw, first_name=d["full_name"])
                    set_role(user, d["role"])
                    sec = UserSecurity.for_user(user)
                    sec.must_change_password = True
                    sec.save()
                    record_audit(request.user, "user", None, f"Tambah pengguna {user.username} · {d['role']}")
                notice = {"title": f"Akun {user.username} dibuat", "username": user.username, "pw": pw}
                form = UserAddForm()
        else:
            result = _user_action(request, action)
            if isinstance(result, dict):
                notice = result
            else:
                return redirect("settings_users")
    return render(request, "monitoring/settings_users.html", {
        "nav": "settings", "tab": "users", "rows": _user_rows(request.user), "form": form, "notice": notice,
        "roles": ROLES, "lock_minutes": LOCK_MINUTES,
        "active_count": User.objects.filter(is_active=True).count(),
        "inactive_count": User.objects.filter(is_active=False).count(),
        "audit": AuditLog.objects.filter(action="user").select_related("user")[:8],
    })


@never_cache
@admin_required
def settings_backup(request):
    """Status backup database, minta backup baru, dan daftar unduhan. Pemulihan hanya lewat VPS."""
    if request.method == "POST":
        try:
            backup.request_now()
        except backup.BackupError as e:
            messages.error(request, str(e))
        else:
            record_audit(request.user, "backup", None, "Minta backup database dari website")
            messages.success(request, "Backup diminta. Biasanya selesai dalam satu menit.")
        return redirect("settings_backup")
    return render(request, "monitoring/settings_backup.html", {
        "nav": "settings", "tab": "backup", "b": backup.state(),
        "audit": AuditLog.objects.filter(action="backup").select_related("user")[:8],
    })


@require_POST
@admin_required
@never_cache
def backup_download(request):
    name = request.POST.get("file", "")
    path = backup.find(name)
    if path is None:
        raise Http404
    try:
        f = path.open("rb")
    except OSError:
        messages.error(request, "File backup tidak bisa dibaca atau sudah dihapus.")
        return redirect("settings_backup")
    record_audit(request.user, "backup", None, f"Unduh backup {name}")
    return FileResponse(f, as_attachment=True, filename=name, content_type="application/octet-stream")


@never_cache
@admin_required
def settings_activity(request):
    """Log aktivitas user: login (IP, perangkat) dan perubahan data dari audit log."""
    g = request.GET
    view = "data" if g.get("lihat") == "data" else "login"
    q = g.get("q", "").strip()
    since, until = _date(g.get("dari")), _date(g.get("sampai"))
    who = g.get("user", "")
    kind = g.get("jenis", "")
    if view == "data":
        kinds = AuditLog.ACTION_CHOICES
        rows = AuditLog.objects.select_related("user", "site")
        if kind in dict(kinds):
            rows = rows.filter(action=kind)
        if q:
            rows = rows.filter(Q(summary__icontains=q) | Q(site__name__icontains=q))
    else:
        kinds = [("baru", "Login dari perangkat baru")] + UserActivity.KIND_CHOICES
        rows = UserActivity.objects.select_related("user")
        if kind == "baru":
            rows = rows.filter(new_device=True)
        elif kind in dict(kinds):
            rows = rows.filter(kind=kind)
        if q:
            code = q.replace("-", "").lower()
            rows = rows.filter(Q(ip__icontains=q) | Q(browser__icontains=q) | Q(device__icontains=q)
                               | Q(username__icontains=q) | Q(device_id__startswith=code))
    if who.isdigit():
        rows = rows.filter(user_id=int(who))
    if since:
        rows = rows.filter(at__date__gte=since)
    if until:
        rows = rows.filter(at__date__lte=until)
    page = Paginator(rows, 50).get_page(g.get("hal"))
    params = g.copy()
    params.pop("hal", None)
    week = timezone.now() - timedelta(days=7)
    recent = UserActivity.objects.filter(at__gte=week)
    return render(request, "monitoring/settings_activity.html", {
        "nav": "settings", "tab": "activity", "view": view, "page": page, "kinds": kinds, "kind": kind,
        "q": q, "who": who, "since": since, "until": until, "query": params.urlencode(),
        "filtered": bool(q or who or kind or since or until),
        "users": User.objects.order_by("username"), "keep_days": settings.ACTIVITY_LOG_DAYS,
        "new_devices": recent.filter(new_device=True).count(),
        "failed": recent.filter(kind__in=["failed", "locked"]).aggregate(n=Sum("count"))["n"] or 0,
    })


def _user_action(request, action):
    target = User.objects.filter(pk=request.POST.get("pk")).first()
    if target is None:
        return None
    me = request.user
    log = lambda text: record_audit(me, "user", None, text)
    if action == "role":
        role = request.POST.get("role")
        if role not in RANK or role == role_of(target):
            return None
        if target.pk == me.pk:
            messages.error(request, "Anda tidak bisa mengubah role akun sendiri.")
            return None
        if target.is_superuser:
            messages.error(request, f"{target.username} adalah superuser dan selalu Admin.")
            return None
        if role_of(target) == ADMIN and target.is_active and len(_active_admins()) <= 1:
            messages.error(request, "Harus ada minimal satu Admin aktif.")
            return None
        old = role_of(target) or "tanpa role"
        set_role(target, role)
        log(f"Ubah role {target.username}: {old} → {role}")
        messages.success(request, f"Role {target.username} sekarang {role}.")
    elif action == "toggle":
        if target.pk == me.pk:
            messages.error(request, "Anda tidak bisa menonaktifkan akun sendiri.")
            return None
        if target.is_active and role_of(target) == ADMIN and len(_active_admins()) <= 1:
            messages.error(request, "Harus ada minimal satu Admin aktif.")
            return None
        target.is_active = not target.is_active
        target.save(update_fields=["is_active"])
        log(("Aktifkan kembali " if target.is_active else "Nonaktifkan ") + target.username
            + ("" if target.is_active else " · sesi login yang sedang berjalan diakhiri"))
        messages.success(request, f"{target.username} {'diaktifkan' if target.is_active else 'dinonaktifkan'}.")
    elif action == "unlock":
        sec = UserSecurity.for_user(target)
        sec.locked_until, sec.failed_logins = None, 0
        sec.save()
        log(f"Buka kunci {target.username}")
        messages.success(request, f"Kunci {target.username} dibuka.")
    elif action == "reset":
        pw = temp_password()
        target.set_password(pw)
        target.save(update_fields=["password"])
        sec = UserSecurity.for_user(target)
        sec.must_change_password, sec.locked_until, sec.failed_logins = True, None, 0
        sec.save()
        log(f"Reset password {target.username} · wajib ganti saat login berikutnya")
        return {"title": f"Password sementara baru untuk {target.get_full_name() or target.username}",
                "username": target.username, "pw": pw}
    return None
