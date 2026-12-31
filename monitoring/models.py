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
    """' SN : af147 ' -> 'AF147'. Awalan 'SN:' dari sheet dibuang."""
    raw = re.sub(r"^\s*S/?N\s*:\s*", "", value or "", flags=re.I)
    return raw.strip().upper().replace(" ", "")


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
        "Alamat publik", max_length=120, blank=True,
        help_text="IP publik dan port web NVR yang dicek otomatis, mis. 203.0.113.10:3881. "
                  "Dipakai untuk mencocokkan status.",
    )
    nvr_sn = models.CharField("SN NVR", max_length=40, blank=True)
    channel_capacity = models.PositiveSmallIntegerField(
        "Kapasitas kanal", choices=CHANNEL_CHOICES, null=True, blank=True
    )
    camera_count = models.PositiveSmallIntegerField("Jumlah kamera", null=True, blank=True)
    # Uji coba live view: port publik yang diteruskan router ke port video (RTSP 554) NVR.
    live_port = models.PositiveIntegerField("Port video publik (uji coba live)", null=True, blank=True)
    # True: live_port adalah port SDK Hikvision (port iVMS, 8000 + router), video lewat SDK resmi.
    live_sdk = models.BooleanField("Video lewat port iVMS (SDK)", default=False)
    is_active = models.BooleanField(
        "Aktif dipantau", default=True,
        help_text="Matikan untuk site seperti unit hilang. Site nonaktif tidak dihitung Offline.",
    )
    inactive_reason = models.CharField("Alasan nonaktif", max_length=120, blank=True)
    # Membedakan "offline" (pernah online lalu mati) dengan "belum terpasang".
    INSTALL_AUTO, INSTALL_NOT, INSTALL_YES = "", "belum", "terpasang"
    INSTALL_CHOICES = [
        (INSTALL_AUTO, "Otomatis dari riwayat online"),
        (INSTALL_NOT, "Belum terpasang"),
        (INSTALL_YES, "Sudah terpasang"),
    ]
    install_state = models.CharField(
        "Status pemasangan", max_length=10, choices=INSTALL_CHOICES, default=INSTALL_AUTO, blank=True,
        help_text="Otomatis: site yang belum pernah online sejak dipantau dan SN-nya kosong dianggap Belum "
                  "terpasang. Pilih Belum terpasang untuk outlet yang memang belum dipasang walau SN sudah "
                  "diisi; tanda ini hilang sendiri saat NVR online pertama kali.",
    )
    first_online_at = models.DateTimeField("Pertama terlihat online", null=True, blank=True)
    notes = models.CharField("Keterangan", max_length=200, blank=True)
    channel_check = models.BooleanField(
        "Pantau kamera per kanal", default=False,
        help_text="Uji coba: server membaca status tiap kanal dari NVR Hikvision tiap 5 menit "
                  "memakai akun lihat-saja 'monitor' di NVR.",
    )
    source = models.CharField(
        "Asal data", max_length=10, default="manual",
        choices=[("manual", "Tambah manual"), ("import", "Impor sheet")],
    )
    # Tutup permanen (arsip): site keluar dari target dan hitungan dashboard.
    closed_on = models.DateField("Tanggal tutup", null=True, blank=True)
    closed_reason = models.CharField("Alasan penutupan", max_length=30, blank=True)
    closed_note = models.CharField("Catatan penutupan", max_length=200, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    CLOSE_REASONS = [
        ("tutup", "Outlet tutup permanen"),
        ("kontrak", "Kontrak sewa berakhir"),
        ("pindah", "Pindah, diganti site baru"),
        ("lainnya", "Lainnya"),
    ]

    class Meta:
        ordering = ["router_number"]
        constraints = [
            # Site arsip (tutup permanen) tidak ikut: alamatnya boleh dipakai site baru.
            models.UniqueConstraint(
                fields=["nvr_host", "nvr_port"], condition=models.Q(closed_on__isnull=True),
                name="unique_nvr_target_active",
            ),
            models.UniqueConstraint(
                fields=["probe_target"], condition=~models.Q(probe_target="") & models.Q(closed_on__isnull=True),
                name="unique_probe_target_active",
            ),
        ]

    def __str__(self):
        return f"R{self.router_number} {self.name}"

    # --- turunan -----------------------------------------------------------

    @property
    def is_archived(self):
        return self.closed_on is not None

    @property
    def closed_reason_label(self):
        return dict(self.CLOSE_REASONS).get(self.closed_reason, self.closed_reason)

    def has_history(self):
        """Riwayat yang membuat site tidak boleh dihapus permanen."""
        return (
            self.source == "import"
            or self.nvr_history.exclude(reason="awal").exists()
            or self.offline_notes.exists()
            or self.maintenance.exists()
        )

    @property
    def target(self):
        return f"{self.nvr_host}:{self.nvr_port}"

    @property
    def live_view_url(self):
        """Alamat web NVR tanpa kredensial. Operator login di halaman NVR.

        Memakai alamat publik (alamat probe, IP publik:port) agar bisa dibuka dari luar
        jaringan outlet. IP lokal NVR hanya dipakai jika alamat probe belum diisi.
        """
        if self.probe_target:
            return f"http://{self.probe_target}/"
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

    def _conflict(self, include_archived=False, **lookup):
        """Site lain dengan nilai yang sama. Site arsip diabaikan kecuali include_archived."""
        qs = Site.objects.filter(**lookup)
        if not include_archived:
            qs = qs.filter(closed_on__isnull=True)
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        return qs.first()

    def conflicts(self):
        """Bentrok jika site ini diaktifkan lagi (dipakai saat Pulihkan dari arsip)."""
        out = []
        other = self._conflict(nvr_host=self.nvr_host, nvr_port=self.nvr_port)
        if other:
            out.append(f"IP {self.target} sudah dipakai Router {other.router_number} ({other.name})")
        if self.probe_target:
            other = self._conflict(probe_target=self.probe_target)
            if other:
                out.append(f"alamat publik {self.probe_target} sudah dipakai Router {other.router_number} ({other.name})")
        if self.nvr_sn:
            other = self._conflict(nvr_sn=self.nvr_sn)
            if other:
                out.append(f"SN {self.nvr_sn} sudah terpasang di Router {other.router_number} ({other.name})")
        return out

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

        if self.router_number:
            other = self._conflict(router_number=self.router_number, include_archived=True)
            if other:
                errors["router_number"] = (
                    f"Nomor router {self.router_number} sudah dipakai {other.name or other.site_id}"
                    + (" (arsip)." if other.is_archived else ".")
                )

        if self.nvr_host and self.nvr_port and "nvr_host" not in errors:
            other = self._conflict(nvr_host=self.nvr_host, nvr_port=self.nvr_port)
            if other:
                errors["nvr_host"] = f"IP {self.target} sudah dipakai Router {other.router_number} ({other.name})."

        try:
            self.probe_target = normalize_probe_target(self.probe_target)
        except ValueError:
            errors["probe_target"] = "Format alamat publik harus IP:port, mis. 203.0.113.10:3881."
        if self.probe_target and "probe_target" not in errors:
            other = self._conflict(probe_target=self.probe_target)
            if other:
                errors["probe_target"] = (f"Alamat probe {self.probe_target} sudah dipakai "
                                          f"Router {other.router_number} ({other.name}).")

        if self.nvr_sn:
            other = self._conflict(nvr_sn=self.nvr_sn)
            if other:
                errors["nvr_sn"] = f"SN {self.nvr_sn} sudah terpasang di Router {other.router_number} ({other.name})."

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
    REASON_AUTO = "otomatis"
    REASON_CHOICES = [
        ("awal", "Data awal / impor"),
        (REASON_AUTO, "Terdeteksi otomatis dari NVR"),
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
        ("close", "Tutup permanen"),
        ("restore", "Pulihkan site"),
        ("delete", "Hapus permanen"),
        ("note", "Catatan offline"),
        ("reason", "Alasan offline"),
        ("maintenance", "Maintenance"),
        ("user", "Pengguna"),
        ("channel", "Nama kanal"),
        ("nvr_sn", "SN NVR otomatis"),
        ("monitor", "Akun monitor NVR"),
        ("camera_swap", "Ganti kamera"),
        ("export", "Ekspor laporan"),
        ("camera_fill", "Data kamera otomatis"),
        ("channel_auto", "Kanal NVR otomatis"),
        ("nvr_login", "Login ulang NVR"),
        ("stream_codec", "Codec stream NVR"),
        ("hik_code", "Kode Hik-Connect"),
        ("backup", "Backup database"),
        ("hdd_test", "Tes hardisk"),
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


REVIEW_DAY_CHOICES = [(n, f"+{n} hari") for n in (1, 3, 7, 14, 30, 90)]


class OfflineReason(models.Model):
    """Pilihan alasan offline. Diatur Admin; tidak dihapus, hanya dinonaktifkan."""

    code = models.SlugField(max_length=40, unique=True)
    label = models.CharField("Nama alasan", max_length=60, unique=True)
    excluded = models.BooleanField(
        "Dikecualikan dari Offline", default=True,
        help_text="Site dengan alasan ini masuk kartu Offline diketahui.",
    )
    default_review_days = models.PositiveSmallIntegerField(
        "Tinjau ulang default", choices=REVIEW_DAY_CHOICES, default=7
    )
    is_active = models.BooleanField(default=True)
    is_locked = models.BooleanField(default=False, help_text="Alasan wajib (Lainnya), tidak bisa diubah nama atau dinonaktifkan.")
    order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.label


class OfflineNote(models.Model):
    """Catatan kenapa site offline. Satu catatan aktif per site; sisanya riwayat."""

    CLOSE_CHOICES = [
        ("online", "Ditutup otomatis, NVR online lagi"),
        ("replaced", "Diganti catatan baru"),
        ("removed", "Dihapus"),
        ("archived", "Site ditutup permanen"),
    ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="offline_notes")
    reason = models.ForeignKey(OfflineReason, on_delete=models.PROTECT, related_name="notes")
    note = models.CharField("Catatan", max_length=300, blank=True)
    review_on = models.DateField("Tinjau ulang pada")
    created_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    close_reason = models.CharField(max_length=10, choices=CLOSE_CHOICES, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["site"], condition=models.Q(closed_at__isnull=True), name="one_open_note_per_site"
            ),
        ]

    def __str__(self):
        return f"{self.site} · {self.reason}"

    def is_expired(self, today=None):
        today = today or timezone.localdate()
        return self.review_on < today


class OfflineEvent(models.Model):
    """
    Satu kejadian offline: site turun lalu pulih. Direkam perintah catat_offline
    dari riwayat probe Prometheus (kedipan satu sampel diabaikan).
    """

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="offline_events")
    started_at = models.DateTimeField("Mulai offline", db_index=True)
    ended_at = models.DateTimeField("Pulih", null=True, blank=True)
    # True jika gangguan sudah berlangsung sebelum data tertua yang bisa dibaca.
    start_unknown = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-started_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["site", "started_at"], name="unique_offline_event_start"),
        ]

    def __str__(self):
        return f"{self.site} · {self.started_at:%Y-%m-%d %H:%M}"

    def duration(self, now=None):
        return (self.ended_at or now or timezone.now()) - self.started_at


class Maintenance(models.Model):
    """Catatan pekerjaan maintenance di sebuah site."""

    KIND_CHOICES = [
        ("perbaikan", "Perbaikan"),
        ("cek_rutin", "Cek rutin"),
        ("ganti_hdd", "Ganti HDD"),
        ("kamera", "Ganti/tambah kamera"),
        ("jaringan", "Kabel/jaringan"),
        ("lainnya", "Lainnya"),
    ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="maintenance")
    done_at = models.DateTimeField("Waktu maintenance", default=timezone.now, db_index=True)
    kind = models.CharField("Jenis maintenance", max_length=20, choices=KIND_CHOICES, default="perbaikan")
    technician = models.CharField("Teknisi", max_length=60, blank=True)
    note = models.CharField("Catatan", max_length=300, blank=True)
    offline_event = models.ForeignKey(
        OfflineEvent, null=True, blank=True, on_delete=models.SET_NULL, related_name="maintenance",
        verbose_name="Terkait kejadian offline",
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-done_at", "-id"]

    def __str__(self):
        return f"{self.site} · {self.get_kind_display()} {self.done_at:%Y-%m-%d}"


class RecorderRun(models.Model):
    """Jejak setiap kali catat_offline berjalan, untuk jendela baca berikutnya dan info di halaman History."""

    at = models.DateTimeField(default=timezone.now, db_index=True)
    source = models.CharField(max_length=20)
    window_start = models.DateTimeField()
    ok = models.BooleanField(default=True)
    created = models.PositiveIntegerField(default=0)
    closed = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-at", "-id"]


class UserSecurity(models.Model):
    """Data keamanan login per akun: wajib ganti password dan kunci setelah salah password."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="security")
    must_change_password = models.BooleanField(default=False)
    failed_logins = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    # Tampilan: "" = ikut pengaturan laptop/HP, "light" = terang, "dark" = gelap.
    theme = models.CharField(max_length=5, blank=True, default="", choices=[("", "Ikut perangkat"), ("light", "Terang"), ("dark", "Gelap")])

    def is_locked(self, now=None):
        return bool(self.locked_until and self.locked_until > (now or timezone.now()))

    @classmethod
    def for_user(cls, user):
        obj, _ = cls.objects.get_or_create(user=user)
        return obj


class UserActivity(models.Model):
    """Log aktivitas akun (login, gagal login, logout). Perubahan data site ada di AuditLog."""

    KIND_CHOICES = [
        ("login", "Login"),
        ("failed", "Login gagal"),
        ("locked", "Ditolak, akun terkunci"),
        ("logout", "Logout"),
        ("password", "Ganti password"),
    ]

    at = models.DateTimeField(default=timezone.now, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    # Kosong = username yang diketik tidak terdaftar.
    username = models.CharField(max_length=150, blank=True, default="")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    ip = models.GenericIPAddressField("Alamat IP", null=True, blank=True)
    browser = models.CharField(max_length=40, blank=True, default="")
    device = models.CharField(max_length=80, blank=True, default="")
    user_agent = models.CharField(max_length=300, blank=True, default="")
    device_id = models.CharField(max_length=32, blank=True, default="")
    new_device = models.BooleanField(default=False)
    count = models.PositiveIntegerField(default=1, help_text="Jumlah percobaan gagal yang digabung.")

    class Meta:
        ordering = ["-at", "-id"]
        indexes = [models.Index(fields=["user", "kind", "device_id"], name="activity_user_device")]

    def __str__(self):
        return f"{self.at:%Y-%m-%d %H:%M} {self.username or '?'} {self.kind}"

    @property
    def device_code(self):
        """Kode pendek untuk dibaca orang, mis. 4F2A-91."""
        return f"{self.device_id[:4]}-{self.device_id[4:6]}".upper() if self.device_id else ""


class ChannelPoll(models.Model):
    """Hasil baca terakhir status kanal satu NVR (uji coba kamera per kanal)."""

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="channel_poll")
    checked_at = models.DateTimeField()
    ok = models.BooleanField(default=False)
    error = models.CharField(max_length=200, blank=True)
    # Setelah login ditolak NVR, jeda dulu supaya IP server tidak dikunci NVR.
    retry_after = models.DateTimeField(null=True, blank=True)
    # Identitas NVR yang terbaca dari /ISAPI/System/deviceInfo.
    nvr_serial = models.CharField(max_length=80, blank=True)
    nvr_model = models.CharField(max_length=60, blank=True)
    serial_at = models.DateTimeField(null=True, blank=True)
    # SN baru yang baru terbaca sekali; menunggu konfirmasi baca berikutnya.
    pending_serial = models.CharField(max_length=40, blank=True)
    # Alamat ISAPI yang berhasil dipakai untuk membaca info kamera lewat NVR
    # ("" = belum dicoba, "-" = tidak ada yang berhasil; dicoba lagi besok).
    camera_info_path = models.CharField(max_length=120, blank=True)
    camera_info_at = models.DateTimeField(null=True, blank=True)


class CameraFill(models.Model):
    """Pengambilan otomatis data kamera untuk site yang datanya belum lengkap.

    Dipakai untuk NVR baru dan NVR yang offline sejak website dibuat: begitu NVR terlihat
    online, server membaca kanal dan kamera lewat akun monitor, dengan coba ulang bila gagal.
    """

    WAITING, TRYING, DONE, NEED_ACCOUNT, FAILED = "waiting", "trying", "done", "need_account", "failed"
    STATES = [
        (WAITING, "Menunggu NVR online"),
        (TRYING, "Sedang diambil"),
        (DONE, "Selesai"),
        (NEED_ACCOUNT, "Akun monitor belum ada di NVR"),
        (FAILED, "Gagal setelah beberapa percobaan"),
    ]

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="camera_fill")
    state = models.CharField(max_length=14, choices=STATES, default=WAITING)
    attempts = models.PositiveSmallIntegerField(default=0)
    online_at = models.DateTimeField(null=True, blank=True, help_text="Kapan NVR terlihat online (awal pengambilan).")
    next_try_at = models.DateTimeField(null=True, blank=True)
    last_try_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=200, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)
    # Admin sengaja mematikan "Pantau kamera per kanal": jangan dinyalakan lagi otomatis.
    opted_out = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.site} · {self.get_state_display()}"


class ChannelStatus(models.Model):
    """Status terakhir satu kanal kamera di NVR."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="channels")
    channel = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=80, blank=True)
    camera_ip = models.CharField(max_length=60, blank=True)
    protocol = models.CharField(max_length=20, blank=True)
    online = models.BooleanField(default=False)
    detail = models.CharField(max_length=40, blank=True)
    since = models.DateTimeField(help_text="Sejak kapan status online/mati ini berlaku.")
    checked_at = models.DateTimeField()
    # Identitas kamera yang dibaca lewat NVR (baca-saja).
    camera_serial = models.CharField(max_length=80, blank=True)
    camera_model = models.CharField(max_length=60, blank=True)
    camera_firmware = models.CharField(max_length=60, blank=True)
    camera_info_at = models.DateTimeField(null=True, blank=True)
    # Serial baru yang baru terbaca sekali; menunggu konfirmasi baca berikutnya.
    pending_serial = models.CharField(max_length=80, blank=True)
    # Status rekam di NVR (lihat rekaman.py). "" = belum pernah dicek.
    rec_state = models.CharField(max_length=14, blank=True, default="")
    rec_mode = models.CharField(max_length=40, blank=True, default="")
    rec_since = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["site", "channel"]
        constraints = [models.UniqueConstraint(fields=["site", "channel"], name="unique_site_channel")]


class ChannelEvent(models.Model):
    """Riwayat kamera mati per kanal."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="channel_events")
    channel = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=80, blank=True)
    detail = models.CharField(max_length=40, blank=True)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    # Terakhir terlihat online (cek sebelumnya). Kamera putus di antara waktu ini dan started_at;
    # dipakai untuk mencari rekaman 30 detik terakhir di NVR.
    last_seen_at = models.DateTimeField(null=True, blank=True)
    # Notifikasi Telegram: kapan "kamera mati" dan "kamera pulih" terkirim.
    alert_sent_at = models.DateTimeField(null=True, blank=True)
    recovery_sent_at = models.DateTimeField(null=True, blank=True)
    # True = tidak dikirim (kejadian lama sebelum notifikasi aktif, atau saat bot belum diatur).
    notify_skip = models.BooleanField(default=False)

    def duration(self, now=None):
        return (self.ended_at or now or timezone.now()) - self.started_at

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["site", "-started_at"])]


class ChannelSnapshot(models.Model):
    """Gambar terakhir satu kanal saat kamera masih hidup (sub-stream, diambil tiap ~10 menit).

    Hanya satu gambar per kanal yang disimpan (selalu ditimpa yang terbaru). Saat kamera mati,
    gambar ini ditampilkan di kartu kanal supaya teknisi tahu titik mana yang mati.
    """

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="channel_snapshots")
    channel = models.PositiveSmallIntegerField()
    image = models.BinaryField()
    taken_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["site", "channel"], name="unique_site_channel_snapshot")]


class NvrOutage(models.Model):
    """NVR (seluruh site) tidak bisa dihubungi server, dari hasil cek_kanal.

    Dipakai untuk gambar terakhir dan rekaman 30 detik terakhir tiap kanal saat site offline.
    Tidak dihitung sebagai kamera mati (tidak masuk Riwayat kamera mati atau notifikasi kamera).
    """

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="nvr_outages")
    started_at = models.DateTimeField()
    # Terakhir NVR berhasil dibaca; NVR terputus di antara waktu ini dan started_at.
    last_seen_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["site", "-started_at"])]


class ChannelClip(models.Model):
    """Rekaman 30 detik sebelum kamera mati (event) atau sebelum NVR offline (outage + channel),
    diambil dari HDD NVR hanya saat tombolnya diklik.

    Disimpan supaya klik berikutnya tidak mengunduh ulang dari NVR; dibuang setelah 30 hari.
    """

    event = models.OneToOneField(ChannelEvent, on_delete=models.CASCADE, related_name="clip", null=True, blank=True)
    outage = models.ForeignKey(NvrOutage, on_delete=models.CASCADE, related_name="clips", null=True, blank=True)
    channel = models.PositiveSmallIntegerField(default=0)
    video = models.BinaryField()
    clip_start = models.DateTimeField()
    clip_end = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["outage", "channel"], name="unique_outage_channel_clip")]


class ChannelAlias(models.Model):
    """Nama kanal yang diberi di CMS (mis. CH1 = Kasir). Tidak mengubah apa pun di NVR."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="channel_aliases")
    channel = models.PositiveSmallIntegerField()
    name = models.CharField(max_length=40)

    class Meta:
        ordering = ["site", "channel"]
        constraints = [models.UniqueConstraint(fields=["site", "channel"], name="unique_site_channel_alias")]


class CameraRecord(models.Model):
    """Riwayat kamera di satu kanal, dari SN yang terbaca lewat NVR."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="camera_records")
    channel = models.PositiveSmallIntegerField()
    serial = models.CharField(max_length=80)
    model = models.CharField(max_length=60, blank=True)
    previous_serial = models.CharField(max_length=80, blank=True)
    installed_at = models.DateTimeField()
    removed_at = models.DateTimeField(null=True, blank=True)
    # False = SN pertama yang terbaca (data awal), bukan pergantian.
    is_swap = models.BooleanField(default=False)

    class Meta:
        ordering = ["-installed_at"]
        indexes = [models.Index(fields=["site", "channel", "-installed_at"])]


class NvrTempLogin(models.Model):
    """Akun NVR sementara (mis. admin) untuk satu site, dipakai saat akun monitor belum ada di NVR.

    Diisi Admin lewat "Login ulang NVR" hanya jika akun monitor gagal dibuat. Password disimpan
    terenkripsi (lihat nvr_login.py), tidak pernah ditampilkan atau dicatat di log/audit.
    Dihapus otomatis begitu akun monitor bisa login lagi di NVR ini.
    """

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="nvr_temp_login")
    username = models.CharField(max_length=32)
    password_enc = models.TextField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)
    last_ok_at = models.DateTimeField(null=True, blank=True)
    # Kapan akun monitor terakhir dicoba lagi (untuk kembali otomatis ke akun monitor).
    monitor_checked_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.site} · akun sementara {self.username}"


class HikConnectStatus(models.Model):
    """Status Hik-Connect (Akses Platform) NVR, dibaca server dari /ISAPI/System/Network/EZVIZ.

    Hanya status yang disimpan: aktif atau tidak, alamat server, dan terdaftar (online) atau tidak.
    Kode verifikasi Hik-Connect tidak dibaca dan tidak disimpan.
    """

    ONLINE, OFFLINE, DISABLED, NO_ACCESS, UNSUPPORTED = "online", "offline", "disabled", "no_access", "unsupported"
    STATES = [
        (ONLINE, "Online"),
        (OFFLINE, "Offline"),
        (DISABLED, "Tidak diaktifkan"),
        (NO_ACCESS, "Akun monitor tidak punya izin"),
        (UNSUPPORTED, "Tidak didukung NVR"),
    ]

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="hik_connect")
    state = models.CharField(max_length=12, choices=STATES)
    server = models.CharField(max_length=120, blank=True)
    since = models.DateTimeField(help_text="Sejak kapan status ini berlaku.")
    checked_at = models.DateTimeField()

    def __str__(self):
        return f"{self.site} · Hik-Connect {self.get_state_display()}"


class HikConnectEvent(models.Model):
    """Riwayat Hik-Connect offline (NVR aktif Hik-Connect tapi tidak terdaftar ke server)."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="hik_connect_events")
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    def duration(self, now=None):
        return (self.ended_at or now or timezone.now()) - self.started_at

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["site", "-started_at"])]


class RecordingStatus(models.Model):
    """Kondisi hardisk NVR dan kapan status rekam tiap kanal terakhir dicek (baca-saja, lihat rekaman.py)."""

    NORMAL, MISSING, ERROR, UNFORMATTED, READONLY = "normal", "missing", "error", "unformatted", "readonly"
    NO_ACCESS, UNSUPPORTED, UNKNOWN = "no_access", "unsupported", "unknown"
    STATES = [
        (NORMAL, "Normal"),
        (MISSING, "Tidak terbaca"),
        (ERROR, "Rusak (error)"),
        (UNFORMATTED, "Belum diformat"),
        (READONLY, "Hanya bisa dibaca"),
        (NO_ACCESS, "Akun monitor belum punya izin di NVR ini"),
        (UNSUPPORTED, "Tidak didukung NVR"),
        (UNKNOWN, "Jawaban NVR tidak dikenali"),
    ]
    PROBLEMS = (MISSING, ERROR, UNFORMATTED, READONLY)

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="recording")
    hdd_state = models.CharField(max_length=12, choices=STATES)
    hdd_since = models.DateTimeField(help_text="Sejak kapan kondisi hardisk ini berlaku.")
    # Masalah yang baru terbaca sekali; menunggu konfirmasi baca berikutnya.
    pending_state = models.CharField(max_length=12, blank=True, default="")
    # [{"id", "status", "state", "capacity_mb", "free_mb"}]
    hdds = models.JSONField(default=list, blank=True)
    checked_at = models.DateTimeField()
    rec_checked_at = models.DateTimeField(null=True, blank=True)
    # Akun monitor ditolak di alamat ini: jangan dicoba lagi sebelum waktu ini.
    next_try_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.site} · hardisk {self.get_hdd_state_display()}"

    @property
    def hdd_problem(self):
        return self.hdd_state in self.PROBLEMS


class HddEvent(models.Model):
    """Riwayat hardisk NVR bermasalah."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="hdd_events")
    state = models.CharField(max_length=12, choices=RecordingStatus.STATES)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    def duration(self, now=None):
        return (self.ended_at or now or timezone.now()) - self.started_at

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["site", "-started_at"])]


class HddSmart(models.Model):
    """Data S.M.A.R.T. hardisk NVR yang terakhir terbaca (lihat smart.py)."""

    OK, NO_ACCESS, UNSUPPORTED, UNKNOWN, FAILED = "ok", "no_access", "unsupported", "unknown", "failed"
    REJECTED = "rejected"
    STATES = [
        (OK, "Terbaca"),
        (NO_ACCESS, "Akun yang dipakai tidak punya izin membaca detail hardisk di NVR ini"),
        (UNSUPPORTED, "NVR ini tidak menyediakan detail hardisk"),
        (UNKNOWN, "NVR tidak memberi data detail hardisk yang bisa dibaca"),
        (FAILED, "NVR tidak bisa dihubungi saat membaca detail hardisk"),
        (REJECTED, "Password admin yang tersimpan di server ditolak NVR ini"),
    ]

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="smart")
    state = models.CharField(max_length=12, choices=STATES)
    tried_at = models.DateTimeField()
    # Kapan data di bawah ini berhasil dibaca; null = belum pernah.
    read_at = models.DateTimeField(null=True, blank=True)
    hdd_id = models.CharField(max_length=8, blank=True, default="")
    temperature = models.PositiveSmallIntegerField(null=True, blank=True)
    power_on_days = models.PositiveIntegerField(null=True, blank=True)
    self_eval = models.CharField(max_length=20, blank=True, default="")
    all_eval = models.CharField(max_length=20, blank=True, default="")
    test_state = models.CharField(max_length=30, blank=True, default="")
    test_percent = models.IntegerField(null=True, blank=True)
    # [{"id", "value", "worst", "threshold", "raw"}]
    attributes = models.JSONField(default=list, blank=True)

    def __str__(self):
        return f"{self.site} · S.M.A.R.T. {self.get_state_display()}"


class HddSample(models.Model):
    """Jumlah sektor rusak per hari, untuk melihat apakah bertambah."""

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="hdd_samples")
    day = models.DateField()
    sectors = models.PositiveIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["site", "day"], name="hddsample_site_day")]


class HddTest(models.Model):
    """Riwayat tes hardisk yang dimulai dari website."""

    SHORT, EXPANDED = "short", "expanded"
    KINDS = [(SHORT, "Tes singkat"), (EXPANDED, "Tes lengkap")]
    RUNNING, PASSED, FAILED, ABORTED, UNREAD = "running", "passed", "failed", "aborted", "unread"
    STATUSES = [(RUNNING, "Berjalan"), (PASSED, "Lulus"), (FAILED, "Gagal"), (ABORTED, "Dibatalkan"),
                (UNREAD, "Hasil tidak terbaca")]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="hdd_tests")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=10, choices=KINDS)
    status = models.CharField(max_length=10, choices=STATUSES, default=RUNNING)
    percent = models.IntegerField(null=True, blank=True)
    # NVR sudah pernah melaporkan tes ini berjalan, jadi hasil berikutnya pasti milik tes ini.
    seen_running = models.BooleanField(default=False)
    started_at = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at", "-id"]


class FeatureScope(models.Model):
    """Site mana yang memakai fitur yang diaktifkan bertahap: "semua" atau nomor router dipisah koma."""

    name = models.CharField(max_length=30, unique=True)
    routers = models.TextField(blank=True, default="")

    def __str__(self):
        return f"{self.name}: {self.routers or '-'}"
