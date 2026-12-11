from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .forms import NvrSwapForm, SiteForm
from .models import AuditLog, NvrRecord, Site
from .networks import approved_networks
from .roles import admin_required, viewer_required
from . import status as st
from .services import dashboard_payload, inventory_findings, record_audit, swap_nvr, target_findings


@viewer_required
def dashboard(request):
    return render(request, "monitoring/dashboard.html", {"nav": "dashboard"})


@viewer_required
def wall(request):
    return render(request, "monitoring/wall.html")


@never_cache
@viewer_required
def status_api(request):
    return JsonResponse(dashboard_payload())


# --- Kelola Site (Admin) ------------------------------------------------------


@admin_required
def site_list(request):
    q = request.GET.get("q", "").strip()
    sites = Site.objects.all()
    if q:
        filt = Q(name__icontains=q) | Q(nvr_sn__icontains=q) | Q(nvr_host__icontains=q) | Q(site_id__icontains=q)
        if q.isdigit():
            filt |= Q(router_number=int(q))
        sites = sites.filter(filt)
    all_sites = list(Site.objects.all())
    return render(request, "monitoring/site_list.html", {
        "nav": "sites",
        "sites": sites,
        "q": q,
        "total": len(all_sites),
        "findings": inventory_findings(all_sites) + target_findings(st.get_snapshot(all_sites)),
        "audit": AuditLog.objects.select_related("user", "site")[:15],
    })


def _diff(form):
    changes = {}
    for name in form.changed_data:
        before = form.initial.get(name)
        after = form.cleaned_data.get(name)
        changes[name] = [str(before) if before is not None else None,
                         str(after) if after is not None else None]
    return changes


def _form_ctx(form, site):
    networks = ", ".join(n.label() for n in approved_networks())
    return {"nav": "sites", "form": form, "site": site, "networks": networks}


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
        messages.success(request, f"Site {site} disimpan. Statusnya Belum terverifikasi sampai probe pertama menghasilkan data.")
        return redirect("site_detail", pk=site.pk)
    return render(request, "monitoring/site_form.html", _form_ctx(form, None))


@admin_required
def site_edit(request, pk):
    site = get_object_or_404(Site, pk=pk)
    form = SiteForm(request.POST or None, instance=site)
    if request.method == "POST" and form.is_valid():
        changes = _diff(form)
        with transaction.atomic():
            site = form.save()
            if changes:
                record_audit(request.user, "update", site, f"Edit site {site}: {', '.join(changes)}", changes)
        messages.success(request, f"Perubahan {site} disimpan.")
        return redirect("site_detail", pk=site.pk)
    return render(request, "monitoring/site_form.html", _form_ctx(form, site))


@admin_required
def site_detail(request, pk):
    site = get_object_or_404(Site, pk=pk)
    return render(request, "monitoring/site_detail.html", {
        "nav": "sites",
        "site": site,
        "history": site.nvr_history.select_related("recorded_by"),
        "swap_form": NvrSwapForm(site=site),
        "audit": AuditLog.objects.filter(site=site).select_related("user")[:20],
    })


@require_POST
@admin_required
def site_swap_nvr(request, pk):
    site = get_object_or_404(Site, pk=pk)
    form = NvrSwapForm(request.POST, site=site)
    if form.is_valid():
        d = form.cleaned_data
        with transaction.atomic():
            swap_nvr(site, request.user, d["sn"], d["channel_capacity"], d["camera_count"], d["reason"], d["note"])
        messages.success(request, f"Pergantian NVR {site} dicatat. SN aktif sekarang {d['sn']}.")
        return redirect("site_detail", pk=site.pk)
    return render(request, "monitoring/site_detail.html", {
        "nav": "sites",
        "site": site,
        "history": site.nvr_history.select_related("recorded_by"),
        "swap_form": form,
        "audit": AuditLog.objects.filter(site=site).select_related("user")[:20],
    }, status=400)
