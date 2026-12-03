# Merge the class-management and startup-wizard migration branches.
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("academy", "0016_dashboard_guide_progress"),
        ("academy", "0004_startup_site_contact_fields"),
    ]

    operations = []
