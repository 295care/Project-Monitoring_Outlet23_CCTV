from django import forms
from django.core.exceptions import ValidationError

from .models import CHANNEL_CHOICES, NvrRecord, Site, normalize_sn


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
            "camera_count", "channel_capacity", "is_active", "inactive_reason", "notes",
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
        self.fields["name"].required = True

    def clean_nvr_sn(self):
        return normalize_sn(self.cleaned_data.get("nvr_sn"))

    def clean(self):
        data = super().clean()
        router = data.get("router_number")
        if not self.instance.pk and router:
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
        choices=[c for c in NvrRecord.REASON_CHOICES if c[0] != "awal"],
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
        other = Site.objects.filter(nvr_sn=sn).exclude(pk=self.site.pk).first()
        if other:
            raise ValidationError(f"SN {sn} sudah terpasang di {other}.")
        return sn

    def clean(self):
        data = super().clean()
        cap, cams = data.get("channel_capacity"), data.get("camera_count")
        if cap is not None and cams is not None and cams > cap:
            self.add_error("camera_count", f"Jumlah kamera ({cams}) melebihi kapasitas {cap} kanal.")
        return data
