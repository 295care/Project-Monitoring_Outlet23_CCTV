#!/usr/bin/env bash
# Pasang Dashboard CMS Outlet 23 di VPS Ubuntu 24.04 (Hostinger).
#
# Jalankan sebagai root dari folder repo yang sudah di-clone ke /srv/outlet23:
#   bash /srv/outlet23/deploy/install.sh cms.domainanda.com email@anda.com
# Tanpa domain (uji lewat http://IP dulu):
#   bash /srv/outlet23/deploy/install.sh
#
# Aman dijalankan ulang. File rahasia /etc/outlet23/outlet23.env hanya dibuat sekali
# dan tidak pernah ditimpa; untuk mengganti domain, jalankan ulang dengan domain baru.
#
# Aman untuk server yang sudah dipakai (mis. VPS NOC dengan Prometheus):
#  * tidak menghapus situs Nginx lain dan tidak menyalakan firewall yang sedang mati;
#  * berhenti sebelum memasang apa pun jika port 80/443 dipakai selain Nginx,
#    atau port aplikasi (bawaan 8001, ganti dengan OUTLET23_PORT=...) sudah terpakai;
#  * di server yang sudah punya situs Nginx, domain wajib diisi.
set -euo pipefail

DOMAIN="${1:-}"
EMAIL="${2:-}"
APP_DIR=/srv/outlet23
APP_USER=outlet23
ENV_DIR=/etc/outlet23
ENV_FILE=$ENV_DIR/outlet23.env
PORT="${OUTLET23_PORT:-}"

say()  { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
warn() { printf '\n\033[1;33m!!  %s\033[0m\n' "$*"; }
die()  { printf '\n\033[1;31mGAGAL: %s\033[0m\n' "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Jalankan sebagai root (atau pakai: sudo bash $0 ...)."
[ -f "$APP_DIR/manage.py" ] || die "Repo belum ada di $APP_DIR. Ikuti langkah clone di deploy/PANDUAN-VPS.md."
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || warn "Skrip ini diuji untuk Ubuntu. OS terdeteksi: ${PRETTY_NAME:-tidak diketahui}."

port_users() { ss -ltnpH "sport = :$1" 2>/dev/null; }

say "0/9 Pemeriksaan awal (belum ada yang diubah)"
NGINX_EXISTED=0; command -v nginx >/dev/null && NGINX_EXISTED=1
OTHER_SITES="$(ls -1 /etc/nginx/sites-enabled 2>/dev/null | grep -vxE 'default|outlet23' || true)"
for p in 80 443; do
    USERS="$(port_users $p)"
    if [ -n "$USERS" ] && ! echo "$USERS" | grep -q '"nginx"'; then
        echo "$USERS"
        die "Port $p sudah dipakai program lain (bukan Nginx). Kirim hasil deploy/cek-server.sh ke Claude agar disesuaikan."
    fi
done
if [ -z "$PORT" ] && [ -f "$ENV_FILE" ]; then
    PORT="$(sed -n 's/^OUTLET23_PORT=//p' "$ENV_FILE" | tail -n1)"
fi
PORT="${PORT:-8001}"
if [ -n "$(port_users "$PORT")" ] && ! systemctl is-active --quiet outlet23; then
    port_users "$PORT"
    die "Port $PORT sudah dipakai. Jalankan ulang dengan port lain, contoh: OUTLET23_PORT=8011 bash $0 $DOMAIN $EMAIL"
fi
if [ -z "$DOMAIN" ] && { [ -n "$OTHER_SITES" ] || [ "$NGINX_EXISTED" = 1 ]; }; then
    die "Server ini sudah memakai Nginx. Agar situs lain tidak terganggu, jalankan dengan domain: bash $0 cms.domainanda.com email@anda.com"
fi
echo "Aman untuk lanjut. Port aplikasi: $PORT"

SERVER_IP="$(curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"

say "1/9 Memasang paket sistem (Python, PostgreSQL, Nginx, Certbot)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip postgresql nginx \
    certbot python3-certbot-nginx git curl dnsutils ffmpeg
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
    || die "Butuh Python 3.11 atau lebih baru. Pilih template Ubuntu 24.04 di hPanel."

say "2/9 Membuat user sistem '$APP_USER' (khusus menjalankan aplikasi, tanpa login)"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"

say "3/9 Menyiapkan database PostgreSQL (tanpa password, lewat socket lokal)"
sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$APP_USER'" | grep -q 1 \
    || sudo -u postgres createuser "$APP_USER"
sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$APP_USER'" | grep -q 1 \
    || sudo -u postgres createdb --owner="$APP_USER" --encoding=UTF8 "$APP_USER"

say "4/9 Menulis pengaturan rahasia ke $ENV_FILE"
install -d -m 750 -o root -g "$APP_USER" "$ENV_DIR"
if [ ! -f "$ENV_FILE" ]; then
    SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(50))')"
    cat > "$ENV_FILE" <<ENV
# Pengaturan Dashboard CMS Outlet 23 di server ini. JANGAN dibagikan atau di-commit.
# Setelah mengubah file ini: systemctl restart outlet23
DJANGO_DEBUG=0
DJANGO_SECRET_KEY=$SECRET
DJANGO_BEHIND_PROXY=1
DB_ENGINE=postgresql
POSTGRES_DB=$APP_USER
POSTGRES_USER=$APP_USER
STATUS_SOURCE=sample
ENV
    echo "File baru dibuat dengan SECRET_KEY acak."
else
    echo "File sudah ada, SECRET_KEY lama dipakai."
fi
# Bagian alamat selalu ditulis ulang sesuai domain/IP saat ini.
sed -i '/^DJANGO_ALLOWED_HOSTS=/d;/^OUTLET23_PORT=/d;/^DJANGO_CSRF_TRUSTED_ORIGINS=/d;/^DJANGO_SSL_REDIRECT=/d;/^DJANGO_SECURE_COOKIES=/d' "$ENV_FILE"
echo "OUTLET23_PORT=$PORT" >> "$ENV_FILE"
if [ -n "$DOMAIN" ]; then
    cat >> "$ENV_FILE" <<ENV
DJANGO_ALLOWED_HOSTS=$DOMAIN,127.0.0.1,localhost
DJANGO_CSRF_TRUSTED_ORIGINS=https://$DOMAIN
ENV
else
    cat >> "$ENV_FILE" <<ENV
DJANGO_ALLOWED_HOSTS=$SERVER_IP,127.0.0.1,localhost
DJANGO_CSRF_TRUSTED_ORIGINS=http://$SERVER_IP
# Sementara tanpa HTTPS. Hapus dua baris ini setelah domain dan sertifikat siap.
DJANGO_SSL_REDIRECT=0
DJANGO_SECURE_COOKIES=0
ENV
fi
chown root:"$APP_USER" "$ENV_FILE"
chmod 640 "$ENV_FILE"

say "5/9 Memasang paket Python di $APP_DIR/.venv"
git config --global --add safe.directory "$APP_DIR" 2>/dev/null || true
[ -x "$APP_DIR/.venv/bin/python" ] || python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements-prod.txt"

say "6/9 Memasang perintah bantu 'outlet23-manage' dan 'outlet23-update'"
install -m 755 "$APP_DIR/deploy/outlet23-manage" /usr/local/bin/outlet23-manage
install -m 755 "$APP_DIR/deploy/update.sh" /usr/local/bin/outlet23-update
outlet23-manage migrate --noinput
outlet23-manage setup_roles
outlet23-manage check --deploy --fail-level ERROR
# File statis dikumpulkan oleh root agar folder kode tetap baca-saja bagi aplikasi.
( set -a; . "$ENV_FILE"; set +a; cd "$APP_DIR" && .venv/bin/python manage.py collectstatic --noinput -v 0 )

say "7/9 Memasang layanan systemd 'outlet23' (Gunicorn)"
install -m 644 "$APP_DIR/deploy/outlet23.service" /etc/systemd/system/outlet23.service
systemctl daemon-reload
systemctl enable outlet23 >/dev/null
systemctl restart outlet23
sleep 2
systemctl is-active --quiet outlet23 || { journalctl -u outlet23 -n 40 --no-pager; die "Layanan outlet23 tidak mau jalan (lihat log di atas)."; }

# Perekam riwayat offline (menu History): hanya aktif jika sumber status Prometheus.
install -m 644 "$APP_DIR/deploy/outlet23-catat.service" /etc/systemd/system/outlet23-catat.service
install -m 644 "$APP_DIR/deploy/outlet23-catat.timer" /etc/systemd/system/outlet23-catat.timer
# Uji coba kamera per kanal: aktif setelah akun monitor NVR diatur (sudo outlet23-nvr-monitor).
install -m 644 "$APP_DIR/deploy/outlet23-kanal.service" /etc/systemd/system/outlet23-kanal.service
install -m 644 "$APP_DIR/deploy/outlet23-kanal.timer" /etc/systemd/system/outlet23-kanal.timer
install -m 755 "$APP_DIR/deploy/outlet23-nvr-monitor" /usr/local/bin/outlet23-nvr-monitor
install -m 755 "$APP_DIR/deploy/outlet23-akun-monitor" /usr/local/bin/outlet23-akun-monitor
install -m 755 "$APP_DIR/deploy/outlet23-h264" /usr/local/bin/outlet23-h264
install -m 755 "$APP_DIR/deploy/outlet23-telegram" /usr/local/bin/outlet23-telegram
systemctl daemon-reload
if grep -q '^STATUS_SOURCE=prometheus' "$ENV_FILE"; then
    systemctl enable --now outlet23-catat.timer >/dev/null
    echo "Jadwal catat_offline tiap 5 menit: aktif."
else
    systemctl disable --now outlet23-catat.timer >/dev/null 2>&1 || true
    echo "Jadwal catat_offline: belum aktif (STATUS_SOURCE bukan prometheus)."
fi

# Backup database terenkripsi tiap malam (menu Pengaturan > Backup).
bash "$APP_DIR/deploy/outlet23-backup" --pasang || warn "Backup belum aktif. Ulangi: sudo bash $APP_DIR/deploy/outlet23-backup --pasang"

say "8/9 Mengatur Nginx dan firewall (situs lain tidak diubah)"
SERVER_NAME="${DOMAIN:-_}"
sed "s/__SERVER_NAME__/$SERVER_NAME/; s/__PORT__/$PORT/" "$APP_DIR/deploy/nginx-outlet23.conf" \
    > /etc/nginx/sites-available/outlet23
ln -sf /etc/nginx/sites-available/outlet23 /etc/nginx/sites-enabled/outlet23
# Halaman bawaan Nginx hanya dihapus jika Nginx baru dipasang oleh skrip ini (server kosong).
if [ "$NGINX_EXISTED" = 0 ] && [ -z "$OTHER_SITES" ]; then rm -f /etc/nginx/sites-enabled/default; fi
nginx -t || { rm -f /etc/nginx/sites-enabled/outlet23; die "Konfigurasi Nginx ditolak; situs outlet23 dilepas lagi agar situs lain aman."; }
systemctl reload nginx
if ufw status 2>/dev/null | grep -q '^Status: active'; then
    ufw allow 'Nginx Full' >/dev/null
    echo "Firewall aktif: port 80 dan 443 diizinkan."
else
    echo "Firewall ufw tidak aktif; dibiarkan seperti semula (tidak dinyalakan)."
    echo "Pastikan port 80 dan 443 terbuka di firewall penyedia VPS."
fi

say "9/9 HTTPS (Let's Encrypt)"
if [ -z "$DOMAIN" ]; then
    warn "Tanpa domain: HTTPS dilewati. Dashboard bisa dibuka di http://$SERVER_IP"
else
    DNS_IP="$(dig +short A "$DOMAIN" | tail -n1)"
    if [ "$DNS_IP" != "$SERVER_IP" ]; then
        warn "Domain $DOMAIN mengarah ke '${DNS_IP:-kosong}', bukan ke IP VPS ini ($SERVER_IP)."
        warn "Atur A record di DNS dulu, tunggu beberapa menit, lalu jalankan ulang skrip ini."
    else
        if [ -n "$EMAIL" ]; then MAIL_ARG=(-m "$EMAIL"); else MAIL_ARG=(--register-unsafely-without-email); fi
        certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos "${MAIL_ARG[@]}" --redirect
        systemctl reload nginx
        echo "Sertifikat terpasang dan diperpanjang otomatis oleh certbot.timer."
    fi
fi

install -m 755 "$APP_DIR/deploy/outlet23-nginx-default" /usr/local/bin/outlet23-nginx-default
outlet23-nginx-default || true

say "SELESAI"
if [ -n "$DOMAIN" ]; then echo "Buka: https://$DOMAIN"; else echo "Buka: http://$SERVER_IP"; fi
cat <<MSG

Langkah berikutnya:
  1. Buat akun admin pertama:   outlet23-manage createsuperuser
  2. Cek status layanan:        systemctl status outlet23
  3. Simpan kunci backup di luar VPS:   outlet23-backup --kunci
  4. Update setelah ada perubahan di GitHub:   outlet23-update
MSG
