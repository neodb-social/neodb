import json
import zipfile
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from catalog.models import Edition, Place
from journal.exporters import CsvExporter, NdjsonExporter
from journal.importers import CsvImporter, NdjsonImporter
from journal.models import Event, EventStatus, local_times
from users.models import User

NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.django_db(databases="__all__")
class TestEventExportImport:
    @pytest.fixture(autouse=True)
    def setup_data(self, tmp_path, settings):
        settings.MEDIA_ROOT = str(tmp_path)
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Export Cafe"}]
        )
        self.book = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "Export Book"}]
        )
        self.user1 = User.register(email="evexp@test.com", username="evexp")
        self.user2 = User.register(email="evimp@test.com", username="evimp")
        self.meeting = Event.update_local_event(
            self.user1.identity,
            title="Book club",
            body="Chapter *one*",
            start_time=datetime(2026, 12, 12, 19, 0, tzinfo=NEW_YORK),
            end_time=datetime(2026, 12, 12, 21, 0, tzinfo=NEW_YORK),
            timezone="America/New_York",
            place=self.place,
            related_item=self.book,
            tags=["books"],
            visibility=1,
        )
        self.meeting.cancel()
        start, end = local_times(date(2026, 12, 24), None, None, None, NEW_YORK, True)
        self.party = Event.update_local_event(
            self.user1.identity,
            title="Party",
            start_time=start,
            end_time=end,
            all_day=True,
            timezone="America/New_York",
            location_name="Back room",
            address="12 Main St",
            online_url="https://meet.example/party",
            rsvp_enabled=False,
        )

    def _imported(self) -> list[Event]:
        return list(
            Event.objects.filter(owner=self.user2.identity).order_by("start_time")
        )

    def _check(self, meeting: Event, party: Event, full: bool) -> None:
        assert meeting.title == "Book club"
        assert meeting.body == "Chapter *one*"
        assert meeting.start_time == self.meeting.start_time
        assert meeting.end_time == self.meeting.end_time
        assert meeting.timezone == "America/New_York"
        assert meeting.status == EventStatus.CANCELLED
        assert meeting.place == self.place
        assert meeting.related_item == self.book
        assert meeting.normalized_tags == ["books"]
        assert meeting.latest_post is not None
        assert party.all_day
        assert party.start_time == self.party.start_time
        assert party.end_time == self.party.end_time
        assert party.location_name == "Back room"
        assert party.address == "12 Main St"
        assert party.online_url == "https://meet.example/party"
        if full:
            assert meeting.visibility == 1
            # the AS time has milliseconds
            delta = meeting.created_time - self.meeting.created_time
            assert abs(delta) < timedelta(milliseconds=1)
            assert meeting.sequence == self.meeting.sequence
            assert meeting.rsvp_enabled
            assert not party.rsvp_enabled

    def test_ndjson_round_trip(self):
        exporter = NdjsonExporter.create(user=self.user1)
        exporter.run()
        export_path = exporter.local_path()
        with zipfile.ZipFile(export_path) as zf:
            journal = zf.read("journal.ndjson").decode()
            catalog = zf.read("catalog.ndjson").decode()
        records = [json.loads(line) for line in journal.splitlines()[1:]]
        assert len([r for r in records if r.get("type") == "Event"]) == 2
        assert self.place.absolute_url in catalog
        assert self.book.absolute_url in catalog
        importer = NdjsonImporter.create(
            user=self.user2, file=export_path, visibility=0
        )
        importer.run()
        assert importer.metadata["failed"] == 0
        self._check(*self._imported(), full=True)
        importer = NdjsonImporter.create(
            user=self.user2, file=export_path, visibility=0
        )
        importer.run()
        assert len(self._imported()) == 2

    def test_ndjson_without_the_switch_reads_on(self, tmp_path):
        exporter = NdjsonExporter.create(user=self.user1)
        exporter.run()
        older = tmp_path / "older.zip"
        with (
            zipfile.ZipFile(exporter.local_path()) as zf,
            zipfile.ZipFile(older, "w") as out,
        ):
            for name in zf.namelist():
                data = zf.read(name)
                if name == "journal.ndjson":
                    lines = data.decode().splitlines()
                    records = [json.loads(line) for line in lines[1:]]
                    for record in records:
                        record.pop("rsvp_enabled", None)
                    data = "\n".join(
                        [lines[0], *(json.dumps(r) for r in records)]
                    ).encode()
                out.writestr(name, data)
        importer = NdjsonImporter.create(user=self.user2, file=str(older), visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0
        # the party was off, and its object tells external: read as on
        assert [e.rsvp_enabled for e in self._imported()] == [True, True]

    def test_csv_round_trip(self):
        exporter = CsvExporter.create(user=self.user1)
        exporter.run()
        export_path = exporter.local_path()
        with zipfile.ZipFile(export_path) as zf:
            assert "event.csv" in zf.namelist()
        importer = CsvImporter.create(user=self.user2, file=export_path, visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0
        self._check(*self._imported(), full=False)
        importer = CsvImporter.create(user=self.user2, file=export_path, visibility=0)
        importer.run()
        assert importer.metadata["skipped"] >= 2
        assert len(self._imported()) == 2
