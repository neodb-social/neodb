from django.db import migrations, models
from django.db.models import Exists, OuterRef


def _mark_lone_comments(apps, schema_editor):
    """A comment with no mark on its item had a post of its own all along."""
    Comment = apps.get_model("journal", "Comment")
    ShelfMember = apps.get_model("journal", "ShelfMember")
    marked = ShelfMember.objects.filter(
        owner_id=OuterRef("owner_id"), item_id=OuterRef("item_id")
    )
    Comment.objects.filter(~Exists(marked)).update(standalone=True)


class Migration(migrations.Migration):
    dependencies = [
        ("journal", "0023_piece_edited_time_idx"),
    ]

    operations = [
        migrations.AddField(
            model_name="comment",
            name="standalone",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(_mark_lone_comments, migrations.RunPython.noop),
    ]
