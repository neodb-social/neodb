import json
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import prefetch_related_objects
from django.test import Client
from django.test.utils import CaptureQueriesContext
from pyld import jsonld

from catalog.apis import SearchResult
from catalog.forms import CatalogForms
from catalog.models import (
    Edition,
    EditionSchema,
    ExternalResource,
    IdType,
    Item,
    Place,
    PlaceKind,
    PlaceSchema,
    PlaceType,
)
from catalog.models.place import coerce_coordinates, normalize_address
from journal.models import Mark, ShelfType
from users.models import User


def _place(title: str, **kwargs) -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": title}], **kwargs
    )


def _login(client: Client, username: str = "placeeditor") -> User:
    user = User.register(email=f"{username}@example.com", username=username)
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return user


def _address(**kwargs) -> str:
    # the form widget always posts every key of the address schema
    address = dict.fromkeys(
        ["street", "locality", "region", "postal_code", "country"], ""
    )
    address.update(kwargs)
    return json.dumps(address)


def _form_data(**kwargs) -> dict:
    data = {
        "localized_title": json.dumps([{"lang": "en", "text": "Venue"}]),
        "localized_description": "[]",
        "kind": "venue",
        "place_type": "",
        "latitude": "",
        "longitude": "",
        "address": _address(),
        "official_site": "",
        "opening_hours": "",
        "within": "",
        "primary_lookup_id_type": "",
        "primary_lookup_id_value": "",
    }
    data.update(kwargs)
    return data


class TestPlaceValues:
    def test_coerce_coordinates(self):
        assert coerce_coordinates("48.87", "2.35") == (48.87, 2.35)
        assert coerce_coordinates(0, 0) == (0.0, 0.0)
        assert coerce_coordinates(91, 0) is None
        assert coerce_coordinates(0, -181) is None
        assert coerce_coordinates("nan", 0) is None
        assert coerce_coordinates(None, 1) is None
        assert coerce_coordinates("x", 1) is None

    def test_normalize_address(self):
        assert normalize_address(
            {"street": " 1 Rue X ", "country": "fr", "postal_code": 75001, "x": "y"}
        ) == {"street": "1 Rue X", "postal_code": "75001", "country": "FR"}
        assert normalize_address({"country": "Narnia"}) == {}
        assert normalize_address("Paris") == {}


@pytest.mark.django_db(databases="__all__")
class TestPlaceModel:
    def test_normalize_on_save(self):
        p = _place("Somewhere", latitude="12.5", longitude="200", kind="bogus")
        p.address = {"country": "jp", "locality": "Tokyo"}
        p.place_type = "spaceport"
        p.normalize_metadata()
        p.save()
        p.refresh_from_db()
        assert (p.latitude, p.longitude) == (None, None)
        assert p.kind == PlaceKind.VENUE
        assert p.place_type == PlaceType.OTHER
        assert p.address == {"locality": "Tokyo", "country": "JP"}

    def test_coordinates_pair(self):
        p = _place("Half", latitude=10.0)
        with pytest.raises(ValidationError):
            p.clean()
        p.longitude = 20.0
        p.clean()

    def test_cycle_guard(self):
        country = _place("Country", kind=PlaceKind.COUNTRY)
        city = _place("City", kind=PlaceKind.CITY, within=country)
        venue = _place("Venue", within=city)
        country.within = venue
        with pytest.raises(ValidationError):
            country.clean()
        # outside a form the cycle is broken rather than refused
        country.save()
        country.refresh_from_db()
        assert country.within_id is None
        venue.within = venue
        venue.save()
        venue.refresh_from_db()
        assert venue.within_id is None

    def test_stored_cycle_does_not_block_saves(self):
        a = _place("A", kind=PlaceKind.CITY)
        b = _place("B", within=a)
        Place.objects.filter(pk=a.pk).update(within_id=b.pk)
        a = Place.objects.get(pk=a.pk)
        a.save()
        assert Place.objects.get(pk=a.pk).within_id is None
        Place.objects.filter(pk=a.pk).update(within_id=b.pk)
        b = Place.objects.get(pk=b.pk)
        b.delete()
        b = Place.objects.get(pk=b.pk)
        assert b.is_deleted
        assert b.within_id is None
        # update_fields saves still write the cleared link
        Place.objects.filter(pk=b.pk).update(within_id=a.pk, is_deleted=False)
        a = Place.objects.get(pk=a.pk)
        a.latitude, a.longitude = 1.0, 2.0
        a.save(update_fields=["latitude", "longitude"])
        assert Place.objects.get(pk=a.pk).within_id is None

    def test_not_deletable_with_live_sub_places(self):
        city = _place("City", kind=PlaceKind.CITY)
        venue = _place("Venue", within=city)
        assert not city.is_deletable()
        venue.delete()
        assert city.is_deletable()

    def test_recast_moves_sub_places_up(self):
        country = _place("Country", kind=PlaceKind.COUNTRY)
        city = _place("City", kind=PlaceKind.CITY, within=country)
        venue = _place("Venue", within=city)
        recast = city.recast_to(Edition)
        assert isinstance(recast, Edition)
        # the deferred foreign key of a dangling within would fail here
        connection.check_constraints()
        venue.refresh_from_db()
        assert venue.within_id == country.pk

    def test_ancestors_skip_deleted_and_follow_merged(self):
        country = _place("Country", kind=PlaceKind.COUNTRY)
        city = _place("City", kind=PlaceKind.CITY, within=country)
        venue = _place("Venue", within=city)
        assert [p.pk for p in Place.objects.get(pk=venue.pk).ancestors] == [
            city.pk,
            country.pk,
        ]
        city2 = _place("City again", kind=PlaceKind.CITY)
        city.merge_to(city2)
        expected = [city2.pk, country.pk]
        assert [p.pk for p in Place.objects.get(pk=venue.pk).ancestors] == expected
        # a pointer left on the merged place is followed to its target
        Place.objects.filter(pk=venue.pk).update(within_id=city.pk)
        assert [p.pk for p in Place.objects.get(pk=venue.pk).ancestors] == expected
        city2.is_deleted = True
        city2.save()
        assert Place.objects.get(pk=venue.pk).ancestors == []
        assert Place.objects.get(pk=venue.pk).live_within is None

    def test_contained_places(self):
        city = _place("City", kind=PlaceKind.CITY)
        a = _place("A", within=city)
        b = _place("B", within=city)
        _place("Gone", within=city, is_deleted=True)
        assert [p.pk for p in city.contained_place_list] == [a.pk, b.pk]
        assert city.contained_place_count == 2

    def test_merge_repoints_children(self):
        country = _place("Country", kind=PlaceKind.COUNTRY)
        source = _place("Paris", kind=PlaceKind.CITY, within=country)
        target = _place("Paris", kind=PlaceKind.CITY, latitude=0.0, longitude=0.0)
        child = _place("Cinema", within=source)
        source.merge_to(target)
        target.refresh_from_db()
        child.refresh_from_db()
        assert child.within_id == target.pk
        assert target.within_id == country.pk
        # a 0.0 pair is a real position, kept over the source's empty one
        assert (target.latitude, target.longitude) == (0.0, 0.0)

    def test_merge_into_own_child(self):
        city = _place("City", kind=PlaceKind.CITY)
        district = _place("District", kind=PlaceKind.DISTRICT, within=city)
        city.merge_to(district)
        district.refresh_from_db()
        assert district.within_id is None

    def test_display_helpers(self):
        p = _place(
            "Le Grand Rex",
            place_type=PlaceType.CINEMA,
            latitude=48.8705334,
            longitude=2.3476486,
            address={
                "street": "1 Bd Poissonnière",
                "locality": "Paris",
                "country": "FR",
            },
        )
        assert p.geo_uri == "geo:48.8705334,2.3476486"
        assert p.display_kind == "cinema"
        assert p.display_address.startswith("1 Bd Poissonnière, Paris, ")
        assert p.osm_url is None
        assert p.display_cover_image_url.endswith("default-cover-place.png")
        doc = p.to_indexable_doc()
        assert doc["format"] == ["venue", "cinema"]
        assert doc["extra_title"] == ["Paris"]
        assert doc["title"] == ["Le Grand Rex"]

    def test_osm_id_from_resource(self):
        p = _place("Louvre", place_type=PlaceType.MUSEUM)
        ExternalResource.objects.create(
            item=p,
            id_type=IdType.OpenStreetMap,
            id_value="relation/7515426",
            url="https://www.openstreetmap.org/relation/7515426",
        )
        assert p.osm_url == "https://www.openstreetmap.org/relation/7515426"
        assert p.has_osm_data

    def test_schema_org(self):
        city = _place("Paris", kind=PlaceKind.CITY)
        p = _place(
            "Louvre",
            within=city,
            latitude=48.86,
            longitude=2.33,
            address={"locality": "Paris", "country": "FR"},
            official_site="https://www.louvre.fr/",
        )
        data = p.to_schema_org()
        assert data["@type"] == "Place"
        assert data["address"] == {
            "@type": "PostalAddress",
            "addressLocality": "Paris",
            "addressCountry": "FR",
        }
        assert data["geo"] == {
            "@type": "GeoCoordinates",
            "latitude": 48.86,
            "longitude": 2.33,
        }
        assert data["containedInPlace"]["name"] == "Paris"
        assert data["sameAs"] == "https://www.louvre.fr/"


@pytest.mark.django_db(databases="__all__")
class TestPlaceApi:
    def test_get_place(self):
        city = _place("Paris", kind=PlaceKind.CITY)
        p = _place(
            "Louvre",
            place_type=PlaceType.MUSEUM,
            within=city,
            latitude=48.86,
            longitude=2.33,
            address={"locality": "Paris", "country": "FR"},
            opening_hours="Mo 09:00-18:00",
        )
        r = Client().get(f"/api/place/{p.uuid}")
        assert r.status_code == 200
        data = r.json()
        assert data["type"] == "Place"
        assert data["category"] == "place"
        assert data["kind"] == "venue"
        assert data["place_type"] == "museum"
        assert data["latitude"] == 48.86
        assert data["address"]["country"] == "FR"
        assert data["opening_hours"] == "Mo 09:00-18:00"
        assert data["within"]["uuid"] == city.uuid
        assert data["within"]["kind"] == "city"
        assert data["within"]["title"] == "Paris"

    def test_item_document_type_is_activitystreams_place(self):
        p = _place("Louvre", latitude=48.8611111, longitude=2.3358333)
        r = Client().get(p.url, headers={"Accept": "application/activity+json"})
        assert r.status_code == 200
        expanded = jsonld.expand(r.json())[0]
        as_ns = "https://www.w3.org/ns/activitystreams#"
        assert expanded["@type"] == [as_ns + "Place"]
        assert expanded[as_ns + "latitude"] == [{"@value": 48.8611111}]
        assert expanded[as_ns + "longitude"] == [{"@value": 2.3358333}]
        assert "https://neodb.net/ns#latitude" not in expanded

    def test_search_result_union_keeps_types_apart(self):
        book = Edition.objects.create(title="A Book")
        place = _place("A Place", latitude=1.0, longitude=2.0)
        result = SearchResult.model_validate(
            {"data": [book, place], "pages": 1, "count": 2}
        )
        book_data, place_data = result.data
        assert isinstance(book_data, EditionSchema)
        assert isinstance(place_data, PlaceSchema)
        assert place_data.kind == "venue"


@pytest.mark.django_db(databases="__all__")
class TestPlaceForm:
    def test_within_by_url(self):
        city = _place("City", kind=PlaceKind.CITY)
        venue = _place("Venue")
        form = CatalogForms["Place"](
            _form_data(within=city.absolute_url), instance=venue
        )
        assert form.is_valid(), form.errors
        assert form.cleaned_data["within"] == city

    def test_within_rejects_unknown_and_cycle(self):
        city = _place("City", kind=PlaceKind.CITY)
        venue = _place("Venue", within=city)
        form = CatalogForms["Place"](
            _form_data(within="https://example.com/nowhere"), instance=city
        )
        assert not form.is_valid()
        assert "within" in form.errors
        form = CatalogForms["Place"](
            _form_data(within=venue.absolute_url), instance=city
        )
        assert not form.is_valid()
        assert "within" in form.errors

    def test_address_country(self):
        venue = _place("Venue")
        form = CatalogForms["Place"](
            _form_data(address=_address(country="fr", locality="Paris")),
            instance=venue,
        )
        assert form.is_valid(), form.errors
        assert form.cleaned_data["address"] == {"locality": "Paris", "country": "FR"}
        form = CatalogForms["Place"](
            _form_data(address=_address(country="Atlantis")), instance=venue
        )
        assert not form.is_valid()
        assert "address" in form.errors


@pytest.mark.django_db(databases="__all__")
class TestPlacePages:
    def test_place_page(self):
        country = _place("France", kind=PlaceKind.COUNTRY)
        city = _place("Paris", kind=PlaceKind.CITY, within=country)
        venue = _place(
            "Le Grand Rex",
            place_type=PlaceType.CINEMA,
            within=city,
            latitude=48.8705334,
            longitude=2.3476486,
            address={"locality": "Paris", "country": "FR"},
            opening_hours="Mo-Su 10:00-23:00",
        )
        ExternalResource.objects.create(
            item=venue,
            id_type=IdType.OpenStreetMap,
            id_value="node/690982176",
            url="https://www.openstreetmap.org/node/690982176",
        )
        html = Client().get(venue.url).content.decode()
        assert html.index("France") < html.index(f'href="{city.url}"')
        assert "geo:48.8705334,2.3476486" in html
        assert "https://www.openstreetmap.org/node/690982176" in html
        assert "OpenStreetMap contributors" in html
        assert "Mo-Su 10:00-23:00" in html

        html = Client().get(city.url).content.decode()
        assert "Places here" in html
        assert f'href="{venue.url}"' in html
        assert "OpenStreetMap contributors" not in html

    def test_edit_page(self):
        client = Client()
        _login(client)
        venue = _place("Venue")
        r = client.get(f"{venue.url}/edit")
        assert r.status_code == 200
        assert 'name="within"' in r.content.decode()

    def test_edit_post_sets_and_keeps_within(self):
        client = Client()
        _login(client, "placewithin")
        city = _place("City", kind=PlaceKind.CITY)
        venue = _place("Venue")
        data = _form_data(within=city.absolute_url, sure="1")
        assert client.post(f"{venue.url}/edit", data).status_code == 302
        venue.refresh_from_db()
        assert venue.within_id == city.pk
        r = client.get(f"{venue.url}/edit")
        assert f'value="{city.absolute_url}"' in r.content.decode()
        data = _form_data(within=city.absolute_url, opening_hours="Mo 10:00-18:00")
        data["sure"] = "1"
        assert client.post(f"{venue.url}/edit", data).status_code == 302
        venue.refresh_from_db()
        assert venue.within_id == city.pk
        assert venue.opening_hours == "Mo 10:00-18:00"

    def test_card_on_mark_list(self):
        client = Client()
        user = _login(client, "placecard")
        venue = _place(
            "Le Grand Rex",
            place_type=PlaceType.CINEMA,
            address={
                "street": "1 Bd Poissonnière",
                "locality": "Paris",
                "country": "FR",
            },
        )
        Mark(user.identity, venue).update(ShelfType.WISHLIST, visibility=0)
        r = client.get(f"/users/{user.username}/wishlist/place/")
        assert r.status_code == 200
        html = r.content.decode()
        assert "<span>cinema</span>" in html
        assert "<span>Paris</span>" in html
        assert "<span>France</span>" in html
        assert "1 Bd Poissonnière, Paris, France" in html

    def test_edit_child_of_deleted_or_merged_parent(self):
        client = Client()
        _login(client, "placestale")
        old_city = _place("Old city", kind=PlaceKind.CITY)
        venue = _place("Venue", within=old_city)
        Place.objects.filter(pk=old_city.pk).update(is_deleted=True)
        html = client.get(f"{venue.url}/edit").content.decode()
        assert old_city.absolute_url not in html
        data = _form_data(sure="1")
        assert client.post(f"{venue.url}/edit", data).status_code == 302
        assert Place.objects.get(pk=venue.pk).within_id is None

        city = _place("City", kind=PlaceKind.CITY)
        target = _place("City again", kind=PlaceKind.CITY)
        other = _place("Other venue", within=city)
        Place.objects.filter(pk=city.pk).update(merged_to_item=target)
        html = client.get(f"{other.url}/edit").content.decode()
        assert f'value="{target.absolute_url}"' in html
        data = _form_data(within=target.absolute_url, sure="1")
        assert client.post(f"{other.url}/edit", data).status_code == 302
        assert Place.objects.get(pk=other.pk).within_id == target.pk

    def test_search_tab(self):
        client = Client()
        _login(client, "placesearcher")
        r = client.get("/search", {"q": "zzqqxx", "c": "place"})
        assert r.status_code == 200
        assert 'aria-current="page">Places' in r.content.decode()


@pytest.mark.django_db(databases="__all__")
class TestPlaceListQueries:
    def _search_queries(self, n: int) -> int:
        city = _place("City", kind=PlaceKind.CITY)
        pks = [_place(f"Venue {i}", within=city).pk for i in range(n)]
        places = list(Place.objects.filter(pk__in=pks))
        # as query_index does
        prefetch_related_objects(places, Item.external_resources_prefetch())
        result = (places, 1, n, None, None, None)
        client = Client()
        with patch("catalog.apis.query_index", return_value=result):
            with CaptureQueriesContext(connection) as ctx:
                r = client.get("/api/catalog/search", {"query": "venue"})
        assert r.status_code == 200
        data = r.json()["data"]
        assert len(data) == n
        assert {d["within"]["uuid"] for d in data} == {city.uuid}
        return len(ctx.captured_queries)

    def test_search_api_reads_parents_in_one_query(self):
        assert self._search_queries(2) == self._search_queries(6)
