import csv
import io
import json
import zipfile
from io import BytesIO

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from PIL import Image

from catalog.models import Movie, Place, PlaceType
from journal.exporters import CsvExporter, NdjsonExporter
from journal.importers import CsvImporter, NdjsonImporter
from journal.models import (
    MAX_CHECKIN_PHOTOS,
    Attachment,
    Checkin,
    Mark,
    PiecePost,
    ShelfType,
)
from journal.models.checkin import MADE_BY_CHECKIN_KEY, PLACE_PHRASE_CLASS
from journal.search import JournalIndex
from takahe.models import Post
from takahe.utils import Takahe
from users.models import User


def _photo(owner) -> Attachment:
    buf = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    return Attachment.register(
        owner, ContentFile(buf.getvalue()), "png", mimetype="image/png"
    )


def _post_count(user: User) -> int:
    return (
        Post.objects.filter(author_id=user.identity.pk)
        .exclude(state__in=["deleted", "deleted_fanned_out"])
        .count()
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
        (member,) = [r for r in records if r.get("type") == "ShelfMember"]
        made_by = Checkin.objects.get(owner=self.user1.identity, created_time=self.dt)
        assert member["metadata"][MADE_BY_CHECKIN_KEY] == made_by.uuid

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
        mark = Mark(self.user2.identity, self.place)
        assert mark.shelf_type == ShelfType.COMPLETE
        # the been-there mark had no post, and gets none; it names the
        # imported check-in
        assert _post_count(self.user2) == 2
        assert mark.shelfmember
        assert mark.shelfmember.metadata[MADE_BY_CHECKIN_KEY] == first.uuid

        importer = NdjsonImporter.create(
            user=self.user2, file=export_path, visibility=0
        )
        importer.run()
        assert len(self._imported()) == 2
        assert _post_count(self.user2) == 2

    def test_ndjson_photo_limit(self, tmp_path):
        exporter = NdjsonExporter.create(user=self.user1)
        exporter.run()
        with zipfile.ZipFile(exporter.local_path()) as zf:
            names = zf.namelist()
            files = {n: zf.read(n) for n in names}
        lines = files["journal.ndjson"].decode().splitlines()
        for i, line in enumerate(lines):
            r = json.loads(line)
            if r.get("type") == "Checkin" and r.get("attachments"):
                r["attachments"] = r["attachments"] * (MAX_CHECKIN_PHOTOS + 2)
                lines[i] = json.dumps(r)
        files["journal.ndjson"] = ("\n".join(lines) + "\n").encode()
        path = str(tmp_path / "many.zip")
        with zipfile.ZipFile(path, "w") as zf:
            for n in names:
                zf.writestr(n, files[n])
        importer = NdjsonImporter.create(user=self.user2, file=path, visibility=0)
        importer.run()
        first = self._imported()[0]
        assert first.attachment_records.count() == MAX_CHECKIN_PHOTOS
        # the files past the limit were not stored
        assert (
            Attachment.objects.filter(owner=self.user2.identity).count()
            == MAX_CHECKIN_PHOTOS
        )

    def _rewrite(self, path: str, name: str, change, out: str) -> str:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            files = {n: zf.read(n) for n in names}
        files[name] = change(files[name].decode()).encode()
        with zipfile.ZipFile(out, "w") as zf:
            for n in names:
                zf.writestr(n, files[n])
        return out

    def test_future_visit_imports_as_now(self, tmp_path):
        future = "2999-01-01T00:00:00+00:00"
        exporter = NdjsonExporter.create(user=self.user1)
        exporter.run()

        def to_future(text: str) -> str:
            lines = text.splitlines()
            for i, line in enumerate(lines):
                r = json.loads(line)
                if r.get("type") == "Checkin":
                    r["content"]["published"] = future
                    lines[i] = json.dumps(r)
            return "\n".join(lines) + "\n"

        path = self._rewrite(
            exporter.local_path(), "journal.ndjson", to_future, str(tmp_path / "f.zip")
        )
        before = timezone.now()
        NdjsonImporter.create(user=self.user2, file=path, visibility=0).run()
        times = [c.created_time for c in self._imported()]
        assert len(times) == 2
        assert all(before <= t <= timezone.now() for t in times)

        exporter = CsvExporter.create(user=self.user1)
        exporter.run()

        def csv_to_future(text: str) -> str:
            rows = list(csv.DictReader(io.StringIO(text)))
            out = io.StringIO()
            writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            for r in rows:
                writer.writerow({**r, "timestamp": future})
            return out.getvalue()

        user3 = User.register(email="cifut@test.com", username="cifut")
        path = self._rewrite(
            exporter.local_path(),
            "place_checkin.csv",
            csv_to_future,
            str(tmp_path / "f-csv.zip"),
        )
        before = timezone.now()
        CsvImporter.create(user=user3, file=path, visibility=0).run()
        checkin = Checkin.objects.filter(owner=user3.identity).first()
        assert checkin is not None
        assert before <= checkin.created_time <= timezone.now()

    @pytest.mark.parametrize("fmt", ["ndjson", "csv"])
    def test_wish_with_a_post_round_trip(self, fmt):
        wished = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Wished Hall"}],
            place_type=PlaceType.MUSEUM,
        )
        Mark(self.user1.identity, wished).update(
            ShelfType.WISHLIST, "Must see", None, [], 0
        )
        Checkin.check_in(self.user1.identity, wished, "at last")
        member = Mark(self.user1.identity, wished).shelfmember
        # a shelf change drops the link to the post of the wish
        assert member and member.latest_post is None
        cls = (
            (NdjsonExporter, NdjsonImporter)
            if fmt == "ndjson"
            else (
                CsvExporter,
                CsvImporter,
            )
        )
        exporter = cls[0].create(user=self.user1)
        exporter.run()
        cls[1].create(user=self.user2, file=exporter.local_path(), visibility=0).run()
        imported = Mark(self.user2.identity, wished)
        assert imported.shelf_type == ShelfType.COMPLETE
        assert imported.shelfmember and imported.shelfmember.latest_post is None
        # one post for each of the three visits, none for a mark
        assert _post_count(self.user2) == 3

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
        with zipfile.ZipFile(export_path) as zf:
            marks = list(
                csv.DictReader(io.StringIO(zf.read("place_mark.csv").decode()))
            )
        assert self.dt
        assert [m["made_by_checkin"] for m in marks] == [self.dt.isoformat()]

        importer = CsvImporter.create(user=self.user2, file=export_path, visibility=2)
        importer.run()
        assert importer.metadata["failed"] == 0
        first, second = self._imported()
        assert first.created_time == self.dt
        assert first.related_item == self.movie
        assert first.visibility == 2
        assert second.content == "second visit"
        mark = Mark(self.user2.identity, self.place)
        assert mark.shelf_type == ShelfType.COMPLETE
        assert _post_count(self.user2) == 2
        assert mark.shelfmember
        assert mark.shelfmember.metadata[MADE_BY_CHECKIN_KEY] == first.uuid

        importer = CsvImporter.create(user=self.user2, file=export_path, visibility=2)
        importer.run()
        assert len(self._imported()) == 2
        assert _post_count(self.user2) == 2


@pytest.mark.django_db(databases="__all__")
class TestLinkedCheckinExportImport:
    @pytest.fixture(autouse=True)
    def setup_data(self, tmp_path, settings):
        settings.MEDIA_ROOT = str(tmp_path)
        self.tmp_path = tmp_path
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Export Cinema"}]
        )
        self.movie = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "Linked Movie"}]
        )
        self.user1 = User.register(email="lnexp@test.com", username="lnexp")
        self.user2 = User.register(email="lnimp@test.com", username="lnimp")
        self.dt = parse_datetime("2021-03-01T10:00:00Z")
        Mark(self.user1.identity, self.movie).update(
            ShelfType.COMPLETE,
            "seen",
            None,
            [],
            0,
            created_time=self.dt,
            place=self.place,
        )

    def _linked(self, user: User) -> Checkin:
        return Checkin.objects.get(owner=user.identity, item=self.place)

    def test_ndjson(self):
        exporter = NdjsonExporter.create(user=self.user1)
        exporter.run()
        export_path = exporter.local_path()
        with zipfile.ZipFile(export_path) as zf:
            names = zf.namelist()
            files = {n: zf.read(n) for n in names}
        lines = files["journal.ndjson"].decode().splitlines()
        records = [json.loads(line) for line in lines[1:]]
        (record,) = [r for r in records if r.get("type") == "Checkin"]
        assert record["source"] == {
            "type": "ShelfMember",
            "withRegardTo": self.movie.absolute_url,
            "pastVisit": False,
        }

        importer = NdjsonImporter.create(
            user=self.user2, file=export_path, visibility=0
        )
        importer.run()
        assert importer.metadata["failed"] == 0
        checkin = self._linked(self.user2)
        member = Mark(self.user2.identity, self.movie).shelfmember
        assert member and checkin.source_piece == member
        assert checkin.embedded
        assert checkin.created_time == self.dt
        # the post of the mark, made before the visit, now tells it
        post = member.latest_post
        assert post and "Export Cinema" in post.content
        assert checkin.latest_post == post

        # an export of an older version names no source
        user3 = User.register(email="lnold@test.com", username="lnold")
        for i, line in enumerate(lines):
            r = json.loads(line)
            if r.get("type") == "Checkin":
                r.pop("source")
            lines[i] = json.dumps(r)
        files["journal.ndjson"] = ("\n".join(lines) + "\n").encode()
        old_path = str(self.tmp_path / "old.zip")
        with zipfile.ZipFile(old_path, "w") as zf:
            for n in names:
                zf.writestr(n, files[n])
        importer = NdjsonImporter.create(user=user3, file=old_path, visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0
        checkin = self._linked(user3)
        assert checkin.source_id is None
        assert checkin.related_item == self.movie
        assert checkin.latest_post is not None
        # a mark that no check-in made is posted as before
        old_member = Mark(user3.identity, self.movie).shelfmember
        assert old_member and old_member.latest_post is not None

    def test_ndjson_reimport_links_a_standalone_visit(self):
        exporter = NdjsonExporter.create(user=self.user1)
        exporter.run()
        path = exporter.local_path()
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            files = {n: zf.read(n).decode() for n in names}
        lines = files["journal.ndjson"].splitlines()
        old = []
        for line in lines:
            r = json.loads(line)
            if r.get("type") == "Checkin":
                r.pop("source")
            old.append(json.dumps(r))
        old_path = str(self.tmp_path / "standalone.zip")
        with zipfile.ZipFile(old_path, "w") as zf:
            for n in names:
                zf.writestr(n, files[n])
            zf.writestr("journal.ndjson", "\n".join(old) + "\n")
        user = User.register(email="lnre@test.com", username="lnre")
        NdjsonImporter.create(user=user, file=old_path, visibility=0).run()
        standalone = self._linked(user)
        own_post = standalone.latest_post
        assert standalone.source_id is None and own_post is not None
        # the newer archive links the visit to the mark
        Checkin.objects.filter(pk=standalone.pk).update(edited_time=self.dt)
        importer = NdjsonImporter.create(user=user, file=path, visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0
        checkin = self._linked(user)
        member = Mark(user.identity, self.movie).shelfmember
        assert member and checkin.source_piece == member and checkin.embedded
        assert own_post.pk not in checkin.all_post_ids
        assert checkin.latest_post == member.latest_post

    def _two_current(self, fmt: str) -> str:
        """An archive with a second current visit of the mark, a month later."""
        later = "2021-04-01T10:00:00+00:00"
        exporter = (NdjsonExporter if fmt == "ndjson" else CsvExporter).create(
            user=self.user1
        )
        exporter.run()
        path = exporter.local_path()
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            files = {n: zf.read(n).decode() for n in names}
        if fmt == "ndjson":
            lines = files["journal.ndjson"].splitlines()
            (r,) = [r for r in map(json.loads, lines[1:]) if r.get("type") == "Checkin"]
            r["content"]["published"] = later
            files["journal.ndjson"] = "\n".join([*lines, json.dumps(r)]) + "\n"
        else:
            rows = list(csv.DictReader(io.StringIO(files["place_checkin.csv"])))
            out = io.StringIO()
            writer = csv.DictWriter(out, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows([*rows, {**rows[0], "timestamp": later}])
            files["place_checkin.csv"] = out.getvalue()
        out_path = str(self.tmp_path / f"two-{fmt}.zip")
        with zipfile.ZipFile(out_path, "w") as zf:
            for n in names:
                zf.writestr(n, files[n])
        return out_path

    @pytest.mark.parametrize("fmt", ["ndjson", "csv"])
    def test_one_current_visit_per_mark(self, fmt):
        path = self._two_current(fmt)
        importer = (NdjsonImporter if fmt == "ndjson" else CsvImporter).create(
            user=self.user2, file=path, visibility=0
        )
        importer.run()
        assert importer.metadata["failed"] == 0
        member = Mark(self.user2.identity, self.movie).shelfmember
        visits = list(
            Checkin.objects.filter(source_id=member.pk).order_by("created_time")  # type: ignore
        )
        assert [c.past_visit for c in visits] == [True, False]
        assert Checkin.current_for(member) == visits[1]  # type: ignore
        past, current = visits
        post = member.latest_post  # type: ignore
        # the latest post of the mark tells only the current visit
        assert post and post.pk in current.all_post_ids
        assert post.pk not in past.all_post_ids
        assert JournalIndex.piece_to_doc(past)["id"] != str(post.pk)
        # a post that does not tell a visit is left as it is
        assert not Takahe.remove_from_post(
            post.pk, past.absolute_url, PLACE_PHRASE_CLASS
        )
        past.delete()
        post = Post.objects.get(pk=post.pk)
        assert "location" in post.type_data["object"]
        assert PLACE_PHRASE_CLASS in post.content

    def _private_place_export(self) -> tuple[Movie, Place, dict[str, str]]:
        """A public visit made "only me" later, at a time with microseconds,
        which the mark it made must still match after an import."""
        place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Quiet Cinema"}]
        )
        movie = Movie.objects.create(localized_title=[{"lang": "en", "text": "Quiet"}])
        seen = parse_datetime("2021-03-02T10:00:00.123456Z")
        Mark(self.user1.identity, movie).update(
            ShelfType.COMPLETE, "seen", None, [], 0, created_time=seen, place=place
        )
        made = Mark(self.user1.identity, place).shelfmember
        assert made and made.visibility == 0
        Mark(self.user1.identity, movie).update(
            ShelfType.COMPLETE, "seen", None, [], 0, place_private=True
        )
        visit = Checkin.objects.get(owner=self.user1.identity, item=place)
        made = Mark(self.user1.identity, place).shelfmember
        assert made and made.visibility == 2
        assert made.metadata[MADE_BY_CHECKIN_KEY] == visit.uuid
        exporter = CsvExporter.create(user=self.user1)
        exporter.run()
        with zipfile.ZipFile(exporter.local_path()) as zf:
            files = {n: zf.read(n).decode() for n in zf.namelist()}
        rows = list(csv.DictReader(io.StringIO(files["place_checkin.csv"])))
        assert [r["source"] for r in rows] == ["mark", "mark private"]
        marks = list(csv.DictReader(io.StringIO(files["place_mark.csv"])))
        assert [m["made_by_checkin"] for m in marks] == [
            self.dt.isoformat(),  # type: ignore
            "2021-03-02T10:00:00.123456+00:00",
        ]
        return movie, place, files

    def _import_csv(self, files: dict[str, str]) -> None:
        path = str(self.tmp_path / "private.zip")
        with zipfile.ZipFile(path, "w") as zf:
            for n, text in files.items():
                zf.writestr(n, text)
        importer = CsvImporter.create(user=self.user2, file=path, visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0

    def test_csv_keeps_the_private_place(self):
        movie, place, files = self._private_place_export()
        self._import_csv(files)
        checkin = Checkin.objects.get(owner=self.user2.identity, item=place)
        member = Mark(self.user2.identity, movie).shelfmember
        assert member and checkin.source_piece == member
        assert checkin.visibility == 2 and checkin.place_private_for(0)
        post = member.latest_post
        assert post and post.visibility == Takahe.Visibilities.public
        obj = (post.type_data or {})["object"]
        assert "Checkin" not in [o["type"] for o in obj.get("relatedWith", [])]
        assert "location" not in obj and PLACE_PHRASE_CLASS not in post.content
        # the mark of the place is as private as the visit, with no post
        made = Mark(self.user2.identity, place).shelfmember
        assert made and made.visibility == 2 and made.latest_post is None
        assert made.metadata[MADE_BY_CHECKIN_KEY] == checkin.uuid

    def test_csv_private_place_without_its_mark(self):
        movie, place, files = self._private_place_export()
        header = files["movie_mark.csv"].splitlines()[0]
        files["movie_mark.csv"] = header + "\n"
        self._import_csv(files)
        assert Mark(self.user2.identity, movie).shelfmember is None
        checkin = Checkin.objects.get(owner=self.user2.identity, item=place)
        assert checkin.source_id is None and checkin.visibility == 2
        assert checkin.latest_post
        assert checkin.latest_post.visibility == Takahe.Visibilities.mentioned

    @pytest.mark.parametrize("fmt", ["ndjson", "csv"])
    def test_a_mark_with_no_post_that_no_checkin_made(self, fmt):
        """As a mark whose post failed: without the marker it posts."""
        other = Movie.objects.create(localized_title=[{"lang": "en", "text": "Other"}])
        Mark(self.user1.identity, other).update(ShelfType.COMPLETE, "fine", None, [], 0)
        member = Mark(self.user1.identity, other).shelfmember
        assert member
        PiecePost.objects.filter(piece=member).delete()
        exporter = (NdjsonExporter if fmt == "ndjson" else CsvExporter).create(
            user=self.user1
        )
        exporter.run()
        importer = (NdjsonImporter if fmt == "ndjson" else CsvImporter).create(
            user=self.user2, file=exporter.local_path(), visibility=0
        )
        importer.run()
        assert importer.metadata["failed"] == 0
        imported = Mark(self.user2.identity, other).shelfmember
        assert imported and imported.latest_post is not None
        assert MADE_BY_CHECKIN_KEY not in imported.metadata

    def test_csv_short_rows(self):
        """A file written before the new columns, or cut short, has rows
        that lack the last columns."""
        exporter = CsvExporter.create(user=self.user1)
        exporter.run()
        path = exporter.local_path()
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            files = {n: zf.read(n).decode() for n in names}
        widths = {"movie_mark.csv": 8, "place_checkin.csv": 4}
        for name, width in widths.items():
            header, *rows = list(csv.reader(io.StringIO(files[name])))
            out = io.StringIO()
            csv.writer(out).writerows([header, *[r[:width] for r in rows]])
            files[name] = out.getvalue()
        short_path = str(self.tmp_path / "short.zip")
        with zipfile.ZipFile(short_path, "w") as zf:
            for n in names:
                zf.writestr(n, files[n])
        importer = CsvImporter.create(user=self.user2, file=short_path, visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0
        member = Mark(self.user2.identity, self.movie).shelfmember
        assert member and member.latest_post is not None
        checkin = self._linked(self.user2)
        assert checkin.source_id is None and checkin.content == ""

    def test_csv(self):
        exporter = CsvExporter.create(user=self.user1)
        exporter.run()
        export_path = exporter.local_path()
        with zipfile.ZipFile(export_path) as zf:
            rows = list(
                csv.DictReader(io.StringIO(zf.read("place_checkin.csv").decode()))
            )
        assert [r["source"] for r in rows] == ["mark"]
        importer = CsvImporter.create(user=self.user2, file=export_path, visibility=0)
        importer.run()
        assert importer.metadata["failed"] == 0
        checkin = self._linked(self.user2)
        member = Mark(self.user2.identity, self.movie).shelfmember
        assert member and checkin.source_piece == member
        assert not checkin.past_visit
        post = member.latest_post
        assert post and "Export Cinema" in post.content
