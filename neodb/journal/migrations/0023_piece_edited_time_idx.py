from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    """Index edited_time of the indexable pieces for the index catch-up job.

    CREATE INDEX CONCURRENTLY must run outside a transaction (atomic =
    False), so the tables are never blocked while the indexes build.
    """

    atomic = False

    dependencies = [
        ("journal", "0022_wrappeddeck"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name=model_name,
            index=models.Index(
                fields=["edited_time"], name=f"{model_name}_edited_time_idx"
            ),
        )
        for model_name in (
            "shelfmember",
            "comment",
            "review",
            "collection",
            "note",
            "article",
        )
    ]
