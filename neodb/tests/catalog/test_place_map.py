import json
import re
from datetime import UTC, date, datetime
from unittest.mock import patch
from urllib.parse import unquote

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


class TestNearbyPage:
    def test_without_position(self):
        r = _get(reverse("catalog:place_nearby"))
        assert r.status_code == 200
        html = r.content.decode()
        assert '<meta name="robots" content="noindex">' in html
        assert "place-near-me" in html
        assert "place-map" not in html

    def test_noindex_is_its_own(self):
        place = _place("Hall", 1, 1)
        html = _get(place.url).content.decode()
        assert 'content="noindex"' not in html

    def test_results(self):
        near = _place("Near", 48.8590, 2.35)
        far = _place("Far", 48.8700, 2.35)
        out = _place("Out", 49.5, 2.35)
        r = _get(reverse("catalog:place_nearby"), lat="48.8574", lon="2.35")
        assert r.status_code == 200
        html = r.content.decode()
        assert html.index(near.url) < html.index(far.url)
        assert out.url not in html
        assert "180 m" in html
        assert 'content="noindex"' in html
        assert r["Referrer-Policy"] == "no-referrer"
        assert [f["properties"]["url"] for f in _markers(html)] == [
            near.url,
            far.url,
        ]
        # the radius links keep the position
        assert "radius=5000" in html and "lat=48.8574" in html
        r = _get(
            reverse("catalog:place_nearby"), lat="48.8574", lon="2.35", radius="500"
        )
        assert far.url not in r.content.decode()

    @pytest.mark.parametrize(
        "params",
        [
            {"lat": "48.8"},
            {"lon": "2.3"},
            {"lat": "x", "lon": "2"},
            {"lat": "100", "lon": "2"},
            {"lat": "1", "lon": "2", "radius": "-1"},
            {"lat": "1", "lon": "2", "radius": "nan"},
            {"lat": "1", "lon": "2", "radius": "1e999"},
        ],
    )
    def test_bad_input(self, params):
        assert _get(reverse("catalog:place_nearby"), **params).status_code == 400

    def test_events(self):
        hall = _place("Hall", 10.0, 10.0)
        elsewhere = _place("Elsewhere", 30.0, 30.0)
        Exhibition.objects.create(
            localized_title=[{"lang": "en", "text": "On now here"}],
            venue=hall,
            opening_date=date(2026, 6, 1),
            closing_date=date(2026, 7, 1),
        )
        Exhibition.objects.create(
            localized_title=[{"lang": "en", "text": "Next month here"}],
            venue=hall,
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
            html = _get(
                reverse("catalog:place_nearby"), lat="10.001", lon="10"
            ).content.decode()
        assert "On now here" in html and "Next month here" in html
        assert "Far away" not in html
        assert html.index("On now here") < html.index("Next month here")

    def test_member_events(self):
        user = User.register(email="nearby@example.com", username="nearbyhost")
        hall = _place("Hall", 10.0, 10.0)
        public = Event.update_local_event(
            user.identity,
            title="Open reading",
            start_time=datetime(2099, 1, 1, 18, 0, tzinfo=UTC),
            timezone="UTC",
            place=hall,
        )
        Event.update_local_event(
            user.identity,
            title="Secret reading",
            start_time=datetime(2099, 1, 2, 18, 0, tzinfo=UTC),
            timezone="UTC",
            place=hall,
            visibility=2,
        )
        html = _get(reverse("catalog:place_nearby"), lat="10", lon="10").content
        assert public.url in html.decode()
        assert b"Secret reading" not in html

    def test_decimal_comma_language(self):
        _place("Hall", 1.001, 2.0)
        html = _get(
            reverse("catalog:place_nearby"), lat="1", lon="2", lang="de"
        ).content.decode()
        assert 'lang="de"' in html
        # the values that Near me puts back in the address still parse
        radius = re.search(r'data-radius="([^"]*)"', html)
        assert radius and parse_nearby("1", "2", radius[1], None, 1, 1)[2] == 2000
        for value in re.findall(r'data-map-[a-z-]+="([^"]*)"', html):
            assert not re.search(r"\d,\d", value)
        assert _markers(html)
        place = _place("Rex", 48.8705334, 2.3476486)
        html = _get(place.url, lang="de").content.decode()
        link = re.search(r'place/nearby\?lat=([^&"]+)&amp;lon=([^&"]+)"', html)
        assert link and parse_nearby(link[1], link[2], None, None, 1, 1)[:2] == (
            48.8705334,
            2.3476486,
        )
        assert re.search(r'data-map-[a-z-]+="[^"]*"', html)

    def test_login_link_leaves_the_position_out(self):
        html = _get(
            reverse("catalog:place_nearby"), lat="48.8574", lon="2.35"
        ).content.decode()
        nexts = [unquote(n) for n in re.findall(r'[?&]next=([^"&]*)', html)]
        assert "/place/nearby" in nexts
        assert not [n for n in nexts if "48.8574" in n]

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
            html = _get(
                reverse("catalog:place_nearby"), lat="10", lon="10"
            ).content.decode()
        assert "Show 0" in html and "Show 1" in html
        assert "Show 2" not in html
        assert "2 of 3 items shown." in html

    def test_head(self):
        r = Client().head(reverse("catalog:place_nearby"), {"lat": "1", "lon": "1"})
        assert r.status_code == 200


class TestNearbySection:
    def test_section(self):
        here = _place("Here", 20.0, 20.0)
        for i in range(10):
            _place(f"P{i}", 20.0 + (i + 1) * 0.001, 20.0)
        _place("Away", 20.1, 20.0)
        url = reverse("catalog:place_nearby_section", args=[here.uuid])
        html = _get(url).content.decode()
        assert here.url not in html
        assert html.count("<li>") == 8
        assert "P0" in html and "P8" not in html and "Away" not in html
        assert "lat=20&amp;lon=20" in html or "lat=20&lon=20" in html

    def test_place_page(self):
        here = _place("Here", 20.0, 20.0)
        html = _get(here.url).content.decode()
        assert reverse("catalog:place_nearby_section", args=[here.uuid]) in html
        assert f"{reverse('catalog:place_nearby')}?lat=20" in html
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
        assert data["count"] == 2 and data["pages"] == 1
        first = data["data"][0]
        assert first["uuid"] == near.uuid
        assert first["distance"] == 178
        assert first["latitude"] == 48.859 and first["kind"] == "venue"
        r = Client().get(self.URL, {"lat": "48.8574", "lon": "2.35", "limit": "1"})
        assert r.json()["count"] == 1
        r = Client().get(self.URL, {"lat": "48.8574", "lon": "2.35", "radius": "100"})
        assert r.json() == {"data": [], "pages": 0, "count": 0}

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
        assert r.json()["count"] == 9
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
        html = _get(
            reverse("catalog:place_nearby"), lat="10.5", lon="20.25"
        ).content.decode()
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
