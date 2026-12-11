"""
Inventaris site Outlet 23.

SQLite menyimpan inventaris dan pengaturan outlet. Status (online/offline)
dan waktu pengecekan tetap berasal dari Prometheus, tidak disimpan di sini.
Password NVR sengaja tidak punya kolom.
"""

import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from .networks import check_address, normalize_host

CHANNEL_CHOICES = [(4, "4 ch"), (8, "8 ch"), (16, "16 ch"), (32, "32 ch"), (64, "64 ch")]


def normalize_sn(value):
    return (value or "").strip().upper().replace(" ", "")


def normalize_probe_target(value):
    """'http://203.0.113.10:3881/' -> '203.0.113.10:3881'. Kosong tetap kosong."""
    raw = (value or "").strip()
    if not raw:
        return ""
    raw = re.sub(r"^[a-z]+://", "", raw, flags=re.I).rstrip("/")
    m = re.fullmatch(r"([A-Za-z0-9.\-]+):(\d{1,5})", raw)
    if not m or not 1 <= int(m.group(2)) <= 65535:
        raise ValueError(raw)
    return f"{m.group(1).lower()}:{int(m.group(2))}"


class Site(models.Model):
    site_id = models.CharField(
        "ID site", max_length=20, unique=True,
        help_text="Kunci tetap untuk mencocokkan target, mis. S23-031.",
    )
    name = models.CharField("Nama outlet", max_length=80)
    router_number = models.PositiveIntegerField(
        "Nomor router", unique=True, validators=[MinValueValidator(1)]
    )
    nvr_host = models.GenericIPAddressField("IP web NVR", protocol="IPv4")
    nvr_port = models.PositiveIntegerField(
        "Port web NVR", default=80,
        validators=[MinValueValidator(1), MaxValueValidator(65535)],
    )
    probe_target = models.CharField(
        "Alamat probe", max_length=120, blank=True,
        help_text="IP publik dan port yang dicek Prometheus, mis. 203.0.113.10:3881. "
                  "Dipakai untuk mencocokkan status.",
    )
    nvr_sn = models.CharField("SN NVR", max_length=40, blank=True)
    channel_capacity = models.PositiveSmallIntegerField(
        "Kapasitas kanal", choices=CHANNEL_CHOICES, null=True, blank=True
    )
    camera_count = models.PositiveSmallIntegerField("Jumlah kamera", null=True, blank=True)
    is_active = models.BooleanField(
        "Aktif dipantau", default=True,
        help_text="Matikan untuk site seperti unit hilang. Site nonaktif tidak dihitung Offline.",
    )
    inactive_reason = models.CharField("Alasan nonaktif", max_length=120, blank=True)
    notes = models.CharField("Keterangan", max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["router_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["nvr_host", "nvr_port"], name="unique_nvr_target"
            ),
            models.UniqueConstraint(
                fields=["probe_target"], condition=~models.Q(probe_target=""),
                name="unique_probe_target",
            ),
        ]

    def __str__(self):
        return f"R{self.router_number} {self.name}"

    # --- turunan -----------------------------------------------------------

    @property
    def target(self):
        return f"{self.nvr_host}:{self.nvr_port}"

    @property
    def live_view_url(self):
        """Alamat web NVR tanpa kredensial. Operator login di halaman NVR."""
        port = "" if self.nvr_port == 80 else f":{self.nvr_port}"
        return f"http://{self.nvr_host}{port}/"

    @property
    def channels_left(self):
        if self.channel_capacity is None or self.camera_count is None:
            return None
        return self.channel_capacity - self.camera_count

    @property
    def is_near_full(self):
        left = self.channels_left
        return left is not None and left <= settings.CHANNEL_NEAR_FULL_REMAINING

    # --- validasi ------------------------------------------------------------

    def clean(self):
        errors = {}
        self.name = (self.name or "").strip()
        self.site_id = (self.site_id or "").strip().upper()
        self.nvr_sn = normalize_sn(self.nvr_sn)

        if self.nvr_host:
            try:
                self.nvr_host = normalize_host(self.nvr_host)
            except ValueError:
                errors["nvr_host"] = "Alamat NVR harus berupa IPv4."
            else:
                problem = check_address(self.nvr_host, self.router_number)
                if problem:
                    errors["nvr_host"] = problem

        if self.nvr_host and self.nvr_port and "nvr_host" not in errors:
            dup = Site.objects.filter(nvr_host=self.nvr_host, nvr_port=self.nvr_port)
            if self.pk:
                dup = dup.exclude(pk=self.pk)
            other = dup.first()
            if other:
                errors["nvr_host"] = (
                    f"Alamat {self.target} sudah dipakai {other}."
                )

        try:
            self.probe_target = normalize_probe_target(self.probe_target)
        except ValueError:
            errors["probe_target"] = "Format alamat probe harus IP:port, mis. 203.0.113.10:3881."
        if self.probe_target and "probe_target" not in errors:
            other = Site.objects.filter(probe_target=self.probe_target)
            if self.pk:
                other = other.exclude(pk=self.pk)
            other = other.first()
            if other:
                errors["probe_target"] = f"Alamat probe {self.probe_target} sudah dipakai {other}."

        if self.nvr_sn:
            other = Site.objects.filter(nvr_sn=self.nvr_sn)
            if self.pk:
                other = other.exclude(pk=self.pk)
            other = other.first()
            if other:
                errors["nvr_sn"] = f"SN {self.nvr_sn} sudah terpasang di {other}."

        if (
            self.camera_count is not None
            and self.channel_capacity is not None
            and self.camera_count > self.channel_capacity
        ):
            errors["camera_count"] = (
                f"Jumlah kamera ({self.camera_count}) melebihi kapasitas "
                f"{self.channel_capacity} kanal. Catat pergantian NVR lebih dulu."
            )

        if not self.is_active and not self.inactive_reason.strip():
            errors["inactive_reason"] = "Isi alasan jika site dinonaktifkan."

        if errors:
            raise ValidationError(errors)


class NvrRecord(models.Model):
    """Riwayat NVR yang pernah terpasang di sebuah site."""

    REASON_ADD_CAMERA = "kapasitas"
    REASON_CHOICES = [
        ("awal", "Data awal / impor"),
        (REASON_ADD_CAMERA, "Penambahan kamera melebihi kapasitas"),
        ("rusak", "NVR rusak"),
        ("hilang", "Unit hilang"),
        ("lainnya", "Lainnya"),
    ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="nvr_history")
    sn = models.CharField("SN NVR", max_length=40, blank=True)
    channel_capacity = models.PositiveSmallIntegerField(
        "Kapasitas kanal", choices=CHANNEL_CHOICES, null=True, blank=True
    )
    camera_count = models.PositiveSmallIntegerField("Jumlah kamera", null=True, blank=True)
    reason = models.CharField("Alasan", max_length=20, choices=REASON_CHOICES, default="awal")
    note = models.CharField("Catatan", max_length=200, blank=True)
    installed_at = models.DateTimeField("Dipasang", default=timezone.now)
    removed_at = models.DateTimeField("Dilepas", null=True, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )

    class Meta:
        ordering = ["-installed_at", "-id"]

    def __str__(self):
        return f"{self.site} · {self.sn or 'tanpa SN'}"


class AuditLog(models.Model):
    """Catatan setiap perubahan inventaris, per akun."""

    ACTION_CHOICES = [
        ("create", "Tambah site"),
        ("update", "Edit site"),
        ("nvr_swap", "Ganti NVR"),
        ("import", "Impor"),
    ]

    at = models.DateTimeField(default=timezone.now, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    site = models.ForeignKey(Site, null=True, blank=True, on_delete=models.SET_NULL)
    summary = models.CharField(max_length=255)
    changes = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-at", "-id"]

    def __str__(self):
        return f"{self.at:%Y-%m-%d %H:%M} {self.summary}"
