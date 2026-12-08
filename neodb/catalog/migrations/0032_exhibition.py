import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0031_place"),
    ]

    operations = [
        migrations.AlterField(
            model_name="itemcredit",
            name="role",
            field=models.CharField(
                choices=[
                    ("author", "author"),
                    ("translator", "translator"),
                    ("director", "director"),
                    ("playwright", "playwright"),
                    ("actor", "actor"),
                    ("producer", "producer"),
                    ("artist", "artist"),
                    ("designer", "designer"),
                    ("composer", "composer"),
                    ("choreographer", "choreographer"),
                    ("performer", "performer"),
                    ("host", "host"),
                    ("original_creator", "original creator"),
                    ("crew", "crew"),
                    ("curator", "curator"),
                    ("publisher", "publisher"),
                    ("developer", "developer"),
                    ("production_company", "production company"),
                    ("record_label", "record label"),
                    ("distributor", "distributor"),
                    ("studio", "studio"),
                    ("troupe", "troupe"),
                    ("voice_actor", "voice actor"),
                    ("publishing_house", "publishing house"),
                    ("imprint", "imprint"),
                ],
                max_length=100,
                verbose_name="role",
            ),
        ),
        migrations.AlterField(
            model_name="itempeoplerelation",
            name="role",
            field=models.CharField(
                choices=[
                    ("author", "Author"),
                    ("translator", "Translator"),
                    ("performer", "Performer"),
                    ("actor", "Actor"),
                    ("director", "Director"),
                    ("composer", "Composer"),
                    ("artist", "Artist"),
                    ("voice_actor", "Voice Actor"),
                    ("host", "Host"),
                    ("playwright", "Playwright"),
                    ("designer", "Designer"),
                    ("choreographer", "Choreographer"),
                    ("original_creator", "Original Creator"),
                    ("producer", "Producer"),
                    ("curator", "Curator"),
                    ("publisher", "Publisher"),
                    ("distributor", "Distributor"),
                    ("production_company", "Production Company"),
                    ("record_label", "Record Label"),
                    ("developer", "Developer"),
                    ("studio", "Studio"),
                    ("publishing_house", "Publishing House"),
                    ("troupe", "Troupe"),
                    ("crew", "Crew"),
                ],
                max_length=50,
                verbose_name="role",
            ),
        ),
        migrations.CreateModel(
            name="Exhibition",
            fields=[
                (
                    "item_ptr",
                    models.OneToOneField(
                        auto_created=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        parent_link=True,
                        primary_key=True,
                        serialize=False,
                        to="catalog.item",
                    ),
                ),
                (
                    "opening_date",
                    models.DateField(
                        blank=True, null=True, verbose_name="opening date"
                    ),
                ),
                (
                    "closing_date",
                    models.DateField(
                        blank=True, null=True, verbose_name="closing date"
                    ),
                ),
                (
                    "venue",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="exhibitions",
                        to="catalog.place",
                        verbose_name="venue",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["venue", "opening_date", "closing_date"],
                        name="catalog_exhibition_venue_idx",
                    )
                ],
            },
            bases=("catalog.item",),
        ),
    ]
