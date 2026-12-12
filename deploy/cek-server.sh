#!/bin/sh
# Cek isi server SEBELUM memasang dashboard. Hanya membaca, tidak mengubah apa pun.
# Jalankan: sudo sh cek-server.sh   lalu kirim hasilnya (tidak berisi password).
line() { printf '\n===== %s =====\n' "$1"; }
line "OS";        grep -E '^(PRETTY_NAME|VERSION_ID)=' /etc/os-release
line "Python";    python3 --version 2>&1
line "RAM";       free -h
line "Disk";      df -h / | tail -n 1
line "CPU";       nproc
line "Port yang sedang dipakai (TCP)"; echo "ALAMAT:PORT PROGRAM"; ss -ltnp 2>/dev/null | awk '/LISTEN/ {print $4, $6}' | sed 's/users:((//; s/,pid=[0-9]*,fd=[0-9]*//g; s/))//'
line "Layanan";   for s in nginx apache2 caddy haproxy docker postgresql mysql mariadb prometheus grafana-server alertmanager blackbox-exporter prometheus-blackbox-exporter wg-quick@wg0 outlet23; do printf '%-32s %s\n' "$s" "$(systemctl is-active "$s" 2>/dev/null)"; done
line "Docker container"; command -v docker >/dev/null && docker ps --format '{{.Names}}  {{.Image}}  {{.Ports}}' 2>/dev/null || echo "docker tidak ada"
line "Nginx sites-enabled"; ls -1 /etc/nginx/sites-enabled 2>/dev/null || echo "nginx belum terpasang"
line "Nginx server_name"; grep -rhoE 'server_name[^;]*' /etc/nginx/sites-enabled /etc/nginx/conf.d 2>/dev/null | sort -u
line "Sertifikat certbot"; ls -1 /etc/letsencrypt/live 2>/dev/null | grep -v README || echo "belum ada"
line "Firewall (ufw)"; ufw status 2>/dev/null || echo "ufw tidak ada"
line "IP publik"; curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I
echo
