"""
Cek koneksi dan isi Prometheus sebelum dashboard dipakai (baca-saja).

Perintah ini hanya memanggil endpoint GET Prometheus. Tidak ada yang ditulis ke
Prometheus, Alertmanager, atau bot Telegram.

    python manage.py cek_prometheus
    python manage.py cek_prometheus --url http://10.8.0.1:9090
"""

from collections import Counter

from django.conf import settings
from django.core.management.base import BaseCommand

from monitoring import status as st
from monitoring.models import Site
from monitoring.services import target_findings

HIDDEN_LABELS = {"__name__"}


class Command(BaseCommand):
    help = "Cek koneksi Prometheus, job blackbox, label target, dan nama alert (baca-saja)."

    def add_arguments(self, parser):
        parser.add_argument("--url", help="Pakai URL ini, bukan PROMETHEUS_URL.")
        parser.add_argument("--contoh", type=int, default=3, help="Jumlah contoh label per job (bawaan 3).")

    def handle(self, *args, **opts):
        cfg = dict(settings.PROMETHEUS)
        if opts["url"]:
            cfg["URL"] = opts["url"].rstrip("/")
        if not cfg["URL"]:
            self.stderr.write("PROMETHEUS_URL belum diisi. Isi env atau pakai --url.")
            return
        client = st.PrometheusClient(cfg)
        ok = self.style.SUCCESS
        self.stdout.write(f"Prometheus: {cfg['URL']}" + (" (dengan basic auth)" if cfg["USERNAME"] else ""))

        # 1. Koneksi + job yang punya probe_success
        try:
            series = client.query("probe_success")
        except st.PrometheusError as exc:
            self.stderr.write(f"GAGAL: {exc}")
            return
        self.stdout.write(ok(f"Terhubung. {len(series)} seri probe_success ditemukan."))
        jobs = Counter(s["metric"].get("job", "(tanpa job)") for s in series)
        self.stdout.write("\nJob dengan probe_success (pilih untuk PROMETHEUS_JOB_SELECTOR):")
        for job, n in jobs.most_common():
            self.stdout.write(f"  job=\"{job}\"  {n} target")

        # 2. Label yang tersedia per job, dengan beberapa contoh
        self.stdout.write("\nLabel per job (untuk PROMETHEUS_SITE_ID_LABEL / ROUTER_LABEL / GROUP_LABEL):")
        for job in jobs:
            items = [s["metric"] for s in series if s["metric"].get("job", "(tanpa job)") == job]
            keys = sorted({k for m in items for k in m} - HIDDEN_LABELS)
            self.stdout.write(f"  [{job}] label: {', '.join(keys)}")
            for key in keys:
                values = Counter(m.get(key, "") for m in items)
                if 1 < len(values) <= 6 and key not in ("instance",):
                    dist = ", ".join(f"{v or '(kosong)'}={n}" for v, n in values.most_common())
                    self.stdout.write(f"      {key}: {dist}")
            for m in items[: opts["contoh"]]:
                shown = {k: v for k, v in m.items() if k not in HIDDEN_LABELS}
                self.stdout.write(f"      contoh: {shown}")

        # 3. Interval scrape per scrape pool
        try:
            targets = client.targets()
            pools = {}
            for t in targets:
                pools.setdefault(t.get("scrapePool", "?"), set()).add(t.get("scrapeInterval", "?"))
            self.stdout.write("\nInterval scrape per job (untuk PROMETHEUS_SCRAPE_INTERVAL):")
            for pool, intervals in sorted(pools.items()):
                if pool in jobs:
                    self.stdout.write(f"  {pool}: {', '.join(sorted(intervals))}")
        except st.PrometheusError as exc:
            self.stdout.write(f"\nDaftar target tidak bisa dibaca: {exc}")

        # 4. Nama aturan alert
        try:
            groups = client.alert_rules()
            self.stdout.write("\nAturan alert (pilih untuk PROMETHEUS_ALERT_NAMES):")
            for g in groups:
                for r in g.get("rules", []):
                    self.stdout.write(f"  {r.get('name')}  [{g.get('name')}]  {r.get('state', '')}  "
                                      f"expr: {r.get('query', '')[:90]}")
        except st.PrometheusError as exc:
            self.stdout.write(f"\nAturan alert tidak bisa dibaca: {exc}")

        # 5. Hasil dengan konfigurasi saat ini
        sites = list(Site.objects.all())
        self.stdout.write(f"\nDengan konfigurasi saat ini ({cfg['JOB_SELECTOR']}), {len(sites)} site di inventaris:")
        snap = st.PrometheusSource(client=client, cfg=cfg).snapshot(sites)
        if not snap.reachable:
            self.stderr.write(f"  GAGAL: {snap.error}")
            return
        counts = Counter(s.status for s in snap.statuses.values())
        self.stdout.write(f"  Online {counts[st.ONLINE]} · Offline {counts[st.OFFLINE]} · "
                          f"Belum terverifikasi {counts[st.UNKNOWN]}")
        for line in target_findings(snap):
            self.stdout.write(f"  - {line}")
        self.stdout.write("\nCatatan: output ini berisi alamat outlet. Jangan di-commit ke repository.")
