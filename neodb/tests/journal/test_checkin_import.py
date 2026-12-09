import datetime
import json
import os

import pytest
from auditlog.context import set_actor
from auditlog.models import LogEntry
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.test import Client
from django.utils import timezone

from catalog.common import ResourceContent, SiteManager
from catalog.models import ExternalResource, IdType, Place
from catalog.sites.osm import OpenStreetMap, PhotonPlace
from common.models import SiteConfig
from journal.importers import SwarmImporter
from journal.importers import checkin as checkin_import
from journal.importers.checkin import IMPORT_REF_KEY, CheckinImportCancelled
from journal.models import Checkin, Mark, ShelfMember, ShelfType
from takahe.models import FanOut, Post
from users.models import Task, User
from tests.journal.checkin_import_data import swarm_checkin, swarm_file, swarm_zip

pytestmark = pytest.mark.django_db(databases="__all__")

LAT, LON = 10.0, 20.0


@pytest.fixture(autouse=True)
def _isolated(isolated_cache, monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    monkeypatch.setattr(
        checkin_import.geocoder_limiter, "wait_for_slot", lambda *a, **k: True
    )


@pytest.fixture
def photon(monkeypatch) -> list[tuple]:
    calls: list[tuple] = []

    def search(name, latitude, longitude, size=10, decimals=2):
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


def _assert_quiet(checkin: Checkin) -> None:
    post = checkin.latest_post
    assert post is not None
    assert post.state == "fanned_out"
    assert post.published == checkin.created_time
    assert FanOut.objects.filter(subject_post=post).count() == 0
    assert not post.mentions.exists()


@pytest.mark.parametrize("days_ago", [2000, 1])
def test_post_is_never_delivered(user, place, photon, tmp_path, days_ago):
    when = timezone.now() - datetime.timedelta(days=days_ago)
    created = when.strftime("%Y-%m-%d %H:%M:%S")
    _run(
        user,
        tmp_path,
        [swarm_checkin(shout="#coffee time", created=created)],
        visibility=0,
    )
    (checkin,) = _checkins(user)
    _assert_quiet(checkin)


@pytest.mark.parametrize(
    "chosen,in_swarm,expected",
    [
        (0, "public", 0),
        (1, "public", 1),
        (2, "public", 2),
        (0, "friends", 1),
        (0, "private", 2),
        (1, "closeFriends", 2),
        (0, "secret", 2),
        (0, "", 2),
        (0, None, 0),
        (1, None, 1),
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


def _hold_lock(user) -> BaseDatabaseWrapper:
    """Another session, holding the lock of the member."""
    other = connections["default"].copy()
    with other.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_lock(hashtext(%s))", [f"checkin_import:{user.pk}"]
        )
    return other


def test_second_import_while_one_runs_imports_nothing(user, place, photon, tmp_path):
    other = _hold_lock(user)
    try:
        path = tmp_path / "export.zip"
        path.write_bytes(swarm_zip({"checkins1.json": swarm_file([swarm_checkin()])}))
        task = SwarmImporter.create(user, visibility=2, file=str(path))
        SwarmImporter._execute(task.pk)
        task.refresh_from_db()
        assert task.state == Task.States.failed
        assert task.metadata["phase"] == "failed"
        assert "Another import of check-ins is running" in task.message
        assert task.metadata["imported"] == 0
        assert _checkins(user) == []
        assert not path.exists()
    finally:
        other.close()
    # the lock is free again for the next import
    task = _run(user, tmp_path, [swarm_checkin()])
    assert task.metadata["imported"] == 1


def test_lock_is_released_after_a_run(user, place, photon, tmp_path):
    _run(user, tmp_path, [swarm_checkin()])
    other = connections["default"].copy()
    try:
        with other.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(hashtext(%s))",
                [f"checkin_import:{user.pk}"],
            )
            assert cursor.fetchone()[0] is True
    finally:
        other.close()


def test_refs_are_read_once(user, place, photon, tmp_path, monkeypatch):
    items = [
        swarm_checkin(checkin_id=str(i), created=f"2019-05-0{i + 1} 10:00:00")
        for i in range(5)
    ]
    _run(user, tmp_path, items)
    calls: list[int] = []
    original = Checkin.objects.filter

    def counting(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(Checkin.objects, "filter", counting)
    task = _run(user, tmp_path, items)
    assert task.metadata["skipped"] == 5
    # the refs and the times are read once at the start, not once a visit
    assert len(calls) == 2


def test_result_counts_and_unresolved_list(user, place, photon, tmp_path):
    items = [
        swarm_checkin(checkin_id="ok"),
        swarm_checkin(checkin_id="bad", created=None),
        swarm_checkin(
            checkin_id="lost1",
            venue_id="lost",
            name="Lost Diner",
            lat=LAT + 1.2345,
            created="2018-02-03 12:00:00",
        ),
        swarm_checkin(
            checkin_id="lost2",
            venue_id="lost",
            name="Lost Diner",
            lat=LAT + 1.2345,
            created="2018-03-04 12:00:00",
        ),
        swarm_checkin(checkin_id="dash", venue_id="dash", name="-"),
        swarm_checkin(checkin_id="nowhere", venue_id=None, name=None),
        swarm_checkin(checkin_id="shout", type="shout"),
    ]
    task = _run(user, tmp_path, items)
    m = task.metadata
    assert (m["total"], m["processed"]) == (7, 7)
    assert (m["imported"], m["skipped"], m["unresolved"], m["failed"]) == (1, 2, 3, 1)
    assert m["phase"] == "done"
    assert m["unresolved_items"] == [
        "Lost Diner | 2018-02-03 to 2018-03-04, 2 visits | https://foursquare.com/v/lost | place not found",
        "- | 2019-05-04 | https://foursquare.com/v/dash | no place name",
    ]
    assert m["failed_items"] and "no id or time" in m["failed_items"][0]
    assert "1 imported, 2 skipped, 3 not found, 1 failed." in task.message
    assert "2 check-ins have no venue and were skipped." in task.message
    assert len(photon) == 1
    # where the phone was is kept nowhere
    kept = json.dumps(m) + task.message
    assert "11.23" not in kept and "20.00" not in kept


def test_visit_without_position_is_told(user, photon, tmp_path):
    task = _run(user, tmp_path, [swarm_checkin(lat=None, lng=None)])
    assert task.metadata["unresolved_items"] == [
        "Café Synthétique | 2019-05-04 | https://foursquare.com/v/4b0000000000000000000001 | no position, so matched only by name"
    ]
    assert "Check-ins without a position were matched only" in task.message
    assert photon == []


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


@pytest.mark.parametrize("by", ["phase", "state"])
def test_cancel_stops_the_import(user, place, photon, tmp_path, monkeypatch, by):
    monkeypatch.setattr(checkin_import, "PROGRESS_SAVE_EVERY", 1)
    indexed: list[int] = []
    monkeypatch.setattr(
        SwarmImporter,
        "_index",
        staticmethod(lambda checkins: indexed.extend(c.pk for c in checkins)),
    )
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
        if by == "phase":
            fresh = Task.objects.get(pk=self.pk)
            fresh.metadata["phase"] = "cancelled"
            Task.objects.filter(pk=self.pk).update(metadata=fresh.metadata)
        else:
            Task.objects.filter(pk=self.pk).update(state=Task.States.failed)
        return result

    monkeypatch.setattr(SwarmImporter, "import_visit", import_visit)
    with pytest.raises(CheckinImportCancelled):
        task.run()
    checkins = _checkins(user)
    assert len(checkins) == 1
    # what was imported before the cancel is in the index
    assert indexed == [checkins[0].pk]
    assert not path.exists()
    task.refresh_from_db()
    if by == "phase":
        assert task.metadata["phase"] == "cancelled"


def test_future_visit_is_now(user, place, photon, tmp_path):
    later = (timezone.now() + datetime.timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    _run(user, tmp_path, [swarm_checkin(created=later)])
    (checkin,) = _checkins(user)
    assert checkin.created_time <= timezone.now()
    _assert_quiet(checkin)


@pytest.mark.parametrize(
    "shout",
    [
        "hi @friend",
        "hi @@friend",
        "hi &#64;friend",
        "hi &commat;friend",
        "hi <b>@</b>friend",
        "hi &commat;friend@remote.example",
    ],
)
def test_imported_text_mentions_nobody(
    user, place, photon, tmp_path, monkeypatch, shout
):
    other = User.register(email="friend@example.com", username="friend")

    def no_lookup(*args, **kwargs):
        raise AssertionError("the text of an import is read for mentions")

    monkeypatch.setattr(Post, "mentions_from_content", no_lookup)
    _run(user, tmp_path, [swarm_checkin(shout=shout)], visibility=2)
    (checkin,) = _checkins(user)
    post = Post.objects.get(pk=checkin.latest_post_id)
    assert not post.mentions.exists()
    assert other.identity.pk not in list(post.mentions.values_list("pk", flat=True))
    assert "friend" in post.content


@pytest.mark.parametrize(
    "shout",
    [
        "hi @friend",
        "hi @@friend",
        "hi &#64;friend",
        "hi &#x40;friend",
        "hi <span>@</span>friend",
        "hi x<i></i>@friend",
    ],
)
def test_edit_of_imported_text_mentions_nobody(user, place, photon, tmp_path, shout):
    """An edit reads the text for mentions again, as it does for any post."""
    other = User.register(email="friend@example.com", username="friend")
    _run(user, tmp_path, [swarm_checkin(shout=shout)], visibility=1)
    (checkin,) = _checkins(user)
    checkin.edit(checkin.content, 0)
    post = Post.objects.get(pk=checkin.latest_post_id)
    assert other.identity.pk not in list(post.mentions.values_list("pk", flat=True))
    assert not post.mentions.exists()


def test_edit_reads_mentions_in_text_of_this_site(user, place, photon, tmp_path):
    """The check of the test above: an @ the member types later mentions."""
    other = User.register(email="friend@example.com", username="friend")
    _run(user, tmp_path, [swarm_checkin(shout="hi")], visibility=1)
    (checkin,) = _checkins(user)
    checkin.edit("hi @friend", 0)
    post = Post.objects.get(pk=checkin.latest_post_id)
    assert list(post.mentions.values_list("pk", flat=True)) == [other.identity.pk]


def test_place_added_by_an_import_names_no_member(user, tmp_path, monkeypatch):
    def search(name, latitude, longitude, size=10, decimals=2):
        return [
            PhotonPlace(
                "https://www.openstreetmap.org/node/77",
                "Café Synthétique",
                LAT,
                LON,
                checkin_import.PlaceKind.VENUE,
            )
        ]

    def scrape(self):
        return ResourceContent(
            metadata={
                "title": "Café Synthétique",
                "kind": "venue",
                "place_type": "cafe",
                "latitude": LAT,
                "longitude": LON,
                "address": {},
            }
        )

    monkeypatch.setattr(OpenStreetMap, "venue_search", staticmethod(search))
    monkeypatch.setattr(OpenStreetMap, "scrape", scrape)
    path = tmp_path / "export.zip"
    path.write_bytes(swarm_zip({"checkins1.json": swarm_file([swarm_checkin()])}))
    task = SwarmImporter.create(user, visibility=2, file=str(path))
    # as a worker runs it: in the context of the member as actor
    SwarmImporter._execute(task.pk)
    (checkin,) = _checkins(user)
    place = Place.objects.get(pk=checkin.item_id)
    assert place.history.exists()
    assert set(place.history.values_list("actor_id", flat=True)) == {None}
    assert not LogEntry.objects.filter(actor=user).exists()
    other = User.register(email="visitor@example.com", username="visitor")
    client = Client()
    client.force_login(other, backend="mastodon.auth.OAuth2Backend")
    page = client.get(place.url).content.decode()
    assert "Last edited" not in page
    assert user.identity.url not in page


def test_actor_check_sees_a_member_as_editor(user, monkeypatch):
    """The check of the test above: a place fetched as the member would
    name the member."""

    def scrape(self):
        return ResourceContent(
            metadata={"title": "Other Café", "kind": "venue", "address": {}}
        )

    monkeypatch.setattr(OpenStreetMap, "scrape", scrape)
    with set_actor(user):
        site = SiteManager.get_site_by_url("https://www.openstreetmap.org/node/78")
        assert site is not None
        site.get_resource_ready()
    item = site.get_item()
    assert item is not None and item.last_editor == user


def test_mark_of_an_import_is_quiet(user, place, photon, tmp_path, monkeypatch):
    calls: dict[str, list] = {"records": [], "webhooks": [], "index": []}
    monkeypatch.setattr(
        ShelfMember,
        "sync_bluesky_records",
        lambda self: calls["records"].append(self.pk),
    )
    monkeypatch.setattr(
        ShelfMember,
        "sync_to_webhooks",
        lambda self, action: calls["webhooks"].append(action),
    )
    monkeypatch.setattr(
        ShelfMember, "update_index", lambda self: calls["index"].append(self.pk)
    )
    _run(user, tmp_path, [swarm_checkin()], visibility=0)
    mark = Mark(user.identity, place)
    assert mark.shelf_type == ShelfType.COMPLETE
    assert mark.shelfmember is not None
    assert calls["index"] == [mark.shelfmember.pk]
    assert calls["records"] == [] and calls["webhooks"] == []
    # a mark made on the site the same way still writes and sends them
    other = Place.objects.create(
        localized_title=[{"lang": "en", "text": "Other Place"}],
        latitude=LAT + 1,
        longitude=LON,
    )
    Mark(user.identity, other).update(ShelfType.COMPLETE, publish=False)
    assert len(calls["records"]) == 1 and calls["webhooks"] == ["create"]
