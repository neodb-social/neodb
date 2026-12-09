import datetime
import os

import pytest
from django.utils import timezone

from catalog.models import ExternalResource, IdType, Place
from catalog.sites.osm import OpenStreetMap, PhotonPlace
from common.models import SiteConfig
from journal.importers import SwarmImporter
from journal.importers import checkin as checkin_import
from journal.importers.checkin import IMPORT_REF_KEY
from journal.models import Checkin, Mark, ShelfType
from takahe.models import FanOut, Post
from users.models import Task, TaskCancelled, User
from tests.journal.checkin_import_data import swarm_checkin, swarm_file, swarm_zip

pytestmark = pytest.mark.django_db(databases="__all__")

LAT, LON = 10.0, 20.0


@pytest.fixture(autouse=True)
def _isolated(isolated_cache, monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    monkeypatch.setattr(checkin_import.Pacer, "wait", lambda self: None)
    monkeypatch.setattr(
        checkin_import.nominatim_limiter, "acquire", lambda *a, **k: None
    )


@pytest.fixture
def photon(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []

    def search(name, latitude, longitude, size=10):
        calls.append((name, latitude, longitude))
        return []

    monkeypatch.setattr(OpenStreetMap, "venue_search", staticmethod(search))
    return calls


@pytest.fixture
def user() -> User:
    return User.register(email="swarm-import@example.com", username="swarmimport")


@pytest.fixture
def place() -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "fr", "text": "Café Synthétique"}],
        latitude=LAT,
        longitude=LON,
    )


def _run(user, tmp_path, items, visibility: int = 2, name="export.zip") -> Task:
    path = tmp_path / name
    path.write_bytes(swarm_zip({"checkins1.json": swarm_file(items)}))
    task = SwarmImporter.create(user, visibility=visibility, file=str(path))
    task.run()
    task.refresh_from_db()
    return task


def _checkins(user) -> list[Checkin]:
    return list(Checkin.objects.filter(owner=user.identity).order_by("created_time"))


def test_import_with_original_time_and_text(user, place, photon, tmp_path):
    task = _run(
        user,
        tmp_path,
        [swarm_checkin(shout="Coffee with @friend", created="2019-05-04 09:08:07")],
    )
    assert task.metadata["imported"] == 1
    (checkin,) = _checkins(user)
    assert checkin.item == place
    assert checkin.created_time == datetime.datetime(
        2019, 5, 4, 9, 8, 7, tzinfo=datetime.UTC
    )
    assert checkin.content == "Coffee with ＠friend"
    assert checkin.visibility == 2
    assert checkin.metadata[IMPORT_REF_KEY] == "swarm:5f0000000000000000000001"
    assert photon == []


def test_post_is_never_delivered(user, place, photon, tmp_path):
    _run(user, tmp_path, [swarm_checkin(shout="#coffee time")], visibility=0)
    (checkin,) = _checkins(user)
    post = checkin.latest_post
    assert post is not None
    assert post.state == "fanned_out"
    assert post.published == checkin.created_time
    assert FanOut.objects.filter(subject_post=post).count() == 0
    assert not post.mentions.exists()


@pytest.mark.parametrize(
    "chosen,in_swarm,expected",
    [
        (0, "public", 0),
        (1, "public", 1),
        (2, "public", 2),
        (0, "friends", 1),
        (0, "private", 2),
        (1, "closeFriends", 2),
    ],
)
def test_visibility(user, place, photon, tmp_path, chosen, in_swarm, expected):
    _run(user, tmp_path, [swarm_checkin(visibility=in_swarm)], visibility=chosen)
    (checkin,) = _checkins(user)
    assert checkin.visibility == expected


def test_first_visit_marks_the_place_been_there(user, place, photon, tmp_path):
    items = [
        swarm_checkin(checkin_id="late", created="2021-01-01 10:00:00"),
        swarm_checkin(checkin_id="early", created="2018-01-01 10:00:00"),
    ]
    _run(user, tmp_path, items)
    mark = Mark(user.identity, place)
    assert mark.shelf_type == ShelfType.COMPLETE
    assert mark.created_time == datetime.datetime(2018, 1, 1, 10, tzinfo=datetime.UTC)
    assert mark.visibility == 2
    # the mark has no post of its own
    assert mark.shelfmember is not None and mark.shelfmember.latest_post is None


def test_import_again_skips(user, place, photon, tmp_path):
    items = [
        swarm_checkin(checkin_id="a"),
        swarm_checkin(checkin_id="b", created="2020-01-01 00:00:00"),
    ]
    _run(user, tmp_path, items)
    first = _checkins(user)
    first[0].edit("edited", 0)
    task = _run(user, tmp_path, items)
    assert task.metadata["skipped"] == 2
    assert task.metadata["imported"] == 0
    assert len(_checkins(user)) == 2
    # a visit the member deleted is imported again
    first[1].delete()
    task = _run(user, tmp_path, items)
    assert task.metadata["imported"] == 1
    assert len(_checkins(user)) == 2


def test_same_place_and_time_is_skipped(user, place, photon, tmp_path):
    Checkin.check_in(
        user.identity,
        place,
        created_time=datetime.datetime(2019, 5, 4, 9, 8, 7, tzinfo=datetime.UTC),
    )
    task = _run(user, tmp_path, [swarm_checkin(created="2019-05-04 09:08:07")])
    assert task.metadata["skipped"] == 1
    assert len(_checkins(user)) == 1


def test_visit_made_by_another_running_import_is_skipped(
    user, place, photon, tmp_path, monkeypatch
):
    original = SwarmImporter.make_resolver

    def make_resolver(self):
        # after this import read what was imported before
        Checkin(
            owner=user.identity,
            item=place,
            created_time=datetime.datetime(2001, 1, 1, tzinfo=datetime.UTC),
            metadata={IMPORT_REF_KEY: "swarm:5f0000000000000000000001"},
        ).save(post_when_save=False, index_when_save=False)
        return original(self)

    monkeypatch.setattr(SwarmImporter, "make_resolver", make_resolver)
    task = _run(user, tmp_path, [swarm_checkin()])
    assert task.metadata["skipped"] == 1
    assert len(_checkins(user)) == 1


def test_result_counts_and_unresolved_list(user, place, photon, tmp_path):
    items = [
        swarm_checkin(checkin_id="ok"),
        swarm_checkin(checkin_id="bad", created=None),
        swarm_checkin(
            checkin_id="lost1",
            venue_id="lost",
            name="Lost Diner",
            lat=LAT + 1,
            created="2018-02-03 12:00:00",
        ),
        swarm_checkin(
            checkin_id="lost2",
            venue_id="lost",
            name="Lost Diner",
            lat=LAT + 1,
            created="2018-03-04 12:00:00",
        ),
        swarm_checkin(checkin_id="nameless", venue_id=None, name=None),
    ]
    task = _run(user, tmp_path, items)
    m = task.metadata
    assert (m["total"], m["processed"]) == (5, 5)
    assert (m["imported"], m["skipped"], m["unresolved"], m["failed"]) == (1, 0, 3, 1)
    assert m["phase"] == "done"
    lines = m["unresolved_items"]
    assert len(lines) == 2
    assert lines[0].startswith(
        "Lost Diner | 2018-02-03 to 2018-03-04, 2 visits | 11.00000, 20.00010 | place not found"
    )
    assert "no place name" in lines[1]
    assert m["failed_items"] and "no id or time" in m["failed_items"][0]
    assert "1 imported, 0 skipped, 3 not found, 1 failed." in task.message
    assert len(photon) == 1


def test_photon_off_is_told(user, photon, tmp_path):
    SiteConfig.system.photon_url = ""
    task = _run(user, tmp_path, [swarm_checkin()])
    assert task.metadata["unresolved"] == 1
    assert "does not search OpenStreetMap" in task.message
    assert photon == []


def test_place_found_on_openstreetmap(user, tmp_path, monkeypatch):
    monkeypatch.setattr(
        OpenStreetMap,
        "venue_search",
        staticmethod(
            lambda *a, **k: [
                PhotonPlace(
                    "https://www.openstreetmap.org/node/42",
                    "Café Synthétique",
                    LAT,
                    LON + 0.0005,
                    checkin_import.PlaceKind.VENUE,
                )
            ]
        ),
    )
    osm = Place.objects.create(
        localized_title=[{"lang": "fr", "text": "Café Synthétique"}],
        latitude=LAT + 5,
        longitude=LON,
        primary_lookup_id_type=IdType.OpenStreetMap,
        primary_lookup_id_value="node/42",
    )
    ExternalResource.objects.create(
        item=osm,
        id_type=IdType.OpenStreetMap,
        id_value="node/42",
        url="https://www.openstreetmap.org/node/42",
        metadata={"title": "Café Synthétique"},
        scraped_time=timezone.now(),
    )
    task = _run(user, tmp_path, [swarm_checkin()])
    assert task.metadata["imported"] == 1
    assert _checkins(user)[0].item == osm


def test_unresolved_list_is_bounded(user, photon, tmp_path, monkeypatch):
    monkeypatch.setattr(checkin_import, "MAX_UNRESOLVED_LINES", 2)
    items = [
        swarm_checkin(checkin_id=str(i), venue_id=f"v{i}", name=f"Venue {i}")
        for i in range(4)
    ]
    task = _run(user, tmp_path, items)
    assert len(task.metadata["unresolved_items"]) == 3
    assert task.metadata["unresolved_items"][-1] == "and 2 more places"


def test_upload_is_deleted(user, place, photon, tmp_path):
    task = _run(user, tmp_path, [swarm_checkin()])
    assert not os.path.exists(tmp_path / "export.zip")
    assert task.metadata["file"] is None


def test_bad_file_fails_with_a_message(user, photon, tmp_path):
    path = tmp_path / "export.zip"
    path.write_bytes(swarm_zip({"checkins1.json": b"{oops"}))
    task = SwarmImporter.create(user, visibility=2, file=str(path))
    SwarmImporter._execute(task.pk)
    task.refresh_from_db()
    assert task.state == Task.States.failed
    assert "not valid JSON" in task.message
    assert not path.exists()


def test_cancel_stops_the_import(user, place, photon, tmp_path, monkeypatch):
    monkeypatch.setattr(checkin_import, "PROGRESS_SAVE_EVERY", 1)
    items = [
        swarm_checkin(checkin_id=str(i), created=f"2019-05-0{i + 1} 10:00:00")
        for i in range(3)
    ]
    path = tmp_path / "export.zip"
    path.write_bytes(swarm_zip({"checkins1.json": swarm_file(items)}))
    task = SwarmImporter.create(user, visibility=2, file=str(path))
    original = SwarmImporter.import_visit

    def import_visit(self, *args):
        result = original(self, *args)
        fresh = Task.objects.get(pk=self.pk)
        fresh.metadata["phase"] = "cancelled"
        Task.objects.filter(pk=self.pk).update(metadata=fresh.metadata)
        return result

    monkeypatch.setattr(SwarmImporter, "import_visit", import_visit)
    with pytest.raises(TaskCancelled):
        task.run()
    assert len(_checkins(user)) == 1
    assert not path.exists()
    task.refresh_from_db()
    assert task.metadata["phase"] == "cancelled"


def test_future_visit_is_now(user, place, photon, tmp_path):
    later = (timezone.now() + datetime.timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    _run(user, tmp_path, [swarm_checkin(created=later)])
    (checkin,) = _checkins(user)
    assert checkin.created_time <= timezone.now()


def test_no_post_for_other_members_to_see(user, place, photon, tmp_path):
    other = User.register(email="friend@example.com", username="friend")
    _run(user, tmp_path, [swarm_checkin(shout="hi @friend")], visibility=2)
    (checkin,) = _checkins(user)
    post = Post.objects.get(pk=checkin.latest_post_id)
    assert other.identity.pk not in list(post.mentions.values_list("pk", flat=True))
