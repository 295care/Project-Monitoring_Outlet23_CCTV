"""
Pengaturan Django untuk Dashboard CMS Outlet 23.

Semua nilai yang berbeda antar lingkungan (lokal, VPS) dibaca dari
environment variable. Lihat `.env.example` untuk daftar lengkapnya.
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name, default=None):
    value = os.environ.get(name)
    return default if value in (None, "") else value


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value in (None, ""):
        return default
    return value.strip().lower() in ("1", "true", "yes", "ya", "on")


def env_int(name, default):
    value = os.environ.get(name)
    return default if value in (None, "") else int(value)


def env_list(name, default=""):
    raw = env(name, default) or ""
    return [item.strip() for item in raw.replace(";", ",").split(",") if item.strip()]


# --- Inti Django -------------------------------------------------------------

DEBUG = env_bool("DJANGO_DEBUG", False)

SECRET_KEY = env("DJANGO_SECRET_KEY")
if not SECRET_KEY:
    if DEBUG:
        # Hanya untuk pengembangan lokal. Di VPS wajib diisi lewat env.
        SECRET_KEY = "dev-only-insecure-key-ganti-di-produksi"
    else:
        raise ImproperlyConfigured(
            "DJANGO_SECRET_KEY wajib diisi jika DJANGO_DEBUG tidak aktif."
        )

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", "")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "monitoring",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "monitoring.activity.DeviceCookieMiddleware",
    "monitoring.accounts.ForcePasswordChangeMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "monitoring.context_processors.roles",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# DB_ENGINE=sqlite (bawaan, untuk lokal) atau postgresql (untuk VPS).
DB_ENGINE = env("DB_ENGINE", "sqlite").lower()
if DB_ENGINE in ("postgres", "postgresql"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("POSTGRES_DB", "outlet23"),
            "USER": env("POSTGRES_USER", "outlet23"),
            # Kosong = tanpa password lewat socket lokal (peer auth), dipakai skrip deploy.
            "PASSWORD": env("POSTGRES_PASSWORD", ""),
            "HOST": env("POSTGRES_HOST", ""),
            "PORT": env("POSTGRES_PORT", ""),
            "CONN_MAX_AGE": env_int("POSTGRES_CONN_MAX_AGE", 60),
        }
    }
elif DB_ENGINE == "sqlite":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": Path(env("SQLITE_PATH", str(BASE_DIR / "db.sqlite3"))),
        }
    }
else:
    raise ImproperlyConfigured("DB_ENGINE harus 'sqlite' atau 'postgresql'.")

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
     "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "id"
TIME_ZONE = "Asia/Jakarta"  # WIB
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"

# --- Keamanan saat tidak DEBUG (VPS di belakang HTTPS) ----------------------

if not DEBUG:
    # Cookie hanya lewat HTTPS. Matikan sementara (0) hanya saat uji lewat http://IP
    # sebelum domain dan sertifikat siap, karena tanpa itu login tidak bisa.
    SESSION_COOKIE_SECURE = env_bool("DJANGO_SECURE_COOKIES", True)
    CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "same-origin"
    SECURE_SSL_REDIRECT = env_bool("DJANGO_SSL_REDIRECT", True)
    SECURE_HSTS_SECONDS = env_int("DJANGO_HSTS_SECONDS", 0)
    if env_bool("DJANGO_BEHIND_PROXY", False):
        SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

SESSION_COOKIE_AGE = env_int("DJANGO_SESSION_SECONDS", 12 * 3600)

# --- Sumber status (Prometheus) ---------------------------------------------
#
# STATUS_SOURCE=sample     -> data contoh, tidak menghubungi jaringan apa pun.
# STATUS_SOURCE=prometheus -> baca-saja dari Prometheus di PROMETHEUS_URL.

STATUS_SOURCE = env("STATUS_SOURCE", "sample")
if STATUS_SOURCE not in ("sample", "prometheus"):
    raise ImproperlyConfigured("STATUS_SOURCE harus 'sample' atau 'prometheus'.")

PROMETHEUS = {
    "URL": (env("PROMETHEUS_URL", "") or "").rstrip("/"),
    "USERNAME": env("PROMETHEUS_USERNAME", ""),
    "PASSWORD": env("PROMETHEUS_PASSWORD", ""),
    "TIMEOUT": float(env("PROMETHEUS_TIMEOUT", "5")),
    # Selector job blackbox yang mengecek web NVR, mis. job="blackbox-nvr".
    "JOB_SELECTOR": env("PROMETHEUS_JOB_SELECTOR", 'job="blackbox"'),
    # Interval scrape. Data lebih tua dari 2x interval dianggap kedaluwarsa.
    "SCRAPE_INTERVAL": env_int("PROMETHEUS_SCRAPE_INTERVAL", 60),
    "STALE_FACTOR": float(env("PROMETHEUS_STALE_FACTOR", "2")),
    # Nama alert gangguan NVR untuk kolom "Sejak" (activeAt dari /api/v1/alerts).
    # Boleh lebih dari satu, dipisah koma. PROMETHEUS_ALERT_NAME lama tetap dibaca.
    "ALERT_NAMES": env_list("PROMETHEUS_ALERT_NAMES", env("PROMETHEUS_ALERT_NAME", "")),
    # Label yang berisi ID site, jika file_sd sudah memakainya.
    "SITE_ID_LABEL": env("PROMETHEUS_SITE_ID_LABEL", "site_id"),
    # Label nomor router di target (cadangan pencocokan jika alamat berbeda), mis. "router".
    "ROUTER_LABEL": env("PROMETHEUS_ROUTER_LABEL", ""),
    # Label pengelompokan jumlah target, mis. "mode" untuk alert/observe.
    "GROUP_LABEL": env("PROMETHEUS_GROUP_LABEL", ""),
}

if STATUS_SOURCE == "prometheus" and not PROMETHEUS["URL"]:
    raise ImproperlyConfigured("PROMETHEUS_URL wajib diisi jika STATUS_SOURCE=prometheus.")

# Simulasi koneksi Prometheus putus pada data contoh (untuk uji tampilan).
SAMPLE_PROMETHEUS_DOWN = env_bool("SAMPLE_PROMETHEUS_DOWN", False)

# --- Menu History ---------------------------------------------------------------
# catat_offline pertama kali membaca mundur sejauh ini (sesuaikan dengan retensi Prometheus).
HISTORY_BACKFILL_DAYS = env_int("HISTORY_BACKFILL_DAYS", 15)
# Peringatan di halaman History jika catat_offline tidak berhasil jalan selama ini.
HISTORY_STALE_MINUTES = env_int("HISTORY_STALE_MINUTES", 30)

# --- Log aktivitas user ---------------------------------------------------------
# Catatan login lebih lama dari ini dihapus otomatis. Audit log perubahan data tidak dihapus.
ACTIVITY_LOG_DAYS = env_int("ACTIVITY_LOG_DAYS", 365)

# --- Aturan dashboard ---------------------------------------------------------

DASHBOARD_REFRESH_SECONDS = env_int("DASHBOARD_REFRESH_SECONDS", 30)
# Durasi gangguan: kuning >= WARN menit, merah >= CRIT menit.
DURATION_WARN_MINUTES = env_int("DURATION_WARN_MINUTES", 15)
DURATION_CRIT_MINUTES = env_int("DURATION_CRIT_MINUTES", 60)
# Panel "Kanal NVR hampir penuh": tampil jika sisa kanal <= nilai ini.
CHANNEL_NEAR_FULL_REMAINING = env_int("CHANNEL_NEAR_FULL_REMAINING", 0)

# --- Kamera per kanal dan notifikasi Telegram -------------------------------------
# Kamera dianggap mati (notifikasi dan History kamera) jika mati paling tidak selama ini.
CAMERA_ALERT_MINUTES = env_int("CAMERA_ALERT_MINUTES", 10)
# Alamat website untuk tautan di pesan Telegram, mis. https://cms23.example.com.
# Kosong = memakai alamat pertama DJANGO_CSRF_TRUSTED_ORIGINS.
PUBLIC_URL = (env("OUTLET23_PUBLIC_URL", "") or (CSRF_TRUSTED_ORIGINS[0] if CSRF_TRUSTED_ORIGINS else "")).rstrip("/")

# Jaringan tujuan probe yang disetujui. Format: CIDR[@router_minimal], dipisah koma.
# Contoh: "192.168.0.0/16, 172.16.0.0/16@156" artinya 172.16.x.x hanya untuk router >= 156.
APPROVED_NETWORKS = env_list("APPROVED_NETWORKS", "192.168.0.0/16,172.16.0.0/16@156")

# --- Backup database (deploy/outlet23-backup) ------------------------------------
# Folder hasil (milik root, aplikasi hanya membaca) dan folder permintaan dari website.
BACKUP_DIR = env("BACKUP_DIR", "/var/backups/outlet23")
BACKUP_REQUEST_DIR = env("BACKUP_REQUEST_DIR", "/var/lib/outlet23-backup/minta")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": env("DJANGO_LOG_LEVEL", "INFO")},
}
