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
| Atur / uji notifikasi Telegram kamera mati | `sudo outlet23-telegram` / `sudo outlet23-telegram --uji` |
| Backup database sekarang / lihat daftar | `sudo outlet23-backup` / `sudo outlet23-backup --daftar` |
| Cek layanan jalan atau tidak | `systemctl status outlet23` |
| Lihat log aplikasi | `journalctl -u outlet23 -n 100 --no-pager` |
| Restart aplikasi | `systemctl restart outlet23` |
| Perintah Django lain | `outlet23-manage <perintah>` (mis. `outlet23-manage cek_prometheus`) |
| Ubah pengaturan | `nano /etc/outlet23/outlet23.env` lalu `systemctl restart outlet23` |
| Tolak bot yang membuka IP server langsung | `outlet23-nginx-default` (otomatis ikut `outlet23-update`; hanya dipasang jika dashboard memakai domain dan belum ada `default_server` lain) |

## Backup dan pemulihan database

Backup jalan otomatis tiap malam pukul 02.30 WIB dan terlihat di website: **Pengaturan → Backup** (Admin).

**Wajib sekali setelah dipasang:** tampilkan kunci backup, lalu simpan di luar VPS (mis. password manager).
Tanpa kunci ini, file backup tidak bisa dibuka lagi kalau VPS hilang.

```bash
sudo outlet23-backup --kunci
```

Uji sesekali bahwa backup benar-benar bisa dipulihkan (memakai database sementara, data asli tidak disentuh):

```bash
sudo outlet23-backup --uji
```

### Salinan otomatis ke Google Drive

Siapkan sekali di [Google Cloud Console](https://console.cloud.google.com/), sebaiknya dengan akun Google
khusus backup yang verifikasi 2 langkahnya aktif:

1. Buat project baru, cari **Google Drive API**, klik **Enable**.
2. **Google Auth Platform** → **Get started**: isi nama aplikasi dan email, pilih **External**.
3. **Audience** → **Publish app**. Kalau dibiarkan "Testing", izinnya habis tiap 7 hari. Jika tombolnya
   tidak aktif, isi dulu alamat website dan kebijakan privasi di menu **Branding**.
4. **Clients** → **Create client** → jenis **TVs and Limited Input devices**. Salin Client ID dan Client Secret.

Lalu di VPS:

```bash
sudo outlet23-backup --drive
```

Ketik Client ID dan Client Secret, buka alamat yang ditampilkan di HP atau laptop, lalu masukkan kodenya.
Semua backup yang ada langsung diunggah ke folder **Backup CMS Outlet 23**, dan backup berikutnya ikut otomatis.
Unggah ulang: `sudo outlet23-backup --drive-unggah`. Berhenti: `sudo outlet23-backup --drive-lepas`.

Jangan simpan kunci backup di Google Drive yang sama. Penyusup yang menguasai VPS bisa ikut menghapus salinan
di Drive (masih ada di Sampah Drive 30 hari kecuali dihapus permanen), jadi tetap unduh sesekali ke komputer lain.

### Memulihkan di server yang sama

```bash
sudo outlet23-backup --daftar
sudo outlet23-backup --pulihkan outlet23-otomatis-20261223-023000.dump.gpg
```

Perintah ini menampilkan isi backup dulu dan baru mengganti database setelah Anda mengetik `PULIHKAN`.
Database lama tidak dihapus, hanya diganti namanya. Semua orang harus login ulang.

### Jika VPS diretas

Jangan pulihkan di server yang sama, karena penyusup bisa masih punya akses.

1. Siapkan VPS baru dan jalankan langkah 1 sampai 4 panduan ini.
2. Pilih backup dari **sebelum** kejadian (unduh dari Google Drive jika perlu), salin ke VPS baru (mis. ke `/root/`), lalu jalankan
   `sudo outlet23-backup --pulihkan /root/<nama file>`. Ketik kunci backup yang Anda simpan saat diminta.
3. Ganti semua password: pengguna website (Pengaturan → Pengguna → Reset password), akun monitor NVR
   (`sudo outlet23-nvr-monitor`), dan token bot Telegram (`sudo outlet23-telegram`). Cabut izin lama di
   <https://myaccount.google.com/connections>, lalu sambungkan lagi Google Drive. Atur ulang juga Prometheus.
4. Simpan kunci backup VPS baru (`sudo outlet23-backup --kunci`), karena kuncinya berbeda.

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
