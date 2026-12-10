import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0032_exhibition"),
    ]

    operations = [
        migrations.AddField(
            model_name="performance",
            name="venue",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="performances",
                to="catalog.place",
                verbose_name="venue",
            ),
        ),
        migrations.AddField(
            model_name="performanceproduction",
            name="venue",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="productions",
                to="catalog.place",
                verbose_name="venue",
            ),
        ),
    ]
