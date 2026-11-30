from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("academy", "0009_purge_assigned_scheduling_slots"),
    ]

    operations = [
        migrations.AddField(
            model_name="classslot",
            name="weekdays",
            field=models.JSONField(blank=True, default=list),
        ),
    ]
