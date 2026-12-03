# Generated for the database-backed NoorQuran startup wizard.
from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ("academy", "0002_alter_invoice_status"),
    ]

    operations = [
        migrations.CreateModel(
            name="StartupSetup",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(default="not_started", max_length=16)),
                ("current_step", models.CharField(default="welcome", max_length=40)),
                ("completed_steps", models.JSONField(blank=True, default=list)),
                ("data", models.JSONField(blank=True, default=dict)),
                ("cleanup_history", models.JSONField(blank=True, default=list)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
    ]
