#!/bin/sh
# Ambil versi terbaru dari GitHub lalu terapkan. Jalankan sebagai root: outlet23-update
set -e
[ "$(id -u)" -eq 0 ] || { echo "Jalankan sebagai root: sudo outlet23-update"; exit 1; }
cd /srv/outlet23
echo "==> Mengambil kode terbaru"
git pull --ff-only
# ffmpeg: mengubah rekaman NVR jadi MP4 untuk tombol "Putar 30 detik terakhir".
command -v ffmpeg >/dev/null 2>&1 || { echo "==> Memasang ffmpeg"; apt-get install -y -q ffmpeg >/dev/null || echo "   ffmpeg gagal dipasang; tombol rekaman 30 detik belum bisa dipakai"; }
echo "==> Memasang paket Python"
.venv/bin/pip install -q -r requirements-prod.txt
install -m 755 deploy/outlet23-manage /usr/local/bin/outlet23-manage
install -m 755 deploy/update.sh /usr/local/bin/outlet23-update
install -m 755 deploy/outlet23-nvr-monitor /usr/local/bin/outlet23-nvr-monitor
install -m 755 deploy/outlet23-akun-monitor /usr/local/bin/outlet23-akun-monitor
install -m 755 deploy/outlet23-h264 /usr/local/bin/outlet23-h264
install -m 755 deploy/outlet23-telegram /usr/local/bin/outlet23-telegram
install -m 755 deploy/outlet23-live /usr/local/bin/outlet23-live
install -m 755 deploy/outlet23-nginx-default /usr/local/bin/outlet23-nginx-default
echo "==> Memperbarui database"
outlet23-manage migrate --noinput
outlet23-manage setup_roles
echo "==> File statis"
( set -a; . /etc/outlet23/outlet23.env; set +a; .venv/bin/python manage.py collectstatic --noinput -v 0 )
echo "==> Memulai ulang layanan"
install -m 644 deploy/outlet23.service /etc/systemd/system/outlet23.service
install -m 644 deploy/outlet23-catat.service /etc/systemd/system/outlet23-catat.service
install -m 644 deploy/outlet23-catat.timer /etc/systemd/system/outlet23-catat.timer
install -m 644 deploy/outlet23-kanal.service /etc/systemd/system/outlet23-kanal.service
install -m 644 deploy/outlet23-kanal.timer /etc/systemd/system/outlet23-kanal.timer
systemctl daemon-reload
systemctl restart outlet23
# Jadwal kamera per kanal hanya jalan jika akun monitor NVR sudah diatur.
[ -f /etc/outlet23/nvr-monitor.env ] && systemctl enable --now outlet23-kanal.timer >/dev/null 2>&1 || true
# Pembacaan harian kesehatan hardisk hanya jalan jika password admin NVR sudah disimpan (deploy/outlet23-hardisk).
if [ -f /etc/outlet23/nvr-admin.json ]; then
    install -m 644 deploy/outlet23-hardisk.service deploy/outlet23-hardisk.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now outlet23-hardisk.timer >/dev/null 2>&1 || true
fi
# Backup database terenkripsi tiap malam; kunci hanya dibuat sekali.
bash deploy/outlet23-backup --pasang || echo "   Backup gagal dipasang; jalankan: sudo bash /srv/outlet23/deploy/outlet23-backup --pasang"
sleep 2
systemctl is-active --quiet outlet23 && echo "Selesai. Layanan berjalan." || { journalctl -u outlet23 -n 40 --no-pager; exit 1; }
# Tolak bot yang membuka IP server langsung (tidak mengubah situs lain).
outlet23-nginx-default || true
echo "Versi terpasang: $(git log --oneline -1)"
