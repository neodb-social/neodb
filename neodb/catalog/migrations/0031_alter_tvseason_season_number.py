import django.core.validators
from django.db import migrations

import catalog.models.tv


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0030_item_edited_time_idx"),
    ]

    operations = [
        migrations.AlterField(
            model_name="tvseason",
            name="season_number",
            field=catalog.models.tv.SeasonNumberField(
                null=True,
                validators=[django.core.validators.MinValueValidator(0)],
                verbose_name="season number",
            ),
        ),
    ]
