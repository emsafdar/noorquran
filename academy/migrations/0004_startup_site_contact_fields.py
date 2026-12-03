# Persist the additional contact details and legal document links configured in the wizard.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("academy", "0003_startupsetup"),
    ]

    operations = [
        migrations.AddField(
            model_name="sitesettings",
            name="tiktok",
            field=models.URLField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="sitesettings",
            name="contact_email",
            field=models.EmailField(blank=True, default="", max_length=254),
        ),
        migrations.AddField(
            model_name="sitesettings",
            name="address",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
        migrations.AddField(
            model_name="sitesettings",
            name="logo_url",
            field=models.URLField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="page",
            name="attachment_url",
            field=models.URLField(blank=True, default=""),
        ),
    ]
