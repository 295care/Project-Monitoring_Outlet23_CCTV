"""
Notifikasi Telegram kamera mati ke grup tim CMS23.

Token bot dan ID grup dibaca dari /etc/outlet23/telegram.env (dibuat dengan: sudo outlet23-telegram).
Pengiriman otomatis berjalan bersama cek_kanal tiap 5 menit; perintah ini untuk uji dan ringkasan.

    python manage.py notif_telegram --tes         # kirim pesan uji ke grup
    python manage.py notif_telegram --ringkasan   # kirim ringkasan semua kamera yang sedang mati
    python manage.py notif_telegram --lihat       # tampilkan ringkasan di layar saja (tidak dikirim)
    python manage.py notif_telegram               # jalankan satu putaran notifikasi sekarang
"""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from monitoring import notify


class Command(BaseCommand):
    help = "Notifikasi Telegram kamera mati: uji, ringkasan, atau satu putaran pengiriman."

    def add_arguments(self, parser):
        parser.add_argument("--tes", action="store_true", help="Kirim pesan uji ke grup.")
        parser.add_argument("--ringkasan", action="store_true", help="Kirim ringkasan kamera yang sedang mati.")
        parser.add_argument("--lihat", action="store_true", help="Tampilkan ringkasan tanpa mengirim.")

    def handle(self, *args, **o):
        if o["lihat"]:
            self.stdout.write(notify.summary_text())
            return
        cfg = notify.config()
        if cfg is None:
            raise CommandError("Bot Telegram belum diatur. Jalankan: sudo outlet23-telegram")
        try:
            if o["tes"]:
                notify.send_message(cfg, f"✅ Uji notifikasi Dashboard CMS Outlet 23 · "
                                         f"{timezone.localtime():%d/%m/%Y %H.%M} WIB\n"
                                         f"Grup ini akan menerima kabar kamera mati lebih dari "
                                         f"{settings.CAMERA_ALERT_MINUTES} menit dan kabar saat kamera pulih.")
                self.stdout.write(self.style.SUCCESS("Pesan uji terkirim ke grup."))
            if o["ringkasan"]:
                notify.send_long(cfg, notify.summary_text())
                self.stdout.write(self.style.SUCCESS("Ringkasan kamera terkirim ke grup."))
        except notify.SendError as e:
            raise CommandError(str(e))
        if o["tes"] or o["ringkasan"]:
            return
        res = notify.run(cfg=cfg)
        self.stdout.write(f"Terkirim {res.sent} pesan." + (f" Gagal: {'; '.join(res.errors)}" if res.errors else ""))
