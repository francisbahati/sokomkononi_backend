# apps/banners/migrations/00XX_bannerad_pause_fields.py
# Rekebisha jina la faili na `dependencies` ziendane na migration ya mwisho ya banners.
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("banners", "REKEBISHA_HAPA"),
    ]
    operations = [
        migrations.AddField(
            model_name="bannerad",
            name="paused_by_admin",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="bannerad",
            name="admin_note",
            field=models.TextField(blank=True, default=""),
            preserve_default=False,
        ),
    ]
