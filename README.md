# Dashboard CMS Outlet 23 · Monitoring CCTV

Dashboard web untuk pengguna CMS Outlet 23: melihat status web NVR tiap outlet,
SN NVR yang terpasang, kapasitas kanal, dan riwayat pergantian NVR.

Dashboard ini **terpisah** dari monitoring internal NOC 295 di VPS. Alur
Prometheus, Blackbox Exporter, Alertmanager, dan bot Telegram yang sudah berjalan
tidak diubah dan tidak dibaca oleh aplikasi ini kecuali Prometheus (baca-saja,
mulai tahap 2).

## Status pengerjaan

| Tahap | Isi | Status |
|---|---|---|
| 1 | Proyek Django lokal dengan data contoh, tampilan desktop dan mode TV | **selesai (repo ini)** |
| 2 | Hubungkan ke Prometheus baca-saja, cocokkan status dan jumlah target | kode dan tes siap, menunggu uji ke VPS (`cek_prometheus`) |
| 3 | Impor inventaris asli ke SQLite, uji Tambah Site satu target, lalu sinkronisasi `file_sd` | impor CSV siap, sinkronisasi belum |
| 4 | Live View ke web NVR (tombol sudah ada), pemutar video di aplikasi | tombol siap |

## Memasang di VPS

Ikuti [deploy/PANDUAN-VPS.md](deploy/PANDUAN-VPS.md): Ubuntu 24.04, PostgreSQL,
Gunicorn, Nginx, dan HTTPS dipasang oleh satu skrip `deploy/install.sh`.

## Menjalankan secara lokal

Butuh Python 3.11 atau lebih baru.

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

export DJANGO_DEBUG=1                # Windows PowerShell: $env:DJANGO_DEBUG="1"
python manage.py migrate
python manage.py setup_roles
python manage.py load_sample_data --demo-users
python manage.py runserver
```

Buka http://127.0.0.1:8000 lalu masuk dengan akun demo:

| Akun | Kata sandi | Peran |
|---|---|---|
| `viewer` | `demo-viewer-23` | Viewer: hanya melihat dashboard, TV, Live View |
| `operator` | `demo-operator-23` | Operator: juga mencatat alasan offline dan mengubah data site |
| `admin` | `demo-admin-23` | Admin: semua, termasuk tambah/tutup site, alasan, dan pengguna |

Akun demo hanya bisa dibuat saat `DJANGO_DEBUG=1`. Untuk akun sungguhan, buat
satu superuser (`python manage.py createsuperuser`), lalu tambah akun lain lewat
**Pengaturan → Pengguna**. Password sementara 12 karakter tampil sekali dan wajib
diganti saat login pertama. Login salah 5 kali mengunci akun 30 menit.

### Akun terkunci

Salah password 5 kali mengunci akun 30 menit, di halaman Masuk maupun `/kelola-akun/`.
Kunci terbuka sendiri setelah 30 menit, atau dibuka Admin lain lewat **Pengaturan → Pengguna**.
Kalau superuser terkunci dan tidak ada Admin lain, buka dari VPS (password tidak berubah):

```bash
sudo outlet23-manage buka_kunci NAMA_AKUN
```

### Hak akses

| Fitur | Viewer | Operator | Admin |
|---|---|---|---|
| Lihat dashboard, TV, Live View | ya | ya | ya |
| Catat alasan offline | – | ya | ya |
| Ubah data site (SN, kamera, ganti NVR) | – | ya | ya |
| Tambah, tutup, pulihkan site | – | – | ya |
| Kelola alasan offline | – | – | ya |
| Kelola pengguna | – | – | ya |
| Log aktivitas user (login, IP, perangkat) | – | – | ya |
| Laporan PDF/CSV (offline, daftar NVR) | – | – | ya |
| Platform Access (status Hik-Connect tiap NVR) | – | – | ya |
| Buat dan unduh backup database | – | – | ya |

### Log aktivitas user (Admin)

Menu **Pengaturan → Log aktivitas** mencatat login, login gagal, logout, dan ganti
password, termasuk lewat `/kelola-akun/`.

* **MAC address tidak bisa dicatat**: alamat itu berhenti di router lokal pengguna dan
  tidak pernah sampai ke server. Gantinya alamat IP, browser, jenis perangkat, dan
  **kode perangkat** dari cookie di browser.
* **Perangkat baru**: akun login dari browser yang belum pernah dipakai akun itu. Cookie
  yang dihapus atau mode penyamaran juga terbaca sebagai perangkat baru.
* **Alamat IP** diambil dari `X-Real-IP` yang diisi Nginx. Orang di satu kantor atau
  WiFi yang sama biasanya terlihat dengan satu IP. Kalau nanti ada proxy lain di depan
  Nginx (misalnya Cloudflare), atur modul `real_ip` di Nginx supaya IP tetap benar.
* Catatan lebih lama dari `ACTIVITY_LOG_DAYS` (bawaan 365 hari) dihapus otomatis saat
  ada login. Audit log perubahan data tidak dihapus.

### Laporan (Admin)

Menu **Laporan** berisi dua unduhan. Setiap unduhan dicatat di audit log.

* **Laporan offline NVR (PDF)**: harian, mingguan, bulanan, atau rentang tanggal
  (paling panjang 366 hari). Isinya ringkasan, 10 site dengan downtime terlama,
  site yang belum pulih, dan rincian tiap kejadian dari perekam `catat_offline`.
* **Daftar NVR terpasang (PDF dan CSV)**: semua site yang belum ditutup.

PDF dibuat dengan ReportLab (Python murni, tidak butuh paket sistem tambahan).

Catatan: sebelumnya grup **Operator** hanya bisa melihat. Sekarang Operator bisa
mencatat alasan offline dan mengubah data site. Akun yang hanya perlu melihat
pindahkan ke **Viewer**.

Uji tampilan saat Prometheus putus:

```bash
SAMPLE_PROMETHEUS_DOWN=1 DJANGO_DEBUG=1 python manage.py runserver
```

Menjalankan tes:

```bash
DJANGO_DEBUG=1 python manage.py test
```

## Halaman

| Alamat | Isi | Akses |
|---|---|---|
| `/` | Dashboard: kartu Offline / Online / Kamera bermasalah / Belum terverifikasi (bisa diklik untuk filter), pencarian outlet, router, SN, atau IP, tabel atau ubin, panel Baru Pulih dan Kanal NVR Hampir Penuh, refresh otomatis | Semua |
| `/tv/` | Mode layar TV: huruf besar, hanya gangguan (NVR offline dan kamera bermasalah) | Semua |
| `/sites/` | Kelola Site: tab Aktif dan Arsip, temuan yang perlu dicek, audit log | Operator, Admin |
| `/sites/<id>/hardisk/` | Detail hardisk: persentase kesehatan, data S.M.A.R.T., dan tes hardisk (tes khusus Admin) | Operator, Admin |
| `/sites/hardisk-rekaman/` | Hardisk & Rekaman: kondisi hardisk NVR dan kamera yang tidak merekam di semua site | Operator, Admin |
| `/sites/tambah/` | Formulir Tambah Site | Admin |
| `/sites/<id>/` | Detail NVR, riwayat SN, riwayat catatan offline, Ganti NVR, Tutup permanen (Admin) | Operator, Admin |
| `/history/` | History site: jumlah dan durasi offline per site, jumlah maintenance, per hari/minggu/bulan, site paling sering dan paling lama offline, Export CSV | Semua |
| `/history/kamera/` | Riwayat kamera: per site, kamera mana yang mati, kapan, berapa lama, dan yang masih mati; Export CSV | Semua |
| `/history/<id>/` | History satu site: grafik offline per jam/hari, daftar kejadian offline dan maintenance, riwayat kamera mati, Catat maintenance (Operator, Admin) | Semua |
| `/pengaturan/` | Alasan offline: tambah, ubah nama, urutan, dikecualikan, lama tinjau | Admin |
| `/pengaturan/pengguna/` | Pengguna: role, reset password, buka kunci, nonaktifkan | Admin |
| `/pengaturan/backup/` | Backup database: status, buat sekarang, unduh (terenkripsi) | Admin |
| `/pengaturan/aktivitas/` | Log aktivitas: login, login gagal, logout (IP, browser, perangkat, tanda perangkat baru) dan perubahan data; filter user, jenis, tanggal | Admin |
| `/ganti-password/` | Ganti password sendiri | Semua |
| `/api/status/` | Data JSON untuk dashboard | Semua |
| `/kelola-akun/` | Kelola akun (Django admin) | Superuser |

## Aturan status

- **Online**: probe berjalan dan web NVR merespons (`probe_success=1`). Kondisi video tiap kanal dicek terpisah.
- **Kamera bermasalah** (kuning): tetap Online dan tetap dihitung online, tetapi ada kamera terpakai yang mati, mis. "2 dari 4 kamera mati". Hanya untuk site yang dipantau per kanal, dari hasil baca kanal 20 menit terakhir. Kanal kosong di NVR tidak dihitung sebagai kamera mati. Tampil di dashboard (kartu dan tab sendiri), mode TV, dan PDF Daftar NVR.
- **Offline**: probe berjalan dan web NVR gagal merespons (`probe_success=0`).
- **Belum terverifikasi**: belum ada hasil probe, data lebih tua dari 2× interval scrape, atau scrape gagal (`up=0`). Site baru selalu mulai di sini.
- **Offline diketahui**: offline, tapi sudah dicatat dengan alasan yang dikecualikan (misalnya internet belum ready, toko disegel) dan tanggal tinjau belum lewat. Tidak dihitung di kartu Offline dan tidak tampil di mode TV. Lewat tanggal tinjau, site kembali ke Offline. Saat site online lagi, catatan otomatis ditutup ke riwayat.
- **Nonaktif**: ditandai admin (misalnya unit hilang). Tidak dihitung sebagai Offline dan tidak masuk total.
- **Arsip (tutup permanen)**: site yang sudah tutup beroperasi. Tidak dipantau dan tidak masuk hitungan. Bisa dipulihkan. Hapus permanen hanya untuk site salah input tanpa riwayat.

Durasi gangguan diberi warna: putih di bawah 15 menit, kuning 15 sampai 60 menit,
merah 60 menit ke atas (bisa diatur lewat env).

## Cek kualitas data

Setiap site dicek otomatis. Hasilnya tampil sebagai badge di samping nama outlet (arahkan kursor untuk detail) dan garis warna di kiri baris. Untuk menyaring, pakai filter **Perlu dicek data** di dashboard atau tombol **Perlu dicek** di Kelola Site.

| Tingkat | Cek |
|---|---|
| Merah (bisa membuat status salah) | IP:port NVR kembar, alamat probe kembar, SN NVR kembar, nomor router kembar |
| Kuning (perlu dirapikan) | Nama outlet ganda, nama/SN/probe kosong, kamera melebihi kanal, IP di luar jaringan yang disetujui, tidak ada target di Prometheus (hanya saat `STATUS_SOURCE=prometheus`), tinjau ulang catatan offline lewat |

Form site dan `import_sites` menolak IP, alamat probe, SN, dan nomor router yang sudah dipakai, dengan pesan yang menyebut router yang bentrok. Site arsip tidak ikut dicek. Saat dipulihkan, site arsip dicek ulang dulu supaya tidak bentrok.

## Inventaris dan validasi

SQLite menyimpan inventaris. Status dan jam pengecekan selalu dari Prometheus.

- ID site (`S23-xxx`) dibuat dari nomor router dan menjadi kunci pencocokan bersama alamat NVR. Nama outlet tidak dipakai untuk mencocokkan karena ada nama yang sama di beberapa router.
- Alamat `IP:port` web NVR tidak boleh dipakai dua site.
- Alamat NVR harus berada di jaringan yang disetujui (`APPROVED_NETWORKS`). Bawaan: `192.168.0.0/16`, dan `172.16.0.0/16` (rentang privat RFC 1918 kelas B) hanya untuk router 156 ke atas. Ubah env jika perlu.
- SN NVR tidak boleh terpasang di dua site. Setelah site tersimpan, SN hanya bisa diganti lewat **Ganti NVR**, sehingga SN lama masuk riwayat beserta alasannya.
- Jumlah kamera tidak boleh melebihi kapasitas kanal.
- Setiap tambah, edit, ganti NVR, dan impor dicatat di audit log beserta akun pelakunya.
- Tidak ada kolom username atau password NVR. Tombol Live View hanya membuka `http://IP:port/` di tab baru; operator login di halaman NVR dengan akun hak lihat.

## Impor data asli

Data asli outlet **tidak boleh** di-commit ke repository (`*.csv` dan `data/` sudah
masuk `.gitignore`). Ekspor sheet ke CSV, simpan di komputer atau VPS, lalu:

```bash
python manage.py import_sites data/outlet23.csv            # simulasi, tidak menyimpan
python manage.py import_sites data/outlet23.csv --commit   # simpan
```

Kolom yang dikenali: `Router` / `Nama Router` ("Router 12"), `Nama Outlet` / `Site`, `IP NVR`, `Port`,
`Kamera` / `Jumlah Kamera`, `Kanal`, `SN NVR` / `Serial Number` (awalan "SN :" dibuang), `Site ID`, `Aktif`,
`Keterangan`, `Alamat Probe` (atau `IP Publik` berisi `IP:port`, atau `IP Publik` + `Port Publik`).
Kolom lain, termasuk password, CCTV, dan RB, diabaikan. Kolom kosong di kiri tidak masalah, pemisah koma
atau titik koma dideteksi otomatis. Tanpa kolom `Aktif`, keterangan berisi "hilang" membuat site nonaktif.
Baris yang alamatnya di luar jaringan yang disetujui dilewati, dan SN yang sudah
dipakai site lain dikosongkan. Semuanya dilaporkan di output.

## Konfigurasi (environment variable)

Lihat `.env.example` untuk daftar lengkap. Yang utama:

| Variabel | Bawaan | Keterangan |
|---|---|---|
| `DJANGO_DEBUG` | `0` | `1` untuk lokal |
| `DJANGO_SECRET_KEY` | | wajib jika DEBUG mati |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | |
| `DJANGO_SECURE_COOKIES` | `1` | `0` hanya sementara saat uji lewat `http://IP` tanpa HTTPS |
| `DB_ENGINE` | `sqlite` | `postgresql` di VPS (lihat `POSTGRES_*` di `.env.example`) |
| `STATUS_SOURCE` | `sample` | `sample` atau `prometheus` |
| `PROMETHEUS_URL` | | mis. `http://127.0.0.1:9090` |
| `PROMETHEUS_JOB_SELECTOR` | `job="blackbox"` | selector job blackbox web NVR |
| `PROMETHEUS_SCRAPE_INTERVAL` | `60` | detik, dipakai untuk batas kedaluwarsa |
| `PROMETHEUS_USERNAME` / `PROMETHEUS_PASSWORD` | | basic auth ke Prometheus (jangan di-commit) |
| `PROMETHEUS_ALERT_NAMES` | | nama alert gangguan NVR untuk kolom "Sejak", pisahkan koma |
| `PROMETHEUS_SITE_ID_LABEL` | `site_id` | label ID site jika sudah ada di target |
| `PROMETHEUS_ROUTER_LABEL` | | label nomor router, cadangan pencocokan |
| `PROMETHEUS_GROUP_LABEL` | | label pembeda target alert/observe untuk rincian jumlah target |
| `DASHBOARD_REFRESH_SECONDS` | `30` | |
| `HISTORY_BACKFILL_DAYS` | `15` | `catat_offline` pertama kali membaca mundur sejauh ini (samakan dengan retensi Prometheus) |
| `HISTORY_STALE_MINUTES` | `30` | halaman History memberi peringatan jika perekam tidak jalan selama ini |
| `APPROVED_NETWORKS` | `192.168.0.0/16,172.16.0.0/16@156` | `CIDR[@router_minimal]` |

## Kanal NVR dan kamera

Untuk site yang dipantau per kanal, data kanal diisi otomatis dari NVR setiap 5 menit:

- **Kapasitas kanal** dari model NVR (DS-7608NI → 8 kanal, DS-7104NI → 4, NVR-108MH → 8). Jika data di CMS berbeda, diganti dan dicatat di audit log (*Kanal NVR otomatis*).
- **Jumlah kamera** = kanal yang diisi kamera di NVR (kamera terpakai).
- Di dashboard tampil sebagai `6/6` dengan 8 bar: hijau normal, merah mati, abu-abu putus-putus = kanal kosong ("dari 8 kanal · 2 kosong").

### Gambar terakhir dan rekaman 30 detik sebelum kamera mati

Supaya teknisi tahu titik mana yang mati:

- **Gambar terakhir**: setiap `cek_kanal` (tiap 5 menit) server mengambil foto sub-stream tiap
  kamera yang hidup, paling sering sekali per 10 menit (sekitar 20-80 KB per kamera). Hanya foto
  terbaru per kanal yang disimpan. Saat kamera mati, kartu kanal menampilkan foto itu dengan jamnya
  ("Gambar terakhir · 13 Des 13.55 WIB").
- **Putar 30 detik terakhir**: tombol di kartu kamera mati. Hanya saat diklik, server mencari
  rekaman kanal itu di HDD NVR sekitar waktu kamera putus, mengunduh 30 detik terakhirnya, dan
  mengubahnya jadi MP4 480p (butuh `ffmpeg`, dipasang otomatis oleh `install.sh`/`outlet23-update`).
  Hasilnya disimpan 30 hari supaya klik berikutnya tidak mengunduh ulang. Kalau rekaman sudah
  tertimpa (HDD penuh) atau kanal tidak merekam terus, muncul pesan "Rekaman ... tidak ditemukan".
- **Site offline (NVR tidak bisa dihubungi)**: semua kartu kanal menampilkan gambar terakhirnya dan
  tulisan "NVR tidak bisa dihubungi sejak …", dengan tombol putar 30 detik terakhir per kanal. Selama
  NVR masih offline rekaman belum bisa diambil (pesan menjelaskannya); setelah NVR online lagi tombol
  "30 detik sebelum NVR offline" tetap ada di tiap kartu selama 3 hari. Kejadian ini tidak dihitung
  sebagai kamera mati dan tidak memicu notifikasi kamera.
  Akun monitor di NVR perlu izin **Remote Playback**; `sudo outlet23-akun-monitor` sekarang menyalakannya
  bersama Live View (jalankan ulang sekali untuk NVR yang akunnya sudah ada).

## Hardisk NVR dan status rekam kamera

Untuk site yang diaktifkan, `cek_kanal` juga membaca kondisi hardisk (tiap 5 menit) dan status rekam tiap
kamera (tiap 15 menit). Baca-saja, pengaturan NVR tidak diubah. Kode: `monitoring/rekaman.py`.

- **Merekam** hanya ditulis kalau ada rekaman 30 menit terakhir di NVR (pencarian rekaman), bukan dari jadwal saja.
- **Tidak merekam** disertai penyebabnya: jadwal belum diatur, hardisk bermasalah, kamera mati, atau
  "jadwal ada, rekaman tidak ada".
- Kanal yang merekam saat ada gerakan/kejadian, atau sedang di luar jam jadwal, tampil "Siap merekam".
- Yang tidak bisa dibaca (izin akun monitor, firmware) tampil "Belum bisa dicek", tidak dihitung normal.
- Hardisk bermasalah dicatat setelah terbaca dua kali berturut-turut dan masuk riwayat di detail site.
- NVR dengan dua hardisk: kalau satu hardisk hilang sama sekali dari daftar NVR dan satunya normal, tetap
  tampil Normal (lihat jumlah HDD di detail site).
- Tampil di dashboard (kartu dan tab *Rekaman bermasalah*), detail site, halaman kamera, dan
  **Kelola Site → Hardisk & Rekaman** (Operator, Admin).

Diaktifkan bertahap dari VPS (skrip `deploy/outlet23-rekaman`):

```bash
sudo bash /srv/outlet23/deploy/outlet23-rekaman 12                # uji satu NVR, hanya ditampilkan
sudo bash /srv/outlet23/deploy/outlet23-rekaman --aktifkan 12     # tampilkan router 12 di website
sudo bash /srv/outlet23/deploy/outlet23-rekaman --aktifkan semua  # semua site, termasuk site baru nanti
sudo bash /srv/outlet23/deploy/outlet23-rekaman --matikan
```

### Detail, kesehatan, dan tes hardisk

Kode: `monitoring/smart.py`. NVR hanya memberi data S.M.A.R.T. ke akun yang boleh mengubah pengaturan, jadi akun
`monitor` (lihat-saja) tidak bisa membacanya.

**Otomatis tiap hari:** password admin NVR disimpan di VPS (`/etc/outlet23/nvr-admin.json`, hanya terbaca root):

```bash
sudo bash /srv/outlet23/deploy/outlet23-hardisk --beda 19   # simpan password dan aktifkan; router 19 berbeda
sudo bash /srv/outlet23/deploy/outlet23-hardisk --status
sudo bash /srv/outlet23/deploy/outlet23-hardisk --hapus     # berhenti dan hapus password
```

Tiap NVR dibaca sekali sehari, mulai lewat tengah malam. Yang offline dicoba lagi tiap jam begitu online. NVR yang
menolak password hanya dicoba sekali sehari, dan pembacaan berhenti kalau 3 NVR berturut-turut menolak.

**Manual** (password diketik, tidak disimpan):

```bash
sudo bash /srv/outlet23/deploy/outlet23-rekaman --smart             # semua site
sudo bash /srv/outlet23/deploy/outlet23-rekaman 12 --smart          # satu site
sudo bash /srv/outlet23/deploy/outlet23-rekaman --smart --beda 19   # router 19 password admin-nya berbeda
```

Satu site juga bisa dibaca dari website: *Detail hardisk → Baca ulang sekarang* (Admin).

- NVR tidak memberi persentase, jadi **Kesehatan** adalah perkiraan CMS: 100% dikurangi sektor rusak (10-60),
  sektor menunggu dialihkan dan gagal dibaca (15-50 masing-masing), suhu mulai 55°C (5-10), dan umur di atas
  3 tahun (10-20). Dinilai NVR punya sektor rusak: paling tinggi 69%. Dinilai gagal, error, atau tes
  terakhir gagal: paling tinggi 20%. Tanpa data yang cukup tampil "—".
- Di bawah 50% ikut dihitung **Rekaman bermasalah** di dashboard.
- Di bawah 70% masuk kategori **Hardisk mulai rusak**, di bawah 30% tertulis **Segera ganti**.
- **Tes hardisk** (singkat atau lengkap) hanya untuk Admin dan memakai akun admin NVR. Password dipakai sekali,
  tidak disimpan, dan login dicoba satu kali. Tes tidak menghapus rekaman.

## Backup database

`deploy/outlet23-backup` membuat salinan PostgreSQL tiap malam pukul 02.30 WIB (timer `outlet23-backup`),
mengenkripsinya (AES-256, GnuPG), lalu membacanya ulang sampai habis sebelum dianggap berhasil.

* File di `/var/backups/outlet23` milik root. Aplikasi web hanya bisa membaca, jadi akun website yang
  dibobol tidak bisa menghapus atau mengubah backup, dan file yang diunduhnya tidak terbaca tanpa kunci.
* Yang disimpan: 14 backup harian terakhir, backup hari Minggu sampai 8 minggu, dan 5 backup manual.
* Foto terakhir dan rekaman 30 detik kamera tidak ikut (besar dan sementara).
* Password akun monitor NVR, token Telegram, dan `SECRET_KEY` ada di `/etc/outlet23`, bukan di database,
  jadi tidak ikut di backup.
* Tombol "Buat backup sekarang" hanya menaruh file permintaan; systemd yang menjalankannya sebagai root.
* Admin melihat peringatan di website jika backup gagal atau lebih tua dari 36 jam.
* Pemulihan hanya lewat VPS: lihat [deploy/PANDUAN-VPS.md](deploy/PANDUAN-VPS.md).

## Notifikasi Telegram kamera mati

Grup Telegram tim CMS23 menerima pesan:

- **Kamera mati**: kamera terpakai mati paling tidak `CAMERA_ALERT_MINUTES` (bawaan 10 menit) dan NVR-nya online. Satu pesan per site, berisi semua kamera yang mati, mis. "2 dari 6 kamera mati". Kedipan sesaat tidak dikirim.
- **Kamera pulih**: kamera yang sudah dikabarkan mati kembali normal, beserta lama matinya.
- NVR yang offline seluruhnya tidak dikirim dari sini (sudah ditangani alert Offline NVR). Kamera yang masih mati saat NVR kembali online baru dikabarkan saat itu.

Pengiriman berjalan bersama `cek_kanal` (timer `outlet23-kanal`, tiap 5 menit). Atur sekali di VPS dengan
`sudo outlet23-telegram` (lihat [deploy/PANDUAN-VPS.md](deploy/PANDUAN-VPS.md)). Token bot disimpan di
`/etc/outlet23/telegram.env`, hanya dibaca layanan `outlet23-kanal`, tidak masuk database.

```bash
outlet23-manage notif_telegram --lihat       # ringkasan kamera yang sedang mati (tidak dikirim)
sudo outlet23-telegram --uji                 # kirim pesan uji ke grup
sudo outlet23-telegram --hapus               # matikan notifikasi
```

Tautan "Lihat kamera" di pesan memakai `OUTLET23_PUBLIC_URL`, atau alamat pertama `DJANGO_CSRF_TRUSTED_ORIGINS`.

## Menu History (offline dan maintenance)

Status online/offline tetap dibaca langsung dari Prometheus, tapi untuk riwayat
kejadian offline perlu disimpan. Perintah `catat_offline` membaca `probe_success`
(baca-saja) dan menyimpan setiap gangguan sebagai satu kejadian: jam mulai, jam
pulih, dan durasinya. Aturannya sama dengan panel Baru Pulih: offline satu sampel
(kedipan) tidak dihitung.

* Jalan pertama membaca mundur `HISTORY_BACKFILL_DAYS` hari (bawaan 15).
* Jalan berikutnya hanya membaca sejak jalan terakhir (dengan tumpang tindih 1 jam),
  jadi aman dijalankan berulang dan tidak membuat kejadian ganda.
* Jika server mati lama, jalankan `python manage.py catat_offline --hari 15`.
* Hitungan "offline N kali" memakai kejadian yang *mulai* di periode itu. Durasi
  termasuk gangguan yang terbawa dari periode sebelumnya.

Maintenance dicatat Operator/Admin lewat **Kelola Site → roda gigi → Catat maintenance**
atau tombol di halaman History site. Ganti NVR otomatis ikut terhitung sebagai maintenance.

Coba di lokal (Windows CMD), setelah `git pull`:

```bat
.venv\Scripts\activate
set DJANGO_DEBUG=1
python manage.py migrate
python manage.py catat_offline
python manage.py runserver
```

Dengan `STATUS_SOURCE=sample`, `catat_offline` membuat riwayat contoh 15 hari.
Database lama yang sudah berisi data contoh tidak mendapat contoh maintenance;
pakai `python manage.py load_sample_data --reset` jika ingin contoh lengkap.

### Menjadwalkan di server Linux (mis. VPS Hostinger)

Perintah ini harus jalan dengan environment variable yang sama seperti aplikasi web.
Contoh skrip `/srv/outlet23/catat-offline.sh` (sesuaikan folder dan nilainya, `chmod 700`):

```sh
#!/bin/sh
cd /srv/outlet23 || exit 1
export DJANGO_SECRET_KEY='...'
export STATUS_SOURCE=prometheus
export PROMETHEUS_URL='http://10.8.0.1:9090'
export PROMETHEUS_JOB_SELECTOR='job="cctv-nvr"'   # pakai tanda kutip tunggal agar kutip ganda tidak hilang
exec .venv/bin/python manage.py catat_offline --quiet
```

Lalu jadwalkan tiap 5 menit lewat `crontab -e` milik user aplikasi:

```cron
*/5 * * * * /srv/outlet23/catat-offline.sh >> /var/log/outlet23-catat-offline.log 2>&1
```

Server harus bisa menjangkau `PROMETHEUS_URL`. Jika Prometheus hanya terbuka di
jaringan internal NOC, buka akses dari server ini lebih dulu (VPN/WireGuard, atau
batasi per IP dan pakai basic auth), lalu uji dengan `python manage.py cek_prometheus`.
Paket web/shared hosting yang hanya untuk PHP kurang cocok untuk Django; pakai VPS.

## Tahap 2: menghubungkan ke Prometheus (baca-saja)

Aplikasi hanya memanggil endpoint GET Prometheus: `/api/v1/query`,
`/api/v1/query_range`, dan `/api/v1/alerts` (plus `/api/v1/targets` dan
`/api/v1/rules` untuk perintah cek). Tidak ada yang ditulis ke Prometheus,
Alertmanager, atau bot Telegram, dan dashboard tidak terhubung ke Telegram.
Proxy sistem diabaikan karena Prometheus diakses lewat jaringan internal/VPN.

**Jangan buka Prometheus ke internet publik.** Akses sebaiknya lewat VPN
(WireGuard/Tailscale) atau terowongan SSH, dengan basic auth bila memungkinkan.

### Yang sudah diketahui dari Prometheus di VPS (11 Des 2026)

- Job web NVR: `cctv-nvr`, 155 target.
- Label target: `instance`, `job`, `monitor_mode` (pembeda alert/observe), `site`, `gateway`.
- Aturan alert (grup `site23`): `CCTVWebTidakMerespons` dan `CCTVProbeTidakTerbaca`.
  Kolom "Sejak" memakai `CCTVWebTidakMerespons`, karena itu yang berarti web NVR tidak merespons.
- Jumlah per `monitor_mode`: 139 `alert`, 16 `observe`.
- `instance` berupa **IP publik gateway + port dari ISP** (mis. `http://203.0.113.10:3881/`),
  bukan IP lokal NVR. Label `site` berisi nama outlet (bisa sama di beberapa router), jadi tidak
  dipakai sebagai kunci.

### Alamat probe

Karena itu setiap site punya kolom **Alamat probe** (`IP:port` yang dicek Prometheus).
Pencocokan status memakai kolom ini lebih dulu. Isi saat impor:

```bat
rem jika sheet punya kolom "Alamat Probe" atau "IP Publik" + "Port Publik"
python manage.py import_sites data\outlet23.csv

rem jika belum ada kolomnya: bawaan gateway:(3880 + nomor router), router 1 = 3881
python manage.py import_sites data\outlet23.csv --probe-gateway IP_PUBLIK --probe-port-base 3880
```

Port ditetapkan ISP, jadi rumus bawaan wajib dicek: jalankan `cek_prometheus` dan pastikan
"target belum ada di inventaris" dan "site tanpa target" bernilai 0. Alamat probe juga bisa
diubah per site di formulir Edit.

### Langkah uji pertama (Windows CMD)

```bat
set DJANGO_DEBUG=1
set PROMETHEUS_URL=http://10.x.x.x:9090
set PROMETHEUS_USERNAME=...
set PROMETHEUS_PASSWORD=...
python manage.py cek_prometheus
```

Contoh lewat terowongan SSH (jendela CMD lain): `ssh -N -L 9090:127.0.0.1:9090 user@vps`,
lalu pakai `PROMETHEUS_URL=http://127.0.0.1:9090`.

`cek_prometheus` menampilkan job yang punya `probe_success` beserta jumlah targetnya,
label yang tersedia (untuk ID site, nomor router, dan pembeda alert/observe),
interval scrape, nama aturan alert, lalu hasil Online/Offline/Belum terverifikasi
dengan konfigurasi saat ini dan selisih target dengan inventaris. Outputnya berisi
alamat outlet, jadi jangan di-commit.

Setelah nilai-nilainya cocok, jalankan dashboard:

```bat
set STATUS_SOURCE=prometheus
set PROMETHEUS_JOB_SELECTOR=job="nama-job-blackbox"
set PROMETHEUS_ALERT_NAMES=NamaAlertNvr
python manage.py runserver
```

### Cara data dihitung

- **Status**: `probe_success` digabung dengan `up` dan `timestamp()` sampel. `up=0`,
  tanpa data, atau sampel lebih tua dari `PROMETHEUS_STALE_FACTOR` × interval scrape
  menjadi Belum terverifikasi.
- **Sejak**: `activeAt` paling awal dari alert di `PROMETHEUS_ALERT_NAMES`
  (pending atau firing). Jika alert belum muncul, dipakai awal gangguan dari riwayat
  `probe_success` hari ini. Jika gangguan sudah ada sejak sebelum 00.00 dan tidak ada
  alert, kolom tampil "—".
- **Baru Pulih**: transisi `probe_success` 0 → 1 sejak 00.00 WIB (range query),
  gangguan satu sampel diabaikan.
- **Jumlah target**: dihitung dari seri `probe_success` yang ada di Prometheus, dirinci
  per `PROMETHEUS_GROUP_LABEL` bila diatur. Kelola Site menampilkan target yang belum ada
  di inventaris dan site yang tidak punya target.
- **Pencocokan target ke site**: label `PROMETHEUS_SITE_ID_LABEL`, lalu Alamat probe,
  lalu `instance` sebagai alamat web NVR (host dan port), host saja bila unik, lalu `PROMETHEUS_ROUTER_LABEL` bila unik.
  Nama outlet tidak dipakai.
- Jika `/api/v1/alerts` atau range query gagal, status tetap tampil; hanya kolom Sejak
  dan panel Baru Pulih yang kosong.

Saat inventaris masih berisi data contoh, hampir semua target akan tampil sebagai
"belum ada di inventaris". Itu normal sampai data asli diimpor (tahap 3).

## Struktur

```
config/                  pengaturan Django (semua dari env)
monitoring/models.py     Site, NvrRecord (riwayat SN), AuditLog, OfflineEvent, Maintenance
monitoring/history.py    perekam kejadian offline dan ringkasan menu History
monitoring/status.py     sumber status: data contoh dan Prometheus baca-saja
monitoring/services.py   penyusun data dashboard, temuan inventaris, ganti NVR
monitoring/networks.py   validasi jaringan yang disetujui
monitoring/management/commands/   setup_roles, load_sample_data, import_sites, cek_prometheus, catat_offline
monitoring/static/monitoring/      CSS dan JS dashboard (tanpa framework)
```
