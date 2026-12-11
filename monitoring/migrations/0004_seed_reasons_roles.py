from django.db import migrations

REASONS = [
    # code, label, excluded, default_review_days, locked
    ("internet", "Internet belum ready", True, 7, False),
    ("segel", "Toko disegel", True, 30, False),
    ("pindah", "Pindah lokasi", True, 30, False),
    ("renovasi", "Renovasi / tutup sementara", True, 14, False),
    ("hilang", "Unit hilang", True, 30, False),
    ("teknisi", "Menunggu teknisi", False, 3, False),
    ("lainnya", "Lainnya", True, 7, True),
]


def seed(apps, schema_editor):
    Reason = apps.get_model("monitoring", "OfflineReason")
    for i, (code, label, excluded, days, locked) in enumerate(REASONS):
        Reason.objects.get_or_create(code=code, defaults={
            "label": label, "excluded": excluded, "default_review_days": days,
            "is_locked": locked, "order": (i + 1) * 10,
        })
    Group = apps.get_model("auth", "Group")
    for name in ("Viewer", "Operator", "Admin"):
        Group.objects.get_or_create(name=name)


class Migration(migrations.Migration):
    dependencies = [
        ("monitoring", "0003_offline_notes_archive_users"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
