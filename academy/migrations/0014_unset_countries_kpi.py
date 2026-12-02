from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("academy", "0013_teacherprofilechange"),
    ]

    operations = [
        migrations.AlterField(
            model_name="sitesettings",
            name="kpi_countries",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
    ]
