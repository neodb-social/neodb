from django.db import migrations

from catalog.common.migrations import enqueue_migration_job


def queue_edition_dates(apps, schema_editor):
    enqueue_migration_job("backfill_edition_dates_20261201")


class Migration(migrations.Migration):
    dependencies = [("catalog", "0028_recommendationdismissal")]
    operations = [migrations.RunPython(queue_edition_dates, migrations.RunPython.noop)]
