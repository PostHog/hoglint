from django.db import migrations

from products.reports.backend.migrations._helpers import reorder_point  # noqa: F401


class Migration(migrations.Migration):
    dependencies = [("posthog", "0001_initial")]
    operations = []
