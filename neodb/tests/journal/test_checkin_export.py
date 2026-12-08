import csv
import io
import json
import zipfile
from io import BytesIO

import pytest
from django.core.files.base import ContentFile
from django.utils.dateparse import parse_datetime
from PIL import Image

from catalog.models import Movie, Place, PlaceType
from journal.exporters import CsvExporter, NdjsonExporter
from journal.importers import CsvImporter, NdjsonImporter
from journal.models import Attachment, Checkin, Mark, ShelfType
from users.models import User


def _photo(owner) -> Attachment:
    buf = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    return Attachment.register(
        owner, ContentFile(buf.getvalue()), "png", mimetype="image/png"
    )


@pytest.mark.django_db(databases="__all__")
class TestCheckinExportImport:
    @pytest.fixture(autouse=True)
    def setup_data(self, tmp_path, settings):
        settings.MEDIA_ROOT = str(tmp_path)
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Export Hall"}],
            place_type=PlaceType.MUSIC_VENUE,
        )
        self.movie = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "Export Movie"}]
        )
        self.user1 = User.register(email="ciexp@test.com", username="ciexp")
        self.user2 = User.register(email="ciimp@test.com", username="ciimp")
        self.dt = parse_datetime("2021-01-01T10:00:00Z")
        self.dt2 = parse_datetime("2021-02-01T10:00:00Z")
        Checkin.check_in(
            self.user1.identity,
            self.place,
            "first visit",
            visibility=1,
            created_time=self.dt,
            related_item=self.movie,
            attachments=[_photo(self.user1.identity)],
        )
        Checkin.check_in(
            self.user1.identity, self.place, "second visit", created_time=self.dt2
        )

    def _imported(self) -> list[Checkin]:
        return list(
            Checkin.objects.filter(owner=self.user2.identity, item=self.place).order_by(
                "created_time"
            )
        )

    def test_ndjson_round_trip(self):
        exporter = NdjsonExporter.create(user=self.user1)
        exporter.run()
        export_path = exporter.local_path()
        with zipfile.ZipFile(export_path) as zf:
            journal = zf.read("journal.ndjson").decode()
            catalog = zf.read("catalog.ndjson").decode()
        records = [json.loads(line) for line in journal.splitlines()[1:]]
        checkins = [r for r in records if r.get("type") == "Checkin"]
        assert len(checkins) == 2
        assert self.movie.absolute_url in catalog

        importer = NdjsonImporter.create(
            user=self.user2, file=export_path, visibility=0
        )
        importer.run()
        assert importer.metadata["failed"] == 0
        first, second = self._imported()
        assert first.created_time == self.dt
        assert first.content == "first visit"
        assert first.related_item == self.movie
        assert first.visibility == 1
        assert first.attachment_records.count() == 1
        assert first.latest_post is not None
        assert second.created_time == self.dt2
        assert second.related_item is None
        assert Mark(self.user2.identity, self.place).shelf_type == ShelfType.COMPLETE

        importer = NdjsonImporter.create(
            user=self.user2, file=export_path, visibility=0
        )
        importer.run()
        assert len(self._imported()) == 2

    def test_csv_round_trip(self):
        exporter = CsvExporter.create(user=self.user1)
        exporter.run()
        export_path = exporter.local_path()
        with zipfile.ZipFile(export_path) as zf:
            rows = list(
                csv.DictReader(io.StringIO(zf.read("place_checkin.csv").decode()))
            )
        assert [r["content"] for r in rows] == ["first visit", "second visit"]
        assert self.movie.absolute_url in rows[0]["related_links"]

        importer = CsvImporter.create(user=self.user2, file=export_path, visibility=2)
        importer.run()
        assert importer.metadata["failed"] == 0
        first, second = self._imported()
        assert first.created_time == self.dt
        assert first.related_item == self.movie
        assert first.visibility == 2
        assert second.content == "second visit"
        assert Mark(self.user2.identity, self.place).shelf_type == ShelfType.COMPLETE

        importer = CsvImporter.create(user=self.user2, file=export_path, visibility=2)
        importer.run()
        assert len(self._imported()) == 2
