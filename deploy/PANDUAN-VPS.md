# Panduan pasang dashboard di VPS Hostinger

Panduan ini memasang Dashboard CMS Outlet 23 di VPS Hostinger dengan
**Django + Gunicorn + Nginx + PostgreSQL + HTTPS (Let's Encrypt)**.
Sebagian besar pekerjaan dilakukan otomatis oleh skrip `deploy/install.sh`.

> **Jangan pernah** mengirim password root, SECRET_KEY, atau isi file
> `/etc/outlet23/outlet23.env` ke chat, email, atau GitHub.

## Server baru atau server yang sudah dipakai?

Skrip ini bisa dipasang di VPS kosong **atau** di VPS yang sudah menjalankan
layanan lain, misalnya VPS NOC dengan Prometheus. Di server yang sudah dipakai:

* Situs Nginx lain tidak diubah atau dihapus, dan firewall yang mati tidak dinyalakan.
* Skrip berhenti sebelum memasang apa pun jika port 80/443 dipakai program selain
  Nginx, atau port aplikasi (bawaan `8001`) sudah terpakai.
* Domain/subdomain wajib diisi.
* Selalu jalankan `deploy/cek-server.sh` dulu (langkah 3b) dan kirim hasilnya ke Claude.

## Yang perlu disiapkan

| Hal | Keterangan |
|---|---|
| VPS Hostinger | Template OS **Ubuntu 24.04** (polos, tanpa panel). RAM 1 GB sudah cukup untuk mulai. |
| Domain/subdomain (disarankan) | Contoh `cms.domainanda.com`. Tanpa domain tetap bisa dicoba lewat `http://IP-VPS`, tapi belum HTTPS. |
| Akses GitHub | Untuk menambahkan *deploy key* di repo (langkah 3). |

## Langkah 1 · Arahkan domain ke VPS (lewati jika belum punya domain)

1. Lihat **IP VPS** di hPanel → VPS → Ringkasan (contoh `123.45.67.89`).
2. Buka pengaturan DNS domain (hPanel → Domain → DNS, atau di tempat domain dibeli).
3. Tambah record:
   * Tipe: `A`
   * Nama: `cms` (untuk `cms.domainanda.com`)
   * Isi/Points to: IP VPS
   * TTL: bawaan
4. Tunggu 5 sampai 30 menit.

## Langkah 2 · Masuk ke VPS

Pilih salah satu:

* **Paling mudah:** hPanel → VPS → tombol **Browser terminal**.
* **Dari laptop Windows:** buka PowerShell, ketik `ssh root@IP-VPS`, lalu ketik
  password root VPS (huruf tidak terlihat saat diketik, itu normal).

Kalau berhasil, akan muncul baris seperti `root@srv12345:~#`.

Semua perintah di bawah diketik di VPS ini, satu blok per langkah. Cara aman:
salin satu blok, tempel (klik kanan atau Ctrl+Shift+V), tekan Enter, tunggu
sampai selesai.

## Langkah 3 · Ambil kode dari GitHub

Repo ini privat, jadi VPS perlu "kunci baca" (*deploy key*).

```bash
apt update && apt install -y git
ssh-keygen -t ed25519 -N "" -f /root/.ssh/outlet23_deploy -C "vps-outlet23"
cat /root/.ssh/outlet23_deploy.pub
```

Baris terakhir menampilkan satu baris panjang diawali `ssh-ed25519`. Ini kunci
**publik** (aman dilihat orang lain). Salin seluruh barisnya, lalu:

1. Buka repo di GitHub → **Settings** → **Deploy keys** → **Add deploy key**.
2. Title: `VPS Hostinger`. Key: tempel baris tadi.
3. **Jangan** centang *Allow write access*. Klik **Add key**.

Kembali ke VPS:

```bash
git clone -c core.sshCommand="ssh -i /root/.ssh/outlet23_deploy -o StrictHostKeyChecking=accept-new" \
    git@github.com:295care/project-monitoring_outlet23_cctv.git /srv/outlet23
```

Berhasil jika muncul `Receiving objects: 100%` dan tidak ada tulisan `Permission denied`.

### Langkah 3b · Cek isi server (wajib untuk server yang sudah dipakai)

```bash
sh /srv/outlet23/deploy/cek-server.sh
```

Perintah ini hanya membaca: versi OS, RAM, port yang terpakai, layanan yang jalan,
dan situs Nginx. Hasilnya tidak berisi password. Salin semua hasilnya dan kirim ke
Claude sebelum lanjut ke langkah 4.

Jika port `8001` sudah terpakai, jalankan langkah 4 dengan port lain, contoh:
`OUTLET23_PORT=8011 bash /srv/outlet23/deploy/install.sh cms.domainanda.com email@anda.com`

## Langkah 4 · Jalankan skrip pemasangan

Dengan domain (ganti dengan domain dan email Anda; email dipakai Let's Encrypt
untuk pemberitahuan sertifikat):

```bash
bash /srv/outlet23/deploy/install.sh cms.domainanda.com email@anda.com
```

Tanpa domain (hanya untuk VPS kosong, uji dulu lewat IP):

```bash
bash /srv/outlet23/deploy/install.sh
```

Skrip berjalan 3 sampai 5 menit dan menampilkan langkah `1/9` sampai `9/9`.
Yang dikerjakan:

1. Memasang Python, PostgreSQL, Nginx, Certbot, firewall.
2. Membuat user sistem `outlet23` untuk menjalankan aplikasi.
3. Membuat database PostgreSQL `outlet23` (tanpa password, hanya bisa diakses dari VPS ini).
4. Membuat `/etc/outlet23/outlet23.env` berisi SECRET_KEY acak, `DEBUG` mati, dan domain.
5. Memasang paket Python di `/srv/outlet23/.venv`.
6. Membuat tabel database dan grup Viewer/Operator/Admin, mengumpulkan file statis.
7. Menjalankan Gunicorn sebagai layanan `outlet23` (otomatis hidup lagi setelah VPS restart).
8. Menambah situs Nginx untuk domain ini saja. Jika firewall ufw aktif, port 80/443 diizinkan; jika mati, dibiarkan mati.
9. Memasang sertifikat HTTPS dan perpanjangan otomatis.

Jika di akhir muncul **SELESAI**, lanjut ke langkah 5. Jika muncul tulisan
merah **GAGAL**, salin pesan merah dan beberapa baris di atasnya (pastikan tidak
ada password di dalamnya) lalu kirim ke Claude.

## Langkah 5 · Buat akun admin pertama

```bash
outlet23-manage createsuperuser
```

Isi username, email (boleh kosong), dan password minimal 10 karakter. Akun lain
dibuat lewat menu **Pengaturan → Pengguna** setelah login.

## Langkah 6 · Coba buka dashboard

* Dengan domain: `https://cms.domainanda.com`
* Tanpa domain: `http://IP-VPS`

Saat ini dashboard masih memakai **data contoh** (`STATUS_SOURCE=sample`).
Data asli dan Prometheus disambungkan di tahap berikutnya.

## Perintah sehari-hari

| Perlu apa | Perintah |
|---|---|
| Ambil update terbaru dari GitHub | `outlet23-update` |
| Uji jalur & codec RTSP outlet | `sudo outlet23-live --uji-rtsp 61` (atau `61:5601`) |
| Aktifkan / nonaktifkan live RTSP | `sudo outlet23-live 61:5601` (atau `61:rtsp`) / `sudo outlet23-live --nonaktifkan 61` |
| Cek / log layanan relay video | `systemctl status outlet23-live` / `journalctl -u outlet23-live -n 50 --no-pager` |
| Atur / uji notifikasi Telegram kamera mati | `sudo outlet23-telegram` / `sudo outlet23-telegram --uji` |
| Cek layanan jalan atau tidak | `systemctl status outlet23` |
| Lihat log aplikasi | `journalctl -u outlet23 -n 100 --no-pager` |
| Restart aplikasi | `systemctl restart outlet23` |
| Perintah Django lain | `outlet23-manage <perintah>` (mis. `outlet23-manage cek_prometheus`) |
| Ubah pengaturan | `nano /etc/outlet23/outlet23.env` lalu `systemctl restart outlet23` |
| Tolak bot yang membuka IP server langsung | `outlet23-nginx-default` (otomatis ikut `outlet23-update`; hanya dipasang jika dashboard memakai domain dan belum ada `default_server` lain) |

## Notifikasi Telegram kamera mati (grup tim CMS23)

Butuh akun monitor NVR sudah diatur (`sudo outlet23-nvr-monitor`), karena notifikasi ikut jadwal cek kamera tiap 5 menit.

1. Di Telegram, chat **@BotFather**, kirim `/newbot`, beri nama (mis. *CMS23 Kamera*), lalu salin **token bot**.
2. Masukkan bot itu ke grup tim CMS23. Kirim satu pesan apa saja di grup (mis. `/start`) supaya bot bisa melihat ID grup.
3. Di VPS jalankan:

   ```bash
   sudo outlet23-telegram
   ```

   Tempel token (tidak tampil saat diketik), lalu pilih ID grup yang ditampilkan (diawali tanda minus).
   Skrip menyimpan pengaturan di `/etc/outlet23/telegram.env`, lalu mengirim pesan uji dan ringkasan kamera yang sedang mati ke grup.

Selesai. Mulai sekarang grup menerima pesan saat kamera mati lebih dari 10 menit dan saat kamera pulih.
Kirim uji lagi: `sudo outlet23-telegram --uji`. Matikan: `sudo outlet23-telegram --hapus`.
Ubah batas menit: tambahkan `CAMERA_ALERT_MINUTES=15` di `/etc/outlet23/outlet23.env`, lalu `systemctl restart outlet23`.

Jika bot dijadikan admin grup atau grup berubah menjadi supergroup, ID grup bisa berubah. Jalankan `sudo outlet23-telegram` lagi.

## Live view video RTSP (`go2rtc`)

Mode video langsung memakai stream RTSP sub-stream (`/Streaming/Channels/<kanal>02`) lewat relay `go2rtc` yang hanya mendengar di `127.0.0.1:1984` dan dilindungi `auth_request` Django pada `/live/ws`.

### Prasyarat di router outlet & NVR

1. Buka port forward DST-NAT TCP pada router publik menuju IP NVR port `554` dengan rumus port standar **`5540 + nomor_router`** (contoh: R61 → `5601`, R102 → `5642`, R149 → `5689`).
2. Batasi `src-address` hanya dari IP publik VPS CMS agar port RTSP NVR tidak terbuka ke publik umum.
3. Pastikan sub-stream NVR diset ke **H.264** (`Smart Codec` / `H.264+` nonaktif) supaya semua browser memutar video MSE dengan lancar.

### Langkah aktivasi di VPS

Skrip `outlet23-live` mengurus seluruh pemasangan dan konfigurasi di VPS secara otomatis — **tidak perlu** migrasi database tambahan, mengubah `.env`, membuka port firewall UFW baru (karena `go2rtc` lokal `127.0.0.1`), maupun mengedit file Nginx secara manual:

```bash
# 1. Perbarui kode & helper terbaru dari GitHub
sudo outlet23-update

# 2. (Opsional, disarankan) Uji konektivitas TCP & codec sub-stream langsung dari VPS
sudo outlet23-live --uji-rtsp 61

# 3. Aktifkan relay go2rtc & nginx snippet (/live/ws)
sudo outlet23-live 61:5601          # atau: sudo outlet23-live 61:rtsp
```

Yang dikerjakan otomatis oleh `sudo outlet23-live 61:5601`:
* Mengunduh binary `go2rtc` (`v1.9.9`) ke `/usr/local/bin/go2rtc` jika belum ada.
* Menulis `/etc/outlet23/go2rtc.yaml` (`chmod 640 root:outlet23`) dengan kredensial `/etc/outlet23/nvr-monitor.env`.
* Memasang dan menjalankan unit systemd `outlet23-live.service`.
* Memasang `/etc/nginx/snippets/outlet23-live.conf` dan me-reload Nginx.

Verifikasi layanan setelah aktif:

```bash
systemctl status outlet23-live --no-pager
journalctl -u outlet23-live -n 30 --no-pager
```

Buka dashboard CMS, tekan `Ctrl + Shift + R` untuk memuat ulang aset statis terbaru, lalu uji tombol **`▶ Live Grid`** pada detail outlet terkait.

### Rollback cepat di VPS

```bash
sudo outlet23-live --nonaktifkan 61   # matikan mode live pada satu outlet saja
sudo outlet23-live --hapus            # hentikan layanan outlet23-live & hapus snippet Nginx
```

## Ganti domain atau subdomain (misalnya ada revisi nama)

Subdomain bisa diganti kapan saja. Data, akun, dan SECRET_KEY tidak berubah.

1. Tambah A record untuk nama baru di DNS (sama seperti langkah 1), arahkan ke IP VPS.
2. Tunggu 5 sampai 30 menit, lalu jalankan ulang skrip dengan nama baru:

   ```bash
   bash /srv/outlet23/deploy/install.sh namabaru.295solution.co.id email@anda.com
   ```

   Skrip menulis ulang pengaturan Nginx dan Django untuk nama baru dan memasang
   sertifikat HTTPS baru. Cara yang sama dipakai untuk pindah dari `http://IP` ke domain.
3. Setelah alamat baru bisa dibuka, A record lama boleh dihapus di DNS.

## Jika ada masalah

| Gejala | Penyebab umum | Solusi |
|---|---|---|
| `Permission denied (publickey)` saat clone | Deploy key belum ditambahkan atau salah salin | Ulangi langkah 3, salin satu baris penuh `ssh-ed25519 ...` |
| Peringatan "Domain mengarah ke ... bukan ke IP VPS" | DNS belum menyebar atau A record salah | Cek A record, tunggu, jalankan ulang skrip |
| Browser tidak bisa membuka sama sekali | Firewall Hostinger di hPanel menutup port | hPanel → VPS → Firewall: izinkan port 22, 80, 443 (atau nonaktifkan aturan yang menutup) |
| `Bad Request (400)` | Alamat yang dibuka tidak ada di `DJANGO_ALLOWED_HOSTS` | Jalankan ulang skrip dengan domain yang benar |
| `Invalid HTTP_HOST header: '<IP server>'` di log | Bot membuka IP server langsung | `outlet23-nginx-default` memutus akses lewat IP (domain dashboard tetap jalan) |
| `502 Bad Gateway` | Layanan `outlet23` mati | `journalctl -u outlet23 -n 50 --no-pager`, kirim isinya ke Claude |
| Tidak bisa login lewat `http://IP` | Cookie aman butuh HTTPS | Skrip sudah mematikannya untuk mode IP; pastikan skrip dijalankan tanpa domain |

## Sambungkan ke Prometheus (di server yang sama)

Jika Prometheus jalan di VPS yang sama (mis. VPS NOC), tambahkan ke
`/etc/outlet23/outlet23.env` (ganti baris `STATUS_SOURCE=sample`):

```
STATUS_SOURCE=prometheus
PROMETHEUS_URL=http://127.0.0.1:9090
PROMETHEUS_JOB_SELECTOR='job="cctv-nvr"'
PROMETHEUS_ALERT_NAMES=CCTVWebTidakMerespons
PROMETHEUS_GROUP_LABEL=monitor_mode
```

Lalu:

```bash
outlet23-manage cek_prometheus                                   # uji baca-saja
bash /srv/outlet23/deploy/install.sh cms.domainanda.com          # aktifkan jadwal catat_offline dan restart
systemctl list-timers outlet23-catat.timer                       # cek jadwal
```

`catat_offline` jalan tiap 5 menit lewat systemd timer `outlet23-catat.timer`
(log: `journalctl -u outlet23-catat -n 50 --no-pager`).

## Impor data site asli

1. Ekspor sheet outlet ke CSV (kolom lihat README bagian "Impor data asli").
2. Salin ke VPS, misalnya `/root/outlet23.csv` (jangan lewat GitHub atau chat).
3. Simulasi lalu simpan:

   ```bash
   outlet23-manage import_sites /root/outlet23.csv            # simulasi
   outlet23-manage import_sites /root/outlet23.csv --commit   # simpan
   outlet23-manage catat_offline --hari 15                    # isi riwayat 15 hari ke belakang
   ```

   File harus bisa dibaca user `outlet23`: `chmod 644 /root/outlet23.csv` dan
   `chmod 711 /root`, atau simpan di `/tmp`.
