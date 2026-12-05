from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    """Index Item.edited_time for the periodic index catch-up job.

    CREATE INDEX CONCURRENTLY must run outside a transaction (atomic =
    False), so the table is never blocked while the index builds.
    """

    atomic = False

    dependencies = [
        ("catalog", "0029_edition_release_date"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="item",
            index=models.Index(fields=["edited_time"], name="item_edited_time_idx"),
        ),
    ]
