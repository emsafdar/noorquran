from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("academy", "0014_unset_countries_kpi"),
    ]

    operations = [
        migrations.AddField(
            model_name="lesson",
            name="progress_report",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="lesson",
            name="homework_detail",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="lesson",
            name="teacher_remarks",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="attempt",
            name="remarks",
            field=models.TextField(blank=True, default=""),
        ),
    ]
