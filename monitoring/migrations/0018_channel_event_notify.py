from django.db import migrations, models


def skip_old(apps, schema_editor):
    # Kejadian yang sudah ada sebelum notifikasi Telegram dipasang tidak dikirim.
    apps.get_model("monitoring", "ChannelEvent").objects.update(notify_skip=True)


class Migration(migrations.Migration):

    dependencies = [
        ("monitoring", "0017_install_state"),
    ]

    operations = [
        migrations.AddField(
            model_name="channelevent",
            name="alert_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="channelevent",
            name="recovery_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="channelevent",
            name="notify_skip",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="auditlog",
            name="action",
            field=models.CharField(choices=[("create", "Tambah site"), ("update", "Edit site"), ("nvr_swap", "Ganti NVR"), ("import", "Impor"), ("close", "Tutup permanen"), ("restore", "Pulihkan site"), ("delete", "Hapus permanen"), ("note", "Catatan offline"), ("reason", "Alasan offline"), ("maintenance", "Maintenance"), ("user", "Pengguna"), ("channel", "Nama kanal"), ("nvr_sn", "SN NVR otomatis"), ("monitor", "Akun monitor NVR"), ("camera_swap", "Ganti kamera"), ("export", "Ekspor laporan"), ("camera_fill", "Data kamera otomatis"), ("channel_auto", "Kanal NVR otomatis")], max_length=20),
        ),
        migrations.RunPython(skip_old, migrations.RunPython.noop),
    ]
