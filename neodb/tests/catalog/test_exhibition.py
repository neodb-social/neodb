import json
from datetime import date
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import prefetch_related_objects
from django.test import Client
from django.test.utils import CaptureQueriesContext

from catalog.apis import SearchResult
from catalog.forms import CatalogForms
from catalog.models import (
    Edition,
    Exhibition,
    ExhibitionKind,
    ExhibitionSchema,
    ExternalResource,
    IdType,
    Item,
    Performance,
    PerformanceProduction,
    PerformanceSchema,
    Place,
    PlaceKind,
    PlaceSchema,
)
from catalog.models.place import place_from_ref
from common.models import date_range, full_date, partial_date_span
from journal.models import Mark, ShelfType
from users.models import User


def _place(title: str, **kwargs) -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _exhibition(title: str, **kwargs) -> Exhibition:
    return Exhibition.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _osm(place: Place, id_value: str = "node/1") -> ExternalResource:
    return ExternalResource.objects.create(
        item=place,
        id_type=IdType.OpenStreetMap,
        id_value=id_value,
        url=f"https://www.openstreetmap.org/{id_value}",
    )


def _form_data(**kwargs) -> dict:
    data = {
        "localized_title": json.dumps([{"lang": "en", "text": "Show"}]),
        "localized_description": "[]",
        "kind": "exhibition",
        "opening_date": "",
        "closing_date": "",
        "location": "",
        "organizer": "[]",
        "artist": "[]",
        "curator": "[]",
        "performer": "[]",
        "official_site": "",
        "venue": "",
        "primary_lookup_id_type": "",
        "primary_lookup_id_value": "",
    }
    data.update(kwargs)
    return data


class TestDateHelpers:
    def test_partial_date_span(self):
        assert partial_date_span("2024") == (date(2024, 1, 1), date(2024, 12, 31))
        assert partial_date_span("2024-02") == (date(2024, 2, 1), date(2024, 2, 29))
        assert partial_date_span("2024-05-03") == (date(2024, 5, 3), date(2024, 5, 3))
        assert partial_date_span("2024-5-3 (preview)") == (
            date(2024, 5, 3),
            date(2024, 5, 3),
        )
        assert partial_date_span(date(2024, 5, 3)) == (date(2024, 5, 3),) * 2
        assert partial_date_span("2024-05-03~2024-06-01") == (date(2024, 5, 3),) * 2
        for unknown in (
            None,
            "",
            "TBA",
            "May 2024",
            "2024年5月",
            "20240503",
            "2024/05/03",
        ):
            assert partial_date_span(unknown) is None, unknown
        for bad in ("2024-13", "2024-02-30", "2024-05-03-2024-06-01"):
            assert partial_date_span(bad) is None, bad

    def test_date_range(self):
        assert date_range("2024-05", "2024-06") == (date(2024, 5, 1), date(2024, 6, 30))
        assert date_range("2024", None) == (date(2024, 1, 1), None)
        assert date_range("soon", "2024-06-02") == (None, date(2024, 6, 2))

    def test_full_date(self):
        assert full_date("2024-05-03") == date(2024, 5, 3)
        assert full_date("2024-05") is None
        assert full_date("2024") is None
        assert full_date("junk") is None
        assert full_date(date(2024, 5, 3)) == date(2024, 5, 3)


@pytest.mark.django_db(databases="__all__")
class TestExhibitionModel:
    def test_create_defaults(self):
        e = _exhibition("Matisse")
        assert e.category == "exhibition"
        assert e.kind == ExhibitionKind.EXHIBITION
        assert e.url.startswith("/exhibition/")
        assert e.live_venue is None
        assert Item.get_by_url(e.uuid) == e

    def test_closing_before_opening_is_refused(self):
        e = Exhibition(
            localized_title=[{"lang": "en", "text": "Backwards"}],
            opening_date=date(2024, 5, 2),
            closing_date=date(2024, 5, 1),
        )
        with pytest.raises(ValidationError) as ex:
            e.clean()
        assert "closing_date" in ex.value.message_dict
        e.closing_date = date(2024, 5, 2)
        e.clean()

    def test_normalize_keeps_only_full_dates(self):
        e = _exhibition("Partial")
        e.opening_date = "2024-05"  # pyrefly: ignore[bad-assignment]
        e.closing_date = "2024-06-30"  # pyrefly: ignore[bad-assignment]
        e.kind = "bogus"
        assert e.normalize_metadata()
        assert e.opening_date is None
        assert e.closing_date == date(2024, 6, 30)
        assert e.kind == ExhibitionKind.EXHIBITION
        e.opening_date = date(2024, 7, 1)
        assert e.normalize_metadata()
        # a closing date before the opening is dropped on import
        assert e.closing_date is None

    def test_live_venue_follows_merge_and_skips_deleted(self):
        moma = _place("MoMA")
        e = _exhibition("Matisse", venue=moma)
        assert e.live_venue == moma
        target = _place("Museum of Modern Art")
        Place.objects.filter(pk=moma.pk).update(merged_to_item=target)
        assert Exhibition.objects.get(pk=e.pk).live_venue == target
        Place.objects.filter(pk=target.pk).update(is_deleted=True)
        assert Exhibition.objects.get(pk=e.pk).live_venue is None

    def test_place_merge_moves_exhibitions(self):
        moma = _place("MoMA")
        target = _place("Museum of Modern Art")
        e = _exhibition("Matisse", venue=moma)
        moma.merge_to(target)
        assert Exhibition.objects.get(pk=e.pk).venue_id == target.pk

    def test_place_merge_refreshes_search_entries(
        self, django_capture_on_commit_callbacks
    ):
        moma = _place("MoMA")
        target = _place("Museum of Modern Art")
        e = _exhibition("Matisse", venue=moma)
        gone = _exhibition("Gone", venue=moma, is_deleted=True)
        with (
            patch.object(Item, "enqueue_index_update") as enqueue,
            django_capture_on_commit_callbacks(execute=True),
        ):
            moma.merge_to(target)
        enqueue.assert_called_once_with([e.pk])
        assert Exhibition.objects.get(pk=gone.pk).venue_id == target.pk

    def test_place_merge_skips_refresh_of_many_events(
        self, django_capture_on_commit_callbacks, caplog
    ):
        moma = _place("MoMA")
        target = _place("Museum of Modern Art")
        e = _exhibition("Matisse", venue=moma)
        with (
            patch("catalog.models.place.MERGED_EVENTS_REINDEX_LIMIT", 0),
            patch.object(Item, "enqueue_index_update") as enqueue,
            django_capture_on_commit_callbacks(execute=True),
        ):
            moma.merge_to(target)
        enqueue.assert_not_called()
        assert "search index not refreshed" in caplog.text
        assert Exhibition.objects.get(pk=e.pk).venue_id == target.pk

    def test_place_recast_unlinks_exhibitions(self):
        moma = _place("MoMA")
        e = _exhibition("Matisse", venue=moma)
        named = _exhibition("Picasso", venue=moma, location="Floor 5")
        moma.recast_to(Edition)
        # the deferred foreign key of a dangling venue would fail here
        connection.check_constraints()
        e = Exhibition.objects.get(pk=e.pk)
        assert e.venue_id is None
        # the venue name is kept as text, where there was no text
        assert e.location == "MoMA"
        assert Exhibition.objects.get(pk=named.pk).location == "Floor 5"

    def test_place_with_events_is_not_deletable(self):
        moma = _place("MoMA")
        e = _exhibition("Matisse", venue=moma)
        assert not moma.is_deletable()
        e.is_deleted = True
        e.save()
        assert moma.is_deletable()
        globe = _place("Globe")
        show = Performance.objects.create(
            localized_title=[{"lang": "en", "text": "Hamlet"}], venue=globe
        )
        assert not globe.is_deletable()
        Performance.objects.filter(pk=show.pk).update(
            merged_to_item=Performance.objects.create(
                localized_title=[{"lang": "en", "text": "Hamlet 2"}]
            )
        )
        assert globe.is_deletable()

    def test_merge_keeps_venue_and_dates(self):
        moma = _place("MoMA")
        source = _exhibition(
            "Matisse",
            venue=moma,
            opening_date=date(2024, 5, 1),
            closing_date=date(2024, 9, 1),
        )
        target = _exhibition("Matisse at MoMA")
        source.merge_to(target)
        target = Exhibition.objects.get(pk=target.pk)
        assert target.venue_id == moma.pk
        assert target.opening_date == date(2024, 5, 1)
        assert target.closing_date == date(2024, 9, 1)
        # what the target has already is kept
        other = _place("PS1")
        source2 = _exhibition("Matisse 2", venue=other, opening_date=date(2024, 1, 1))
        source2.merge_to(target)
        target = Exhibition.objects.get(pk=target.pk)
        assert target.venue_id == moma.pk
        assert target.opening_date == date(2024, 5, 1)

    def test_partial_date_does_not_erase_exact_date(self):
        e = _exhibition("Armory Show", opening_date=date(1913, 2, 17))
        res = ExternalResource.objects.create(
            item=e,
            id_type=IdType.WikiData,
            id_value="Q688909",
            url="https://www.wikidata.org/wiki/Q688909",
            metadata={"opening_date": "1913-02", "closing_date": "1913-03-15"},
        )
        e.merge_data_from_external_resource(res, ignore_existing_content=True)
        e = Exhibition.objects.get(pk=e.pk)
        assert e.opening_date == date(1913, 2, 17)
        assert e.closing_date == date(1913, 3, 15)
        res.metadata = {"closing_date": "1913"}
        e.merge_data_from_external_resource(res, ignore_existing_content=True)
        assert Exhibition.objects.get(pk=e.pk).closing_date == date(1913, 3, 15)

    def test_schema_org(self):
        moma = _place(
            "MoMA", address={"street": "11 W 53rd St", "locality": "New York"}
        )
        e = _exhibition(
            "Matisse",
            venue=moma,
            opening_date=date(2024, 5, 1),
            closing_date=date(2024, 9, 1),
            organizer=["MoMA"],
            official_site="https://www.moma.org/",
        )
        data = e.to_schema_org()
        assert data["@type"] == "ExhibitionEvent"
        assert data["startDate"] == "2024-05-01"
        assert data["endDate"] == "2024-09-01"
        assert data["location"]["name"] == "MoMA"
        assert data["location"]["url"] == moma.absolute_url
        assert data["location"]["address"] == "11 W 53rd St, New York"
        assert data["organizer"] == [{"@type": "Organization", "name": "MoMA"}]
        e.kind = ExhibitionKind.FESTIVAL
        assert e.to_schema_org()["@type"] == "Festival"
        e.kind = ExhibitionKind.CONVENTION
        e.venue = None
        e.location = "Javits Center"
        data = e.to_schema_org()
        assert data["@type"] == "Event"
        assert data["location"] == {"@type": "Place", "name": "Javits Center"}

    def test_indexable_doc(self):
        moma = _place("MoMA")
        e = _exhibition("Matisse", venue=moma, opening_date=date(2024, 5, 1))
        doc = e.to_indexable_doc()
        assert doc["date"] == [20240501]
        assert doc["format"] == ["exhibition"]
        assert doc["extra_title"] == ["MoMA"]

    def test_credits_from_fields(self):
        e = _exhibition("Matisse", artist=["Henri Matisse"], curator=["Jane Doe"])
        e.sync_credits_from_metadata()
        assert e.credit_names_by_role("artist") == ["Henri Matisse"]
        assert e.credit_names_by_role("curator") == ["Jane Doe"]
        roles = {v for v, _ in Exhibition.credit_role_choices()}
        assert roles == {"artist", "curator", "performer"}


@pytest.mark.django_db(databases="__all__")
class TestVenueReference:
    def test_ref_by_external_resource(self):
        moma = _place("MoMA")
        _osm(moma, "way/1")
        ref = {
            "id": "https://peer.example/place/abc",
            "title": "MoMA",
            "external_resources": [{"url": "https://www.openstreetmap.org/way/1"}],
        }
        assert place_from_ref(ref) == moma

    def test_ref_by_local_url_and_peer_url(self):
        moma = _place("MoMA")
        assert place_from_ref({"id": moma.absolute_url}) == moma
        other = _place("Javits Center")
        ExternalResource.objects.create(
            item=other,
            id_type=IdType.Fediverse,
            id_value="https://peer.example/place/javits",
            url="https://peer.example/place/javits",
        )
        assert place_from_ref({"id": "https://peer.example/place/javits"}) == other

    def test_ref_skips_unknown_deleted_and_other_types(self):
        assert place_from_ref({"id": "https://peer.example/place/none"}) is None
        assert place_from_ref("https://peer.example/place/none") is None
        book = Edition.objects.create(title="Not a place")
        assert place_from_ref({"id": book.absolute_url}) is None
        gone = _place("Gone")
        Place.objects.filter(pk=gone.pk).update(is_deleted=True)
        assert place_from_ref({"id": gone.absolute_url}) is None

    def test_ref_is_never_fetched(self):
        with patch(
            "catalog.common.downloaders.BasicDownloader.download",
            side_effect=AssertionError("a venue reference was fetched"),
        ) as download:
            assert place_from_ref({"id": "https://peer.example/place/x"}) is None
        download.assert_not_called()

    def test_ref_by_lookup_id(self):
        # a place from OpenStreetMap keeps its Wikidata id as a lookup id only
        louvre = _place("Louvre")
        ExternalResource.objects.create(
            item=louvre,
            id_type=IdType.OpenStreetMap,
            id_value="relation/7515426",
            url="https://www.openstreetmap.org/relation/7515426",
            other_lookup_ids={IdType.WikiData: "Q19675"},
        )
        ref = {"external_resources": [{"url": "https://www.wikidata.org/wiki/Q19675"}]}
        assert place_from_ref(ref) == louvre
        # and the other way round
        moma = _place("MoMA")
        ExternalResource.objects.create(
            item=moma,
            id_type=IdType.WikiData,
            id_value="Q188740",
            url="https://www.wikidata.org/wiki/Q188740",
            other_lookup_ids={IdType.OpenStreetMap: "way/265726640"},
        )
        url = "https://www.openstreetmap.org/way/265726640"
        assert place_from_ref({"external_resources": [{"url": url}]}) == moma
        # an item of another type holding the id is not a venue
        book = Edition.objects.create(title="A book")
        ExternalResource.objects.create(
            item=book,
            id_type=IdType.WikiData,
            id_value="Q1",
            url="https://www.wikidata.org/wiki/Q1",
        )
        ref = {"external_resources": [{"url": "https://www.wikidata.org/wiki/Q1"}]}
        assert place_from_ref(ref) is None

    def test_adopt_from_resource(self):
        moma = _place("MoMA")
        _osm(moma, "way/2")
        res = ExternalResource(
            id_type=IdType.Fediverse,
            id_value="https://peer.example/exhibition/1",
            url="https://peer.example/exhibition/1",
            metadata={
                "venue": {
                    "id": "https://peer.example/place/moma",
                    "title": "MoMA",
                    "external_resources": [
                        {"url": "https://www.openstreetmap.org/way/2"}
                    ],
                }
            },
        )
        e = Exhibition(localized_title=[{"lang": "en", "text": "Matisse"}])
        assert e.adopt_venue([res])
        assert e.venue == moma
        assert not e.location

    def test_unknown_venue_name_goes_to_location(self):
        res = ExternalResource(
            id_type=IdType.Fediverse,
            id_value="https://peer.example/exhibition/2",
            url="https://peer.example/exhibition/2",
            metadata={
                "venue": {"id": "https://peer.example/place/x", "title": "Javits"}
            },
        )
        e = Exhibition(localized_title=[{"lang": "en", "text": "Comic Con"}])
        assert e.adopt_venue([res])
        assert e.venue is None
        assert e.location == "Javits"
        e.location = "Kept"
        assert not e.adopt_venue([res])
        assert e.location == "Kept"


@pytest.mark.django_db(databases="__all__")
class TestExhibitionApi:
    def test_get_exhibition(self):
        moma = _place("MoMA", kind=PlaceKind.VENUE)
        _osm(moma, "way/3")
        e = _exhibition(
            "Matisse",
            venue=moma,
            opening_date=date(2024, 5, 1),
            closing_date=date(2024, 9, 1),
            organizer=["MoMA"],
            artist=["Henri Matisse"],
        )
        e.sync_credits_from_metadata()
        r = Client().get(f"/api/exhibition/{e.uuid}")
        assert r.status_code == 200
        data = r.json()
        assert data["type"] == "Exhibition"
        assert data["category"] == "exhibition"
        assert data["kind"] == "exhibition"
        assert data["opening_date"] == "2024-05-01"
        assert data["closing_date"] == "2024-09-01"
        assert data["venue"]["uuid"] == moma.uuid
        assert data["venue"]["title"] == "MoMA"
        assert data["venue"]["external_resources"] == [
            {"url": "https://www.openstreetmap.org/way/3"}
        ]
        assert data["organizer"] == ["MoMA"]
        assert data["artist"] == ["Henri Matisse"]

    def test_search_result_union_keeps_types_apart(self):
        place = _place("A Place", latitude=1.0, longitude=2.0)
        show = Performance.objects.create(title="A Show")
        production = PerformanceProduction.objects.create(title="A Run", show=show)
        exhibition = _exhibition("An Exhibition", opening_date=date(2024, 5, 1))
        result = SearchResult.model_validate(
            {"data": [place, show, production, exhibition], "pages": 1, "count": 4}
        )
        place_data, show_data, production_data, exhibition_data = result.data
        assert isinstance(place_data, PlaceSchema)
        assert isinstance(show_data, PerformanceSchema)
        assert not isinstance(production_data, (PlaceSchema, ExhibitionSchema))
        assert isinstance(exhibition_data, ExhibitionSchema)
        assert exhibition_data.opening_date == date(2024, 5, 1)

    def test_search_api_reads_venues_in_one_query(self):
        def queries(n: int) -> int:
            venue = _place("Venue")
            _osm(venue, f"node/{n}0")
            pks = [_exhibition(f"Show {i}", venue=venue).pk for i in range(n)]
            items = list(Exhibition.objects.filter(pk__in=pks))
            prefetch_related_objects(items, Item.external_resources_prefetch())
            result = (items, 1, n, None, None, None)
            client = Client()
            with patch("catalog.apis.query_index", return_value=result):
                with CaptureQueriesContext(connection) as ctx:
                    r = client.get("/api/catalog/search", {"query": "show"})
            assert r.status_code == 200
            data = r.json()["data"]
            assert len(data) == n
            assert {d["venue"]["uuid"] for d in data} == {venue.uuid}
            return len(ctx.captured_queries)

        assert queries(2) == queries(6)


@pytest.mark.django_db(databases="__all__")
class TestExhibitionForm:
    def test_venue_and_dates_round_trip(self):
        moma = _place("MoMA")
        e = _exhibition("Show")
        form = CatalogForms["Exhibition"](
            _form_data(
                venue=moma.absolute_url,
                opening_date="2024-05-01",
                closing_date="2024-09-01",
            ),
            instance=e,
        )
        assert form.is_valid(), form.errors
        form.save()
        e = Exhibition.objects.get(pk=e.pk)
        assert e.venue_id == moma.pk
        assert e.opening_date == date(2024, 5, 1)
        form = CatalogForms["Exhibition"](instance=e)
        assert form.initial["venue"] == moma.absolute_url
        html = str(form["opening_date"])
        assert 'type="date"' in html
        assert 'value="2024-05-01"' in html

    def test_refuses_bad_venue_and_backwards_dates(self):
        e = _exhibition("Show")
        form = CatalogForms["Exhibition"](
            _form_data(venue="https://example.com/nowhere"), instance=e
        )
        assert not form.is_valid()
        assert "venue" in form.errors
        form = CatalogForms["Exhibition"](
            _form_data(opening_date="2024-05-02", closing_date="2024-05-01"),
            instance=e,
        )
        assert not form.is_valid()
        assert "closing_date" in form.errors

    def test_deleted_venue_is_not_offered(self):
        moma = _place("MoMA")
        e = _exhibition("Show", venue=moma)
        Place.objects.filter(pk=moma.pk).update(is_deleted=True)
        form = CatalogForms["Exhibition"](instance=Exhibition.objects.get(pk=e.pk))
        assert form.initial["venue"] is None


@pytest.mark.django_db(databases="__all__")
class TestExhibitionPages:
    def _login(self, client: Client, username: str) -> User:
        user = User.register(email=f"{username}@example.com", username=username)
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
        return user

    def test_exhibition_page(self):
        moma = _place(
            "MoMA",
            address={"street": "11 W 53rd St", "locality": "New York", "country": "US"},
        )
        e = _exhibition(
            "Matisse",
            kind=ExhibitionKind.EXHIBITION,
            venue=moma,
            opening_date=date(2024, 5, 1),
            closing_date=date(2024, 9, 1),
            location="Floor 6",
            official_site="https://example.org/matisse",
            artist=["Henri Matisse"],
        )
        e.sync_credits_from_metadata()
        r = Client().get(e.url)
        assert r.status_code == 200
        html = r.content.decode()
        assert f'href="{moma.url}"' in html
        assert "11 W 53rd St, New York" in html
        assert "dates: <span>2024-05-01 ~ 2024-09-01</span>" in html
        assert "opening date" not in html
        assert "Floor 6" in html
        assert "Henri Matisse" in html
        assert "ExhibitionEvent" in html
        e.opening_date = None
        e.save()
        html = Client().get(e.url).content.decode()
        assert "closing date: <span>2024-09-01</span>" in html
        assert "dates:" not in html
        e.opening_date, e.closing_date = date(2024, 5, 1), None
        e.save()
        html = Client().get(e.url).content.decode()
        assert "opening date: <span>2024-05-01</span>" in html

    def test_edit_page(self):
        client = Client()
        self._login(client, "exhibitioneditor")
        e = _exhibition("Show")
        r = client.get(f"{e.url}/edit")
        assert r.status_code == 200
        html = r.content.decode()
        assert 'name="venue"' in html
        assert 'type="date"' in html
        moma = _place("MoMA")
        data = _form_data(venue=moma.absolute_url, opening_date="2024-05-01", sure="1")
        assert client.post(f"{e.url}/edit", data).status_code == 302
        e = Exhibition.objects.get(pk=e.pk)
        assert e.venue_id == moma.pk
        assert e.opening_date == date(2024, 5, 1)

    def test_card_on_mark_list(self):
        client = Client()
        user = self._login(client, "exhibitioncard")
        moma = _place("MoMA")
        e = _exhibition(
            "Matisse",
            venue=moma,
            opening_date=date(2024, 5, 1),
            closing_date=date(2024, 9, 1),
        )
        other = _exhibition(
            "Comic Con", location="Javits Center", closing_date=date(2024, 7, 21)
        )
        Mark(user.identity, e).update(ShelfType.WISHLIST, visibility=0)
        Mark(user.identity, other).update(ShelfType.WISHLIST, visibility=0)
        r = client.get(f"/users/{user.username}/wishlist/exhibition/")
        assert r.status_code == 200
        html = r.content.decode()
        assert "dates: <span>2024-05-01 ~ 2024-09-01</span>" in html
        assert "closing date: <span>2024-07-21</span>" in html
        assert "<span>MoMA</span>" in html
        assert "<span>Javits Center</span>" in html

    def test_search_tab(self):
        client = Client()
        self._login(client, "exhibitionsearcher")
        r = client.get("/search", {"q": "zzqqxx", "c": "exhibition"})
        assert r.status_code == 200
        assert 'aria-current="page">Exhibitions' in r.content.decode()
