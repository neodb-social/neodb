import json
import re
from datetime import UTC, date, datetime
from unittest.mock import patch

import pytest
from django.conf import settings
from django.db import connection
from django.template import Context, Template
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from catalog.models import Exhibition, Place, PlaceKind
from catalog.models.place import parse_nearby
from catalog.models.place_map import PlaceMap, dark_style_url
from catalog.templatetags.place_map import distance
from common.models import SiteConfig
from journal.models import Checkin, Event
from takahe.utils import Takahe
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")

TODAY = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
_JSON_SCRIPT = re.compile(
    r'<script type="application/json"[^>]*>(.*?)</script>', re.DOTALL
)


@pytest.fixture
def system_options(monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    return SiteConfig.system


def _place(title: str, lat: float | None = None, lon: float | None = None, **kw):
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": title}],
        latitude=lat,
        longitude=lon,
        **kw,
    )


def _get(url: str, client: Client | None = None, **params):
    # as the site itself, or every page says noindex
    return (client or Client()).get(url, params, HTTP_HOST=settings.SITE_DOMAIN)


def _markers(html: str) -> list[dict]:
    blocks = _JSON_SCRIPT.findall(html)
    assert len(blocks) == 1, blocks
    data = json.loads(blocks[0])
    assert data["type"] == "FeatureCollection"
    return data["features"]


def _nofollow(url: str, html: str) -> bool:
    return bool(re.search(rf'href="{re.escape(url)}"\s+rel="nofollow"', html))


def _without_map_data(html: str) -> str:
    html = _JSON_SCRIPT.sub("", html)
    return re.sub(r'\sdata-map-[a-z-]+="[^"]*"', "", html)


class TestParseNearby:
    def test_values(self):
        assert parse_nearby("48.8", " 2.3 ", None, None, 2000, 20) == (
            48.8,
            2.3,
            2000,
            20,
        )
        assert parse_nearby("1", "2", "100000", "1000", 2000, 20) == (
            1,
            2,
            50_000,
            100,
        )

    @pytest.mark.parametrize(
        "lat,lon,radius,limit",
        [
            (None, "2", None, None),
            ("1", "", None, None),
            ("x", "2", None, None),
            ("91", "2", None, None),
            ("1", "-181", None, None),
            ("nan", "2", None, None),
            ("1", "inf", None, None),
            ("1", "2", "0", None),
            ("1", "2", "-5", None),
            ("1", "2", "nan", None),
            ("1", "2", "inf", None),
            ("1", "2", "x", None),
            ("1", "2", None, "0"),
            ("1", "2", None, "1.5"),
            ("1", "2", None, "9" * 5000),
        ],
    )
    def test_bad(self, lat, lon, radius, limit):
        with pytest.raises(ValueError):
            parse_nearby(lat, lon, radius, limit, 2000, 20)


@pytest.mark.parametrize(
    "metres,text",
    [
        (0, "0 m"),
        (177.9, "180 m"),
        (994, "990 m"),
        (996, "1 km"),
        (1250, "1.2 km"),
        (1260, "1.3 km"),
        (3960, "4 km"),
        (9960, "10 km"),
        (12_600, "13 km"),
        (50_000, "50 km"),
    ],
)
def test_distance_text(metres, text):
    assert distance(metres) == text


RESULTS = reverse("catalog:place_nearby_results")


def _post(data: dict, client: Client | None = None, **extra):
    return (client or Client()).post(
        RESULTS, data, HTTP_HOST=settings.SITE_DOMAIN, **extra
    )


def _of(place: Place, client: Client | None = None, **params):
    return _get(reverse("catalog:place_nearby_of", args=[place.uuid]), client, **params)


def _member(name: str) -> tuple[User, Client]:
    user = User.register(email=f"{name}@example.com", username=name)
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return user, client


class TestNearMePage:
    def test_page(self):
        r = _get(reverse("catalog:place_nearby"))
        assert r.status_code == 200
        html = r.content.decode()
        assert 'content="noindex, nofollow"' in html
        assert f'data-url="{RESULTS}"' in html
        assert "place-near-me-results" in html
        assert "place-map" not in html and "dc-chips" not in html
        assert r.get("Referrer-Policy") != "no-referrer"

    def test_position_in_the_address_is_ignored(self):
        r = _get(reverse("catalog:place_nearby"), lat="48.8574", lon="2.35")
        assert r.status_code == 302
        assert r["Location"] == reverse("catalog:place_nearby")

    def test_noindex_is_its_own(self):
        place = _place("Hall", 1, 1)
        html = _get(place.url).content.decode()
        assert 'content="noindex' not in html

    def test_results(self):
        near = _place("Near", 48.8590, 2.35)
        far = _place("Far", 48.8700, 2.35)
        out = _place("Out", 49.5, 2.35)
        r = _post({"lat": "48.857", "lon": "2.35", "radius": ""})
        assert r.status_code == 200
        html = r.content.decode()
        assert "<html" not in html
        assert html.index(near.url) < html.index(far.url)
        assert out.url not in html
        assert "220 m" in html
        assert [f["properties"]["url"] for f in _markers(html)] == [
            near.url,
            far.url,
        ]
        # its map loads only on a press, and the radius buttons hold no point
        assert 'data-map-manual="1"' in html
        assert 'data-radius="5000"' in html
        assert "48.857" not in _JSON_SCRIPT.sub("", html)
        assert "lat=" not in html and 'href="#"' in html
        r = _post({"lat": "48.857", "lon": "2.35", "radius": "500"})
        assert far.url not in r.content.decode()

    def test_csrf(self):
        client = Client(enforce_csrf_checks=True)
        html = _get(reverse("catalog:place_nearby"), client).content.decode()
        token = re.search(r"'X-CSRFToken'\] = '([^']+)'", html)
        assert token
        data = {"lat": "1", "lon": "2"}
        assert _post(data, client).status_code == 403
        assert _post(data, client, HTTP_X_CSRFTOKEN=token[1]).status_code == 200

    def test_get_is_refused(self):
        r = _get(RESULTS, lat="1", lon="2")
        assert r.status_code == 405

    @pytest.mark.parametrize(
        "data",
        [
            {},
            {"lat": "48.8"},
            {"lon": "2.3"},
            {"lat": "x", "lon": "2"},
            {"lat": "100", "lon": "2"},
            {"lat": "1", "lon": "2", "radius": "-1"},
            {"lat": "1", "lon": "2", "radius": "nan"},
            {"lat": "1", "lon": "2", "radius": "1e999"},
        ],
    )
    def test_bad_input(self, data):
        assert _post(data).status_code == 400

    def test_radius_cap(self):
        _place("Near", 10.0, 10.001)
        # about 20 km away
        _place("Twenty", 10.18, 10.0)
        data = {"lat": "10", "lon": "10", "radius": "50000"}
        html = _post(data).content.decode()
        assert "Near" in html and "Twenty" not in html
        assert 'aria-current="true">10 km' in html and "50000" not in html
        _user, client = _member("nearbywide")
        html = _post(data, client).content.decode()
        assert "Twenty" in html and 'aria-current="true">50 km' in html

    def test_decimal_comma_language(self):
        # about 1.3 km away
        _place("Hall", 1.0117, 2.0)
        r = Client().post(
            f"{RESULTS}?lang=de",
            {"lat": "1", "lon": "2"},
            HTTP_HOST=settings.SITE_DOMAIN,
        )
        html = r.content.decode()
        assert "1,3 km" in html
        # the values that go back in a request still parse
        for radius in re.findall(r'data-radius="([^"]*)"', html):
            assert parse_nearby("1", "2", radius, None, 1, 1)[2] == float(radius)
        for value in re.findall(r'data-map-[a-z-]+="([^"]*)"', html):
            assert not re.search(r"\d,\d", value)
        assert _markers(html)

    def test_head(self):
        assert Client().head(reverse("catalog:place_nearby")).status_code == 200


class TestNearbyOfPlace:
    def test_page(self):
        here = _place("Here", 48.8574, 2.35)
        near = _place("Near", 48.8590, 2.35)
        far = _place("Far", 48.8700, 2.35)
        r = _of(here)
        assert r.status_code == 200
        assert r.get("Referrer-Policy") != "no-referrer"
        html = r.content.decode()
        assert 'content="noindex, nofollow"' in html
        assert html.index(here.url) < html.index(near.url) < html.index(far.url)
        assert "180 m" in html
        assert [f["properties"]["url"] for f in _markers(html)] == [
            here.url,
            near.url,
            far.url,
        ]
        assert "data-map-manual" not in html
        url = reverse("catalog:place_nearby_of", args=[here.uuid])
        assert _nofollow(f"{url}?radius=5000", html)
        assert "lat=" not in html and "place-near-me" not in html
        assert _nofollow(reverse("catalog:place_nearby"), html)
        assert far.url not in _of(here, radius="500").content.decode()

    def test_radius_cap(self):
        here = _place("Here", 10.0, 10.0)
        _place("Twenty", 10.18, 10.0)
        html = _of(here, radius="50000").content.decode()
        assert "Twenty" not in html and "radius=50000" not in html
        assert 'aria-current="true">10 km' in html
        _user, client = _member("nearbyof")
        html = _of(here, client, radius="50000").content.decode()
        assert "Twenty" in html and 'aria-current="true">50 km' in html

    def test_bad(self):
        here = _place("Here", 1, 1)
        assert _of(here, radius="nan").status_code == 400
        assert _of(_place("Nowhere")).status_code == 404
        here.is_deleted = True
        here.save()
        assert _of(here).status_code == 404

    def test_merged(self):
        old = _place("Old", 1, 1)
        new = _place("New", 1, 1)
        old.merge_to(new)
        r = _of(old)
        assert r.status_code == 302
        assert r["Location"] == reverse("catalog:place_nearby_of", args=[new.uuid])

    def test_head(self):
        here = _place("Here", 1, 1)
        url = reverse("catalog:place_nearby_of", args=[here.uuid])
        assert Client().head(url).status_code == 200

    def test_events(self):
        hall = _place("Hall", 10.0, 10.0)
        next_door = _place("Next door", 10.001, 10.0)
        elsewhere = _place("Elsewhere", 30.0, 30.0)
        Exhibition.objects.create(
            localized_title=[{"lang": "en", "text": "On now here"}],
            venue=hall,
            opening_date=date(2026, 6, 1),
            closing_date=date(2026, 7, 1),
        )
        Exhibition.objects.create(
            localized_title=[{"lang": "en", "text": "Next month next door"}],
            venue=next_door,
            opening_date=date(2026, 7, 10),
            closing_date=date(2026, 7, 20),
        )
        Exhibition.objects.create(
            localized_title=[{"lang": "en", "text": "Far away"}],
            venue=elsewhere,
            opening_date=date(2026, 6, 1),
            closing_date=date(2026, 7, 1),
        )
        with patch("catalog.models.place_events.timezone.now", return_value=TODAY):
            html = _of(hall).content.decode()
            posted = _post({"lat": "10.001", "lon": "10"}).content.decode()
        for text in (html, posted):
            assert "On now here" in text and "Next month next door" in text
            assert "Far away" not in text
            assert text.index("On now here") < text.index("Next month next door")

    def test_event_lists_are_capped(self, monkeypatch):
        monkeypatch.setattr("catalog.views.place.NEARBY_EVENTS_SHOWN", 2)
        hall = _place("Hall", 10.0, 10.0)
        for i in range(3):
            Exhibition.objects.create(
                localized_title=[{"lang": "en", "text": f"Show {i}"}],
                venue=hall,
                opening_date=date(2026, 6, 1),
                closing_date=date(2026, 7, 1 + i),
            )
        with patch("catalog.models.place_events.timezone.now", return_value=TODAY):
            html = _of(hall).content.decode()
        assert "Show 0" in html and "Show 1" in html
        assert "Show 2" not in html
        assert "2 of 3 items shown." in html

    def test_decimal_comma_language(self):
        place = _place("Rex", 48.8705334, 2.3476486)
        _place("Next door", 48.871, 2.3476486)
        html = _get(place.url, lang="de").content.decode()
        url = reverse("catalog:place_nearby_of", args=[place.uuid])
        assert _nofollow(url, html)
        html = _of(place, lang="de").content.decode()
        assert 'lang="de"' in html
        for value in re.findall(r'data-map-[a-z-]+="([^"]*)"', html):
            assert not re.search(r"\d,\d", value)
        assert _markers(html)


class TestNearbyKinds:
    """Countries and regions are never near; the nearby pages and Near me
    list only the places one goes to."""

    def test_area_centroid_is_not_listed(self):
        here = _place("Here", 30.0, 30.0)
        _place("Town centre", 30.0009, 30.0, kind=PlaceKind.CITY)
        _place("Quarter", 30.0008, 30.0, kind=PlaceKind.DISTRICT)
        _place("Land", 30.0007, 30.0, kind=PlaceKind.COUNTRY)
        _place("Province", 30.0006, 30.0, kind=PlaceKind.REGION)
        cafe = _place("Cafe", 30.0005, 30.0)
        legacy = _place("Legacy", 30.0004, 30.0)
        Place.objects.filter(pk=legacy.pk).update(
            metadata={"localized_title": [{"lang": "en", "text": "Legacy"}]}
        )
        blank = _place("Blank", 30.0003, 30.0)
        Place.objects.filter(pk=blank.pk).update(
            metadata={**(blank.metadata or {}), "kind": ""}
        )
        areas = ("Town centre", "Quarter", "Land", "Province")
        section = _get(
            reverse("catalog:place_nearby_section", args=[here.uuid])
        ).content.decode()
        page = _of(here).content.decode()
        posted = _post({"lat": "30", "lon": "30"}).content.decode()
        for html in (section, page, posted):
            assert cafe.url in html and legacy.url in html
            assert blank.url in html
            for name in areas:
                assert name not in html
        titles = [p.display_title for p in Place.nearby(30, 30, 1000, 20)]
        assert "Town centre" in titles and "Quarter" in titles
        assert "Land" not in titles and "Province" not in titles
        data = Client().get("/api/place/nearby", {"lat": "30", "lon": "30"}).json()
        titles = [p["title"] for p in data["data"]]
        assert "Town centre" in titles and "Land" not in titles
        assert "Province" not in titles


class TestNearbyVisibility:
    """Events of members on the nearby pages follow the rule of the post."""

    @pytest.fixture
    def hall(self):
        return _place("Hall", 10.0, 10.0)

    def _event(self, user: User, hall: Place, title: str, visibility: int = 0):
        return Event.update_local_event(
            user.identity,
            title=title,
            start_time=datetime(2099, 1, 1, 18, 0, tzinfo=UTC),
            timezone="UTC",
            place=hall,
            visibility=visibility,
        )

    def _seen(self, hall: Place, client: Client | None = None) -> str:
        page = _of(hall, client).content.decode()
        posted = _post({"lat": "10", "lon": "10"}, client).content.decode()
        assert ("Open reading" in page) == ("Open reading" in posted)
        assert ("Friends reading" in page) == ("Friends reading" in posted)
        return page

    def test_public_and_private(self, hall):
        host, _ = _member("nearbyhost")
        public = self._event(host, hall, "Open reading")
        self._event(host, hall, "Secret reading", visibility=2)
        html = self._seen(hall)
        assert public.url in html and "Secret reading" not in html

    def test_followers_only(self, hall):
        host, _ = _member("nearbyfriendhost")
        self._event(host, hall, "Friends reading", visibility=1)
        follower, follower_client = _member("nearbyfollower")
        _stranger, stranger_client = _member("nearbystranger")
        Takahe.follow(follower.identity.pk, host.identity.pk, True)
        assert "Friends reading" in self._seen(hall, follower_client)
        assert "Friends reading" not in self._seen(hall, stranger_client)
        assert "Friends reading" not in self._seen(hall)

    @pytest.mark.parametrize("viewer_blocks", [True, False])
    def test_blocked(self, hall, viewer_blocks):
        host, _ = _member("nearbyblockhost")
        self._event(host, hall, "Open reading")
        viewer, client = _member("nearbyblockviewer")
        if viewer_blocks:
            Takahe.block(viewer.identity.pk, host.identity.pk)
        else:
            Takahe.block(host.identity.pk, viewer.identity.pk)
        assert "Open reading" not in self._seen(hall, client)
        assert "Open reading" in self._seen(hall)

    def test_not_viewable_by_guests(self, hall):
        host, _ = _member("nearbyshyhost")
        self._event(host, hall, "Open reading")
        host.identity.anonymous_viewable = False
        host.identity.save()
        assert "Open reading" not in self._seen(hall)
        _viewer, client = _member("nearbyshyviewer")
        assert "Open reading" in self._seen(hall, client)


class TestNearbySection:
    def test_section(self):
        here = _place("Here", 20.0, 20.0)
        for i in range(10):
            _place(f"P{i}", 20.0 + (i + 1) * 0.001, 20.0)
        _place("Away", 20.1, 20.0)
        url = reverse("catalog:place_nearby_section", args=[here.uuid])
        html = _get(url).content.decode()
        assert f'href="{here.url}"' not in html
        assert html.count("<li>") == 8
        assert "P0" in html and "P8" not in html and "Away" not in html
        more = reverse("catalog:place_nearby_of", args=[here.uuid])
        assert _nofollow(more, html)
        assert "lat=" not in html

    def test_place_page(self):
        here = _place("Here", 20.0, 20.0)
        html = _get(here.url).content.decode()
        assert reverse("catalog:place_nearby_section", args=[here.uuid]) in html
        url = reverse("catalog:place_nearby_of", args=[here.uuid])
        assert _nofollow(url, html)
        bare = _place("Nowhere")
        html = _get(bare.url).content.decode()
        assert "/nearby" not in html
        url = reverse("catalog:place_nearby_section", args=[bare.uuid])
        assert _get(url).content == b""

    def test_deleted(self):
        here = _place("Here", 20.0, 20.0)
        here.is_deleted = True
        here.save()
        url = reverse("catalog:place_nearby_section", args=[here.uuid])
        assert _get(url).status_code == 404


class TestNearbyApi:
    URL = "/api/place/nearby"

    def test_anonymous(self):
        near = _place("Near", 48.8590, 2.35)
        _place("Far", 48.8700, 2.35)
        r = Client().get(self.URL, {"lat": "48.8574", "lon": "2.35"})
        assert r.status_code == 200, r.content
        data = r.json()
        assert set(data) == {"data", "has_more"}
        assert len(data["data"]) == 2 and data["has_more"] is False
        first = data["data"][0]
        assert first["uuid"] == near.uuid
        assert first["distance"] == 178
        assert first["latitude"] == 48.859 and first["kind"] == "venue"
        r = Client().get(self.URL, {"lat": "48.8574", "lon": "2.35", "limit": "1"})
        assert len(r.json()["data"]) == 1 and r.json()["has_more"] is True
        r = Client().get(self.URL, {"lat": "48.8574", "lon": "2.35", "limit": "2"})
        assert r.json()["has_more"] is False
        r = Client().get(self.URL, {"lat": "48.8574", "lon": "2.35", "radius": "100"})
        assert r.json() == {"data": [], "has_more": False}

    def test_has_more_at_the_cap(self):
        for i in range(101):
            _place(f"P{i}", 7 + i * 0.0001, 7)
        r = Client().get(self.URL, {"lat": "7", "lon": "7", "limit": "500"})
        data = r.json()
        assert len(data["data"]) == 100 and data["has_more"] is True

    def test_route_is_not_an_item(self):
        r = Client().get(self.URL)
        assert r.status_code == 400
        assert r.json() == {"message": "Invalid parameter"}

    @pytest.mark.parametrize(
        "params",
        [
            {"lat": "x", "lon": "2"},
            {"lat": "1", "lon": "200"},
            {"lat": "1", "lon": "2", "radius": "0"},
            {"lat": "1", "lon": "2", "radius": "nan"},
            {"lat": "1", "lon": "2", "limit": "-3"},
            {"lat": "1", "lon": "2", "limit": "many"},
        ],
    )
    def test_bad_input(self, params):
        assert Client().get(self.URL, params).status_code == 400

    def test_caps(self):
        _place("Inside", 49.2, 2.35)
        # about 60 km away, beyond the cap of 50 km
        _place("Away", 49.3974, 2.35)
        r = Client().get(
            self.URL,
            {"lat": "48.8574", "lon": "2.35", "radius": "1000000", "limit": "5000"},
        )
        assert r.status_code == 200
        assert [p["title"] for p in r.json()["data"]] == ["Inside"]

    def test_query_count(self):
        city = _place("City", kind=PlaceKind.CITY)
        for i in range(3):
            _place(f"P{i}", 5 + i * 0.001, 5, within=city)
        with CaptureQueriesContext(connection) as few:
            Client().get(self.URL, {"lat": "5", "lon": "5"})
        for i in range(3, 9):
            _place(f"P{i}", 5 + i * 0.001, 5, within=city)
        with CaptureQueriesContext(connection) as many:
            r = Client().get(self.URL, {"lat": "5", "lon": "5"})
        assert len(r.json()["data"]) == 9
        assert r.json()["data"][0]["within"]["title"] == "City"
        assert len(many.captured_queries) == len(few.captured_queries)


class TestPlaceMap:
    def test_venue(self):
        venue = _place("Hall", 10.5, 20.25)
        html = _get(venue.url).content.decode()
        markers = _markers(html)
        assert markers == [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [20.25, 10.5]},
                "properties": {"title": "Hall", "url": "", "kind": "venue"},
            }
        ]
        assert 'data-map-label="Map of Hall"' in html

    def test_no_coordinates(self):
        html = _get(_place("Nowhere").url).content.decode()
        assert "place-map" not in html

    def test_area(self, monkeypatch):
        monkeypatch.setattr("catalog.models.place_map.AREA_MAP_LIMIT", 3)
        city = _place("City", 0.0, 0.0, kind=PlaceKind.CITY)
        _place("No point", within=city)
        gone = _place("Gone", 0.0001, 0.0, within=city)
        gone.is_deleted = True
        gone.save()
        for i in range(5):
            _place(f"P{i}", 0.0, (5 - i) * 0.01, within=city)
        _place("Elsewhere", 0.0, 0.001)
        area = PlaceMap.of_place(city)
        assert area is not None
        assert area.total == 5 and area.capped
        assert [f["properties"]["title"] for f in area.features] == [
            "P4",
            "P3",
            "P2",
        ]
        html = _get(city.url).content.decode()
        assert len(_markers(html)) == 3
        assert "3 of 5 places shown." in html

    def test_area_without_own_point(self, monkeypatch):
        monkeypatch.setattr("catalog.models.place_map.AREA_MAP_LIMIT", 2)
        region = _place("Region", kind=PlaceKind.REGION)
        # the mean of the points within is on the antimeridian
        _place("East", 0.0, 179.9, within=region)
        _place("West", 0.0, -179.9, within=region)
        _place("Far east", 0.0, 170.0, within=region)
        area = PlaceMap.of_place(region)
        assert area is not None and area.total == 3
        assert sorted(f["properties"]["title"] for f in area.features) == [
            "East",
            "West",
        ]

    def test_area_without_children(self):
        city = _place("City", 1.0, 1.0, kind=PlaceKind.CITY)
        _place("No point", within=city)
        area = PlaceMap.of_place(city)
        assert area is not None and area.total == 1
        assert area.features[0]["properties"]["url"] == ""

    def test_public_data_only(self):
        city = _place("City", 1.0, 1.0, kind=PlaceKind.CITY)
        _place("Child", 1.001, 1.0, within=city, address={"street": "1 Main St"})
        html = _get(city.url).content.decode()
        for feature in _markers(html):
            assert set(feature) == {"type", "geometry", "properties"}
            assert set(feature["properties"]) == {"title", "url", "kind"}
        assert "1 Main St" not in _JSON_SCRIPT.findall(html)[0]

    def test_no_request_before_press(self):
        venue = _place("Hall", 10.5, 20.25)
        html = _get(venue.url).content.decode()
        assert "tiles.openfreemap.org" in html
        rest = _without_map_data(html)
        for host in ("openfreemap", "maplibre", "/styles/"):
            assert host not in rest
        # the controls stay hidden until the script runs
        assert re.search(r'class="place-map-controls" hidden', html)
        assert re.search(r'class="place-map-canvas" hidden', html)
        assert "/s/js/place_map.js" in html or "js/place_map.js" in html

    def test_partial_alone(self):
        venue = _place("Hall", 10.5, 20.25)
        tpl = Template("{% load place_map %}{% place_map m %}")
        html = tpl.render(
            Context({"m": PlaceMap.of_place(venue), "cdn_url": "https://cdn.example"})
        )
        assert 'data-map-lib="https://cdn.example/npm/maplibre-gl@' in html
        rest = _without_map_data(html)
        assert "https://" not in rest
        assert tpl.render(Context({"m": None})).strip() == ""

    def test_off(self, system_options):
        venue = _place("Hall", 10.5, 20.25)
        system_options.map_style_url = ""
        assert PlaceMap.of_place(venue) is None
        html = _get(venue.url).content.decode()
        assert "place-map" not in html
        assert "openfreemap" not in html
        html = _post({"lat": "10.5", "lon": "20.25"}).content.decode()
        assert "Hall" in html and "place-map" not in html

    def test_dark_style(self):
        base = "https://tiles.openfreemap.org/styles/"
        assert dark_style_url(base + "liberty") == base + "dark"
        assert dark_style_url(base + "positron") == base + "dark"
        assert dark_style_url(base + "dark") == ""
        assert dark_style_url("https://tiles.example.org/style.json") == ""
        html = _get(_place("Hall", 1, 1).url).content.decode()
        assert f'data-map-style-dark="{base}dark"' in html

    def test_own_style(self, system_options):
        system_options.map_style_url = "https://tiles.example.org/style.json"
        html = _get(_place("Hall", 1, 1).url).content.decode()
        assert 'data-map-style="https://tiles.example.org/style.json"' in html
        assert "data-map-style-dark" not in html

    def test_event_page(self):
        user = User.register(email="mapevent@example.com", username="mapevent")
        hall = _place("Hall", 10.0, 10.0)
        event = Event.update_local_event(
            user.identity,
            title="Reading",
            start_time=datetime(2099, 1, 1, 18, 0, tzinfo=UTC),
            timezone="UTC",
            place=hall,
        )
        markers = _markers(_get(event.url).content.decode())
        assert [m["properties"]["url"] for m in markers] == [hall.url]
        nowhere = _place("Nowhere")
        event = Event.update_local_event(
            user.identity,
            title="Reading",
            start_time=datetime(2099, 1, 1, 18, 0, tzinfo=UTC),
            timezone="UTC",
            event=event,
            place=nowhere,
        )
        assert "place-map" not in _get(event.url).content.decode()

    def test_checkin_page(self):
        user = User.register(email="mapcheckin@example.com", username="mapcheckin")
        hall = _place("Hall", 10.0, 10.0)
        checkin = Checkin.check_in(user.identity, hall, "here", visibility=0)
        markers = _markers(_get(checkin.url).content.decode())
        assert [m["properties"]["url"] for m in markers] == [hall.url]
        hall.is_deleted = True
        hall.save()
        assert "place-map" not in _get(checkin.url).content.decode()
