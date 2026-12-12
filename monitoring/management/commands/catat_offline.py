"""
Rekam kejadian offline dari riwayat probe Prometheus (baca-saja) untuk menu History.

Jalankan otomatis tiap 5 menit lewat cron (Linux):

    */5 * * * * cd /srv/outlet23 && .venv/bin/python manage.py catat_offline --quiet

Jalan pertama membaca mundur HISTORY_BACKFILL_DAYS hari (bawaan 15). Setelah itu
hanya membaca sejak jalan terakhir. Aman dijalankan berulang.

    python manage.py catat_offline            # sejak jalan terakhir
    python manage.py catat_offline --hari 15  # baca ulang 15 hari terakhir
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from monitoring.history import record_offline


class Command(BaseCommand):
    help = "Rekam kejadian offline dari Prometheus untuk menu History (baca-saja)."

    def add_arguments(self, parser):
        parser.add_argument("--hari", type=int, help="Baca ulang N hari terakhir (mis. setelah server mati lama).")
        parser.add_argument("--quiet", action="store_true", help="Tanpa keluaran jika berhasil (untuk cron).")

    def handle(self, *args, **opts):
        if opts["hari"] is not None and not 1 <= opts["hari"] <= 90:
            raise CommandError("--hari harus 1 sampai 90.")
        run = record_offline(days=opts["hari"])
        if not run.ok:
            raise CommandError(f"Gagal membaca Prometheus: {run.error}")
        if not opts["quiet"]:
            since = timezone.localtime(run.window_start).strftime("%d-%m-%Y %H.%M")
            self.stdout.write(self.style.SUCCESS(
                f"Selesai ({run.source}). Dibaca sejak {since}: {run.created} kejadian baru, {run.closed} sudah pulih."))
