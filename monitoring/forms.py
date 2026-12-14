from collections import Counter
from datetime import datetime, timedelta

from django import forms
from django.core.exceptions import ValidationError

from django.utils import timezone

from .models import CHANNEL_CHOICES, Maintenance, NvrRecord, OfflineEvent, Site, normalize_sn


def default_probe_host():
    """IP publik probe yang paling banyak dipakai site aktif (tidak ditulis di kode)."""
    hosts = Counter(
        t.rsplit(":", 1)[0]
        for t in Site.objects.filter(closed_on__isnull=True).exclude(probe_target="").values_list("probe_target", flat=True)
        if ":" in t
    )
    return hosts.most_common(1)[0][0] if hosts else ""


def auto_address(router, probe_host):
    """Pola alamat outlet: web NVR 192.168.(30+N).100:80 (router 156 ke atas: 172.16.(N-155).100),
    probe <IP publik>:(3880+N)."""
    if router < 156:
        host = f"192.168.{30 + router}.100"
    else:
        host = f"172.16.{router - 155}.100" if router - 155 <= 255 else ""
    return {
        "nvr_host": host,
        "nvr_port": 80,
        "probe_target": f"{probe_host}:{3880 + router}" if probe_host and 3880 + router <= 65535 else "",
    }


class SiteForm(forms.ModelForm):
    """
    Tambah atau edit site. SN NVR hanya bisa diisi saat tambah site; setelah
    itu SN diganti lewat "Ganti NVR" supaya riwayatnya tercatat.
    Tidak ada kolom username/password NVR.
    """

    class Meta:
        model = Site
        fields = [
            "name", "router_number", "nvr_host", "nvr_port", "probe_target", "nvr_sn",
            "camera_count", "channel_capacity", "is_active", "inactive_reason", "install_state", "notes",
            "channel_check",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Contoh: Outlet Mawar", "maxlength": 80}),
            "router_number": forms.NumberInput(attrs={"class": "m", "placeholder": "157"}),
            "nvr_host": forms.TextInput(attrs={"class": "m", "placeholder": "192.168.x.100"}),
            "nvr_port": forms.NumberInput(attrs={"class": "m"}),
            "probe_target": forms.TextInput(attrs={"class": "m", "placeholder": "203.0.113.10:3881"}),
            "nvr_sn": forms.TextInput(attrs={"class": "m", "placeholder": "Contoh: DEMO123456"}),
            "camera_count": forms.NumberInput(attrs={"class": "m"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["nvr_sn"].disabled = True
            self.fields["nvr_sn"].help_text = "Ganti SN lewat tombol Ganti NVR supaya riwayat tercatat."
        else:
            # Site baru: cukup nama + nomor router; alamat diisi otomatis dari pola nomor router.
            self.fields["nvr_host"].required = False
            self.fields["nvr_port"].required = False
            self.fields["nvr_host"].help_text = ("Kosongkan untuk otomatis: 192.168.(30 + nomor router).100, "
                                                 "router 156 ke atas 172.16.(nomor router − 155).100")
            host = default_probe_host()
            self.fields["probe_target"].help_text = (
                f"Kosongkan untuk otomatis: {host}:(3880 + nomor router)" if host
                else "IP publik dan port web NVR yang dicek otomatis, mis. 203.0.113.10:3881.")
            self.fields["nvr_sn"].help_text = "Boleh kosong. Untuk site uji coba kamera, SN terisi otomatis dari NVR."
            self.probe_host = host
        self.fields["name"].required = True

    def clean_nvr_sn(self):
        return normalize_sn(self.cleaned_data.get("nvr_sn"))

    def clean(self):
        data = super().clean()
        router = data.get("router_number")
        if not self.instance.pk and router:
            auto = auto_address(router, self.probe_host)
            if not data.get("nvr_host"):
                if auto["nvr_host"]:
                    data["nvr_host"] = auto["nvr_host"]
                else:
                    self.add_error("nvr_host", "Nomor router terlalu besar untuk pola otomatis; isi IP web NVR.")
            if not data.get("nvr_port"):
                data["nvr_port"] = 80
            if not data.get("probe_target") and auto["probe_target"]:
                data["probe_target"] = auto["probe_target"]
            site_id = f"S23-{router:03d}"
            if Site.objects.filter(site_id=site_id).exists():
                self.add_error("router_number", f"ID site {site_id} sudah ada.")
            self.instance.site_id = site_id
        return data


class NvrSwapForm(forms.Form):
    sn = forms.CharField(label="SN NVR baru", max_length=40,
                         widget=forms.TextInput(attrs={"class": "m", "placeholder": "Contoh: DEMO654321"}))
    channel_capacity = forms.TypedChoiceField(label="Kapasitas kanal", choices=CHANNEL_CHOICES, coerce=int)
    camera_count = forms.IntegerField(label="Jumlah kamera", min_value=0, max_value=64,
                                      widget=forms.NumberInput(attrs={"class": "m"}))
    reason = forms.ChoiceField(
        label="Alasan",
        choices=[c for c in NvrRecord.REASON_CHOICES if c[0] not in ("awal", NvrRecord.REASON_AUTO)],
        initial=NvrRecord.REASON_ADD_CAMERA,
    )
    note = forms.CharField(label="Catatan", max_length=200, required=False)

    def __init__(self, *args, site, **kwargs):
        self.site = site
        super().__init__(*args, **kwargs)
        if site.channel_capacity:
            self.fields["channel_capacity"].initial = site.channel_capacity
        if site.camera_count is not None:
            self.fields["camera_count"].initial = site.camera_count

    def clean_sn(self):
        sn = normalize_sn(self.cleaned_data["sn"])
        if sn == self.site.nvr_sn:
            raise ValidationError("SN ini sudah terpasang di site ini.")
        other = Site.objects.filter(nvr_sn=sn, closed_on__isnull=True).exclude(pk=self.site.pk).first()
        if other:
            raise ValidationError(f"SN {sn} sudah terpasang di Router {other.router_number} ({other.name}).")
        return sn

    def clean(self):
        data = super().clean()
        cap, cams = data.get("channel_capacity"), data.get("camera_count")
        if cap is not None and cams is not None and cams > cap:
            self.add_error("camera_count", f"Jumlah kamera ({cams}) melebihi kapasitas {cap} kanal.")
        return data


class OperatorSiteForm(forms.ModelForm):
    """Edit terbatas untuk Operator: jumlah kamera, kapasitas kanal, keterangan."""

    class Meta:
        model = Site
        fields = ["camera_count", "channel_capacity", "notes"]
        widgets = {"camera_count": forms.NumberInput(attrs={"class": "m"})}


class CloseSiteForm(forms.Form):
    reason = forms.ChoiceField(label="Alasan penutupan", choices=[("", "Pilih alasan")] + Site.CLOSE_REASONS)
    closed_on = forms.DateField(label="Tanggal tutup", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date", "class": "m"}))
    note = forms.CharField(label="Catatan", max_length=200, required=False)
    confirm = forms.BooleanField(label="Saya paham site ini tidak lagi dipantau sampai dipulihkan.")

    def clean_closed_on(self):
        from django.utils import timezone

        d = self.cleaned_data["closed_on"]
        if d > timezone.localdate():
            raise ValidationError("Tanggal tutup tidak boleh di masa depan.")
        return d

    def clean(self):
        data = super().clean()
        if data.get("reason") == "lainnya" and len((data.get("note") or "").strip()) < 5:
            self.add_error("note", "Untuk alasan Lainnya, tulis catatan singkat.")
        return data


class ReasonAddForm(forms.Form):
    from .models import REVIEW_DAY_CHOICES

    label = forms.CharField(label="Nama alasan", max_length=60)
    default_review_days = forms.TypedChoiceField(label="Tinjau ulang default", choices=REVIEW_DAY_CHOICES,
                                                 coerce=int, initial=7)
    excluded = forms.BooleanField(label="Kecualikan dari hitungan Offline", required=False, initial=True)

    def clean_label(self):
        from .models import OfflineReason

        label = " ".join(self.cleaned_data["label"].split())
        if len(label) < 3:
            raise ValidationError("Nama alasan minimal 3 huruf.")
        if OfflineReason.objects.filter(label__iexact=label).exists():
            raise ValidationError(f'Alasan "{label}" sudah ada.')
        return label


class UserAddForm(forms.Form):
    from .roles import ROLES

    full_name = forms.CharField(label="Nama lengkap", max_length=150)
    username = forms.CharField(label="Username", max_length=150)
    role = forms.ChoiceField(label="Role", choices=ROLES, initial="Viewer")

    def clean_full_name(self):
        name = " ".join(self.cleaned_data["full_name"].split())
        if len(name) < 3:
            raise ValidationError("Isi nama lengkap.")
        return name

    def clean_username(self):
        from django.contrib.auth import get_user_model

        # Bebas, huruf besar/kecil dipertahankan; unik tanpa membedakan besar/kecil.
        un = self.cleaned_data["username"].strip()
        if not un:
            raise ValidationError("Isi username.")
        if get_user_model().objects.filter(username__iexact=un).exists():
            raise ValidationError(f"Username {un} sudah dipakai.")
        return un


class MaintenanceForm(forms.Form):
    """Catat maintenance. Bisa dikaitkan ke kejadian offline 14 hari terakhir di site ini."""

    done_on = forms.DateField(label="Tanggal", widget=forms.DateInput(attrs={"type": "date", "class": "m"}, format="%Y-%m-%d"))
    done_time = forms.TimeField(label="Jam", widget=forms.TimeInput(attrs={"type": "time", "class": "m"}, format="%H:%M"))
    kind = forms.ChoiceField(label="Jenis maintenance", choices=Maintenance.KIND_CHOICES)
    technician = forms.CharField(label="Teknisi", max_length=60, required=False,
                                 widget=forms.TextInput(attrs={"placeholder": "Nama teknisi"}))
    note = forms.CharField(label="Catatan", max_length=300, required=False,
                           widget=forms.TextInput(attrs={"placeholder": "Contoh: ganti adaptor NVR"}))
    offline_event = forms.TypedChoiceField(label="Kaitkan dengan kejadian offline", required=False,
                                           coerce=int, empty_value=None)

    def __init__(self, *args, site, **kwargs):
        self.site = site
        super().__init__(*args, **kwargs)
        now = timezone.localtime()
        self.fields["done_on"].initial = now.date()
        self.fields["done_time"].initial = now.strftime("%H:%M")
        events = OfflineEvent.objects.filter(site=site, started_at__gte=timezone.now() - timedelta(days=14))[:20]
        choices = [("", "Tidak dikaitkan")]
        for e in events:
            start = timezone.localtime(e.started_at)
            end = timezone.localtime(e.ended_at).strftime("%H.%M") if e.ended_at else "sekarang"
            choices.append((e.pk, f"{start:%d-%m-%Y %H.%M} – {end}"))
        self.fields["offline_event"].choices = choices
        if len(choices) == 1:
            self.fields["offline_event"].help_text = "Tidak ada kejadian offline 14 hari terakhir."

    def clean(self):
        data = super().clean()
        d, t = data.get("done_on"), data.get("done_time")
        if d and t:
            when = datetime.combine(d, t, tzinfo=timezone.get_current_timezone())
            if when > timezone.now() + timedelta(minutes=5):
                self.add_error("done_on", "Waktu maintenance tidak boleh di masa depan.")
            data["done_at"] = when
        pk = data.get("offline_event")
        data["event"] = OfflineEvent.objects.filter(pk=pk, site=self.site).first() if pk else None
        return data
