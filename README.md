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
| 2 | Hubungkan ke Prometheus baca-saja, cocokkan status dan jumlah target | kode siap, belum diuji ke VPS |
| 3 | Impor inventaris asli ke SQLite, uji Tambah Site satu target, lalu sinkronisasi `file_sd` | impor CSV siap, sinkronisasi belum |
| 4 | Live View ke web NVR (tombol sudah ada), pemutar video di aplikasi | tombol siap |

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
| `operator` | `demo-operator-23` | Operator: lihat dashboard dan mode TV |
| `admin` | `demo-admin-23` | Admin: juga Kelola Site |

Akun demo hanya bisa dibuat saat `DJANGO_DEBUG=1`. Untuk mengelola akun sungguhan,
buat superuser (`python manage.py createsuperuser`) lalu buka `/kelola-akun/`.
Buat satu akun per orang dan masukkan ke grup **Operator** atau **Admin**.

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
| `/` | Dashboard: kartu Offline / Online / Belum terverifikasi (bisa diklik untuk filter), pencarian outlet, router, SN, atau IP, tabel atau ubin, panel Baru Pulih dan Kanal NVR Hampir Penuh, refresh otomatis | Operator, Admin |
| `/tv/` | Mode layar TV: huruf besar, hanya gangguan | Operator, Admin |
| `/sites/` | Kelola Site: inventaris, temuan yang perlu dicek, audit log | Admin |
| `/sites/tambah/` | Formulir Tambah Site | Admin |
| `/sites/<id>/` | Detail NVR, riwayat SN, form Ganti NVR | Admin |
| `/api/status/` | Data JSON untuk dashboard | Operator, Admin |
| `/kelola-akun/` | Kelola akun (Django admin) | Superuser |

## Aturan status

- **Online**: probe berjalan dan web NVR merespons (`probe_success=1`). Kondisi video tiap kanal dicek terpisah.
- **Offline**: probe berjalan dan web NVR gagal merespons (`probe_success=0`).
- **Belum terverifikasi**: belum ada hasil probe, data lebih tua dari 2× interval scrape, atau scrape gagal (`up=0`). Site baru selalu mulai di sini.
- **Nonaktif**: ditandai admin (misalnya unit hilang). Tidak dihitung sebagai Offline dan tidak masuk total.

Durasi gangguan diberi warna: putih di bawah 15 menit, kuning 15 sampai 60 menit,
merah 60 menit ke atas (bisa diatur lewat env).

## Inventaris dan validasi

SQLite menyimpan inventaris. Status dan jam pengecekan selalu dari Prometheus.

- ID site (`S23-xxx`) dibuat dari nomor router dan menjadi kunci pencocokan bersama alamat NVR. Nama outlet tidak dipakai untuk mencocokkan karena ada nama yang sama di beberapa router.
- Alamat `IP:port` web NVR tidak boleh dipakai dua site.
- Alamat NVR harus berada di jaringan yang disetujui (`APPROVED_NETWORKS`). Bawaan: `192.168.0.0/16`, dan `17.16.0.0/16` hanya untuk router 156 ke atas. Mohon pastikan rentang kelas B ini benar (bukan `172.16.0.0/16`), lalu ubah env jika perlu.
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

Kolom yang dikenali: `Router`, `Nama Outlet`, `IP NVR`, `Port`, `Kamera`, `Kanal`,
`SN NVR`, `Site ID`, `Aktif`, `Keterangan`. Kolom lain, termasuk password, diabaikan.
Baris yang alamatnya di luar jaringan yang disetujui dilewati, dan SN yang sudah
dipakai site lain dikosongkan. Semuanya dilaporkan di output.

## Konfigurasi (environment variable)

Lihat `.env.example` untuk daftar lengkap. Yang utama:

| Variabel | Bawaan | Keterangan |
|---|---|---|
| `DJANGO_DEBUG` | `0` | `1` untuk lokal |
| `DJANGO_SECRET_KEY` | | wajib jika DEBUG mati |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1` | |
| `STATUS_SOURCE` | `sample` | `sample` atau `prometheus` |
| `PROMETHEUS_URL` | | mis. `http://127.0.0.1:9090` |
| `PROMETHEUS_JOB_SELECTOR` | `job="blackbox"` | selector job blackbox web NVR |
| `PROMETHEUS_SCRAPE_INTERVAL` | `60` | detik, dipakai untuk batas kedaluwarsa |
| `PROMETHEUS_ALERT_NAME` | | nama alert untuk kolom "Sejak" (`ALERTS_FOR_STATE`) |
| `PROMETHEUS_SITE_ID_LABEL` | `site_id` | label ID site jika sudah ada di target |
| `DASHBOARD_REFRESH_SECONDS` | `30` | |
| `APPROVED_NETWORKS` | `192.168.0.0/16,17.16.0.0/16@156` | `CIDR[@router_minimal]` |

## Tahap 2: menghubungkan ke Prometheus (belum dijalankan)

Belum ada perubahan apa pun di VPS. Saat tahap 2:

1. Jalankan Django sebagai layanan terpisah, set `STATUS_SOURCE=prometheus` dan `PROMETHEUS_URL`.
2. Sesuaikan `PROMETHEUS_JOB_SELECTOR` dan `PROMETHEUS_ALERT_NAME` dengan konfigurasi di VPS.
3. Cocokkan jumlah Online/Offline/Belum terverifikasi dengan Prometheus untuk cakupan target yang sama.

Pencocokan target ke site memakai label `site_id` bila ada, lalu `instance`
(host dan port). Panel Baru Pulih dihitung dari transisi `probe_success` 0 → 1
sejak 00.00 WIB.

## Struktur

```
config/                  pengaturan Django (semua dari env)
monitoring/models.py     Site, NvrRecord (riwayat SN), AuditLog
monitoring/status.py     sumber status: data contoh dan Prometheus baca-saja
monitoring/services.py   penyusun data dashboard, temuan inventaris, ganti NVR
monitoring/networks.py   validasi jaringan yang disetujui
monitoring/management/commands/   setup_roles, load_sample_data, import_sites
monitoring/static/monitoring/      CSS dan JS dashboard (tanpa framework)
```
