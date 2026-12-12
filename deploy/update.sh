#!/bin/sh
# Ambil versi terbaru dari GitHub lalu terapkan. Jalankan sebagai root: outlet23-update
set -e
[ "$(id -u)" -eq 0 ] || { echo "Jalankan sebagai root: sudo outlet23-update"; exit 1; }
cd /srv/outlet23
echo "==> Mengambil kode terbaru"
git pull --ff-only
echo "==> Memasang paket Python"
.venv/bin/pip install -q -r requirements-prod.txt
install -m 755 deploy/outlet23-manage /usr/local/bin/outlet23-manage
install -m 755 deploy/update.sh /usr/local/bin/outlet23-update
echo "==> Memperbarui database"
outlet23-manage migrate --noinput
outlet23-manage setup_roles
echo "==> File statis"
( set -a; . /etc/outlet23/outlet23.env; set +a; .venv/bin/python manage.py collectstatic --noinput -v 0 )
echo "==> Memulai ulang layanan"
install -m 644 deploy/outlet23.service /etc/systemd/system/outlet23.service
install -m 644 deploy/outlet23-catat.service /etc/systemd/system/outlet23-catat.service
install -m 644 deploy/outlet23-catat.timer /etc/systemd/system/outlet23-catat.timer
systemctl daemon-reload
systemctl restart outlet23
sleep 2
systemctl is-active --quiet outlet23 && echo "Selesai. Layanan berjalan." || { journalctl -u outlet23 -n 40 --no-pager; exit 1; }
