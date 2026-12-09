from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0033_show_venue"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="place",
            index=models.Index(
                fields=["latitude", "longitude"], name="catalog_place_lat_lon_idx"
            ),
        ),
    ]
