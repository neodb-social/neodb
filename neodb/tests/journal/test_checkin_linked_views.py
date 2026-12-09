import json
import re
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import connection, connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.http import http_date
from django.utils.translation import get_language

from catalog.models import (
    Exhibition,
    ExternalResource,
    IdType,
    Movie,
    Place,
    SiteName,
)
from catalog.common import downloaders
from catalog.common.sites import SiteManager
from catalog.search import ExternalSearchResultItem, Suggestion
from catalog.sites.fedi import FediverseInstance
from catalog.sites.osm import OpenStreetMap
from journal.models import Checkin, Mark, Review, ShelfType
from journal.views.checkin import PLACE_PICK_TIMEOUT
from takahe.utils import Takahe
from tests.conftest import mark_member
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")

_PRIVATE_CHECKED = re.compile(r'name="place_private"\s+checked')


@pytest.fixture
def user() -> User:
    return User.register(email="where-ui@example.com", username="whereui")


@pytest.fixture
def other() -> User:
    return User.register(email="where-ui2@example.com", username="whereui2")


@pytest.fixture
def movie() -> Movie:
    return Movie.objects.create(localized_title=[{"lang": "en", "text": "Dune"}])


@pytest.fixture
def amc() -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": "AMC Lincoln Square"}]
    )


def _client(user: User | None = None) -> Client:
    client = Client()
    if user:
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


def _mark(client: Client, item, **extra) -> None:
    data = {"status": "complete", "visibility": 0, "text": "", "tags": "", **extra}
    r = client.post(reverse("journal:mark", args=[item.uuid]), data)
    assert r.status_code == 302, r.content


def test_mark_dialog_has_the_place(user, movie, amc):
    client = _client(user)
    url = reverse("journal:mark", args=[movie.uuid])
    html = client.get(url).content.decode()
    assert 'name="place_shown"' in html
    assert 'name="place" value=""' in html
    _mark(client, movie, place_shown="1", place=amc.uuid, place_private="on")
    html = client.get(url).content.decode()
    assert f'name="place" value="{amc.uuid}"' in html
    assert "AMC Lincoln Square" in html
    assert _PRIVATE_CHECKED.search(html)
    # a mark of a place is not at another place
    html = client.get(reverse("journal:mark", args=[amc.uuid])).content.decode()
    assert "place_shown" not in html


def test_private_place_choice_on_a_private_mark(user, movie, amc):
    client = _client(user)
    url = reverse("journal:mark", args=[movie.uuid])
    _mark(
        client,
        movie,
        visibility=2,
        place_shown="1",
        place=amc.uuid,
        place_private="on",
    )
    # the mark becomes public, with the form as the dialog shows it
    html = client.get(url).content.decode()
    shown = {"place_private": "on"} if _PRIVATE_CHECKED.search(html) else {}
    _mark(client, movie, visibility=0, place_shown="1", place=amc.uuid, **shown)
    member = mark_member(user, movie)
    post = member.latest_post
    assert post and post.visibility == Takahe.Visibilities.public
    post.refresh_from_db()
    obj = post.type_data["object"]  # type: ignore
    assert "Checkin" not in [o["type"] for o in obj["relatedWith"]]
    assert "location" not in obj and "neodb-place" not in post.content
    assert Checkin.objects.get(source_id=member.pk).visibility == 2


def test_mark_form_sets_keeps_and_removes(user, movie, amc):
    client = _client(user)
    _mark(client, movie, place_shown="1", place=amc.uuid)
    member = mark_member(user, movie)
    checkin = Checkin.objects.get(source_id=member.pk)
    assert checkin.item == amc and checkin.visibility == 0
    # a form without the field, as a quick mark, keeps it
    _mark(client, movie, text="good")
    assert Checkin.objects.filter(pk=checkin.pk).exists()
    _mark(client, movie, place_shown="1", place="")
    assert not Checkin.objects.filter(pk=checkin.pk).exists()


def test_mark_form_refuses_a_non_place(user, movie):
    r = _client(user).post(
        reverse("journal:mark", args=[movie.uuid]),
        {
            "status": "complete",
            "visibility": 0,
            "place_shown": "1",
            "place": movie.uuid,
        },
    )
    assert r.status_code == 400
    assert not Mark(user.identity, movie).shelf_type


def test_review_editor_has_the_place(user, amc):
    show = Exhibition.objects.create(localized_title=[{"lang": "en", "text": "Show"}])
    client = _client(user)
    url = reverse("journal:review_create", args=[show.uuid])
    assert 'name="place_shown"' in client.get(url).content.decode()
    r = client.post(
        url,
        {
            "item": show.pk,
            "title": "Title",
            "body": "Body",
            "visibility": 0,
            "place_shown": "1",
            "place": amc.uuid,
        },
    )
    assert r.status_code == 302
    review = Review.objects.get(owner=user.identity)
    assert Checkin.objects.get(source_id=review.pk).item == amc
    html = client.get(
        reverse("journal:review_edit", args=[show.uuid, review.uuid])
    ).content.decode()
    assert f'name="place" value="{amc.uuid}"' in html
    # the page of the review tells where
    page = _client().get(review.url).content.decode()
    assert "review-subject-place" in page and amc.url in page


def test_place_search(user, amc, monkeypatch, isolated_cache):
    monkeypatch.setattr(
        "journal.views.checkin.suggest_items",
        lambda q, categories: [
            Suggestion(url=f"/place/{amc.uuid}", title="AMC", category="Place")
        ],
    )
    client = _client(user)
    url = reverse("journal:place_search")
    html = client.get(url, {"q": "amc"}).content.decode()
    assert f'data-place-uuid="{amc.uuid}"' in html
    assert "place-search-osm" in html
    assert client.get(url, {"q": ""}).content == b""

    calls = []

    async def search_task(q, page, category, page_size):
        calls.append(q)
        return [
            ExternalSearchResultItem(
                None,
                SiteName.OpenStreetMap,
                "https://www.openstreetmap.org/node/251373380",
                "Shakespeare and Company",
                "Bookstore • Paris",
                "",
                "",
            )
        ]

    def no_peers(*args, **kwargs):
        raise AssertionError("the text went to the peers")

    monkeypatch.setattr(OpenStreetMap, "search_task", search_task)
    monkeypatch.setattr(FediverseInstance, "search_tasks", no_peers)
    html = client.get(url, {"q": "amc", "osm": "1"}).content.decode()
    assert reverse("journal:place_pick") in html
    assert "node/251373380" in html
    assert "place-search-osm" not in html
    # cached under a key of its own, not the one of the catalog search
    client.get(url, {"q": "amc", "osm": "1"})
    assert calls == ["amc"]
    assert cache.get(f"ext_p1_{get_language()}_search_place_amc") is None
    assert _client().get(url, {"q": "amc"}).status_code == 302
    # an operator who takes OpenStreetMap out of the search sites stops it
    monkeypatch.setattr(SiteManager, "get_sites_for_search", lambda: [])
    html = client.get(url, {"q": "rex", "osm": "1"}).content.decode()
    assert calls == ["amc"]
    assert "place-search-osm" not in html


def test_place_pick_existing(user, amc):
    ExternalResource.objects.create(
        item=amc,
        id_type=IdType.OpenStreetMap,
        id_value="node/1",
        url="https://www.openstreetmap.org/node/1",
        scraped_time="2026-01-01T00:00:00Z",
        metadata={"title": "AMC Lincoln Square"},
    )
    r = _client(user).post(
        reverse("journal:place_pick"), {"url": "https://www.openstreetmap.org/node/1"}
    )
    assert r.status_code == 200
    picked = json.loads(r["HX-Trigger"])["placePicked"]
    assert picked == {"uuid": amc.uuid, "title": "AMC Lincoln Square"}


def test_place_pick_imports(user, monkeypatch, isolated_cache):
    monkeypatch.setattr("catalog.common.downloaders._mock_mode", True)
    r = _client(user).post(
        reverse("journal:place_pick"),
        {"url": "https://www.openstreetmap.org/node/251373380"},
    )
    assert r.status_code == 200
    picked = json.loads(r["HX-Trigger"])["placePicked"]
    place = Place.get_by_url(picked["uuid"])
    assert isinstance(place, Place)
    assert picked["title"] == "Shakespeare and Company"


def test_place_pick_retries_after_a_failed_fetch(user, monkeypatch, isolated_cache):
    monkeypatch.setattr("catalog.common.downloaders._mock_mode", True)
    url = "https://www.openstreetmap.org/node/251373380"
    limits = []
    original = OpenStreetMap.get_resource_ready

    def flaky(self, *args, **kwargs):
        limits.append(downloaders._request_limits.get())
        if len(limits) == 1:
            raise OSError("Nominatim is down")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(OpenStreetMap, "get_resource_ready", flaky)
    client = _client(user)
    r = client.post(reverse("journal:place_pick"), {"url": url})
    assert "placePicked" not in r and b"Unable to import the place" in r.content
    assert limits == [(PLACE_PICK_TIMEOUT, 1)]
    assert cache.get(f"_fetch_lock:{url}") is None
    cache.delete(f"_fetch_lock:{user.id}")
    r = client.post(reverse("journal:place_pick"), {"url": url})
    assert (
        json.loads(r["HX-Trigger"])["placePicked"]["title"] == "Shakespeare and Company"
    )


def test_place_pick_refuses_other_urls(user, movie):
    r = _client(user).post(
        reverse("journal:place_pick"), {"url": "https://www.imdb.com/title/tt1160419/"}
    )
    assert r.status_code == 400


def test_mark_lines_show_the_place_to_who_may_see_it(user, other, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    url = reverse("catalog:mark_list", args=[movie.url_path, movie.uuid])
    html = _client(other).get(url).content.decode()
    assert "mark-place" in html and amc.url in html
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, place=amc, place_private=True
    )
    html = _client(other).get(url).content.decode()
    assert "mark-place" not in html
    html = _client(user).get(url).content.decode()
    assert "mark-place" in html
    # the place page lists the visit with what was seen there
    fragment = reverse("catalog:checkins", args=["place", amc.uuid])
    assert "Dune" in _client(user).get(fragment).content.decode()
    assert "Dune" not in _client(other).get(fragment).content.decode()


def test_user_mark_list_query_count(user, other, amc):
    client = _client(other)
    url = reverse("journal:user_mark_list", args=[user.username, "complete", "movie"])

    def add(n: int) -> None:
        for i in range(n):
            m = Movie.objects.create(localized_title=[{"lang": "en", "text": f"M{i}"}])
            Mark(user.identity, m).update(
                ShelfType.COMPLETE, "", None, [], 0, place=amc
            )

    def count() -> int:
        with (
            CaptureQueriesContext(connection) as q,
            CaptureQueriesContext(connections["takahe"]) as t,
        ):
            r = client.get(url)
            assert r.status_code == 200
            assert "mark-place" in r.content.decode()
        return len(q) + len(t)

    add(2)
    client.get(url)
    two = count()
    add(3)
    assert count() == two


def test_review_page_drops_a_deleted_place(user, amc):
    show = Exhibition.objects.create(localized_title=[{"lang": "en", "text": "Show"}])
    review = Review.update_item_review(show, user.identity, "T", "B", 0, place=amc)
    assert review
    earlier = timezone.now() - timedelta(minutes=5)
    Review.objects.filter(pk=review.pk).update(edited_time=earlier)
    url = reverse("journal:review_retrieve", args=[review.uuid])
    since = http_date((earlier + timedelta(seconds=1)).timestamp())
    assert _client().get(url, HTTP_IF_MODIFIED_SINCE=since).status_code == 304
    Checkin.objects.get(source_id=review.pk).delete()
    r = _client().get(url, HTTP_IF_MODIFIED_SINCE=since)
    assert r.status_code == 200
    assert "review-subject-place" not in r.content.decode()


def test_past_visit_card_has_no_edit_link(user, movie, amc):
    mark = Mark(user.identity, movie)
    mark.update(
        ShelfType.COMPLETE,
        "",
        None,
        [],
        0,
        created_time=timezone.now() - timedelta(days=3),
        place=amc,
    )
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, again=True, place=amc
    )
    past = Checkin.objects.get(source_id=mark_member(user, movie).pk, past_visit=True)
    html = (
        _client(user)
        .get(reverse("catalog:checkins", args=["place", amc.uuid]))
        .content.decode()
    )
    # both visits are listed, only the current one can be changed
    assert past.url in html
    assert html.count(reverse("journal:mark", args=[movie.uuid])) == 1
