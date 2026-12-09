import logging
import re
from pathlib import Path

import httpx
import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import translation

from catalog.common.downloaders import get_mock_file
from catalog.models import Place, PlaceKind
from common.models import SiteConfig
from journal.views.checkin import PLACE_NEAR_SIZE
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")

_TEST_DATA = Path(__file__).parent.parent.parent / "test_data"
_REVERSE = (
    "https://photon.komoot.io/reverse?lat=48.86&lon=2.34&radius=1&limit=8&lang=en"
    "&osm_tag=amenity&osm_tag=tourism&osm_tag=shop&osm_tag=leisure"
    "&osm_tag=%21tourism%3Aartwork"
)
URL = reverse("journal:place_near")


@pytest.fixture
def system_options(monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    return SiteConfig.system


@pytest.fixture
def user() -> User:
    return User.register(email="near-me@example.com", username="nearme")


@pytest.fixture
def client(user) -> Client:
    c = Client()
    c.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return c


@pytest.fixture
def photon(monkeypatch) -> list[str]:
    requests: list[str] = []

    async def get(self, url, **kwargs):
        requests.append(url)
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            content=(_TEST_DATA / get_mock_file(_REVERSE)).read_bytes(),
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    return requests


def _place(title: str, lat: float, lon: float) -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": title}], latitude=lat, longitude=lon
    )


def _post(client: Client, **data) -> str:
    with translation.override("en"):
        r = client.post(URL, data)
    assert r.status_code == 200, r.content
    return r.content.decode()


def test_catalog_then_photon(client, photon, isolated_cache):
    louvre = _place("Louvre", 48.8606, 2.3376)
    _place("Versailles", 48.8049, 2.1204)
    html = _post(client, lat="48.8574", lon="2.3436")
    # the position goes out rounded to 2 decimals
    assert photon == [_REVERSE]
    assert "48.857" not in photon[0] and "2.344" not in photon[0]
    assert f'data-place-uuid="{louvre.uuid}"' in html
    assert "Versailles" not in html
    assert re.search(r"venue • \d+0 m", html)
    assert html.index("Louvre") < html.index("Le Fumoir")
    assert reverse("journal:place_pick") in html
    assert "node/1871186489" in html
    assert "place-search-osm" not in html
    # nothing is kept that holds the position
    keys = list(getattr(cache, "_cache"))
    assert keys and not [k for k in keys if "48.8" in k or "2.34" in k]


def test_only_places_one_goes_to(client, photon, isolated_cache):
    cafe = _place("Cafe", 10.0005, 10)
    for title, kind in (
        ("Town", PlaceKind.CITY),
        ("Quarter", PlaceKind.DISTRICT),
        ("Land", PlaceKind.COUNTRY),
        ("Province", PlaceKind.REGION),
    ):
        Place.objects.create(
            localized_title=[{"lang": "en", "text": title}],
            latitude=10.0009,
            longitude=10,
            kind=kind,
        )
    html = _post(client, lat="10", lon="10")
    assert f'data-place-uuid="{cafe.uuid}"' in html
    assert html.count("data-place-uuid") == 1


def test_text_biases_a_search(client, photon, isolated_cache):
    _place("Louvre", 48.8606, 2.3376)
    _place("Orsay", 48.86, 2.3266)
    html = _post(client, lat="48.8574", lon="2.3436", q="louv")
    assert photon[0].startswith(
        "https://photon.komoot.io/api?q=louv&lat=48.86&lon=2.34"
    )
    assert "Louvre" in html and "Orsay" not in html


def test_limits(client, photon, isolated_cache):
    for i in range(PLACE_NEAR_SIZE + 2):
        _place(f"P{i}", 10 + i * 0.001, 10)
    html = _post(client, lat="10", lon="10")
    assert html.count("data-place-uuid") == PLACE_NEAR_SIZE
    # a second press at once does not go to Photon again
    html = _post(client, lat="10", lon="10")
    assert len(photon) == 1
    assert "Please try again later." in html
    assert html.count("data-place-uuid") == PLACE_NEAR_SIZE


def test_photon_off(client, photon, system_options, isolated_cache):
    _place("Louvre", 48.8606, 2.3376)
    system_options.photon_url = ""
    html = _post(client, lat="48.8574", lon="2.3436")
    assert photon == []
    assert "Louvre" in html and "place_pick" not in html


def test_photon_error(client, monkeypatch, isolated_cache, caplog):
    _place("Louvre", 48.8606, 2.3376)

    async def get(self, url, **kwargs):
        return httpx.Response(503, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    with caplog.at_level(logging.DEBUG):
        html = _post(client, lat="48.8574", lon="2.3436")
    assert "Louvre" in html
    assert any("Photon nearby lookup error" in r.getMessage() for r in caplog.records)
    assert not [r for r in caplog.records if "48.86" in r.getMessage()]


def test_photon_timeout(client, monkeypatch, isolated_cache):
    async def get(self, url, **kwargs):
        raise httpx.ReadTimeout("slow", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    html = _post(client, lat="48.8574", lon="2.3436")
    assert "No place found." in html


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"lat": "48.8"},
        {"lat": "x", "lon": "2"},
        {"lat": "91", "lon": "2"},
        {"lat": "1", "lon": "nan"},
    ],
)
def test_bad_input(client, photon, isolated_cache, data):
    assert client.post(URL, data).status_code == 400
    assert photon == []


def test_members_only(photon, isolated_cache):
    assert Client().post(URL, {"lat": "1", "lon": "1"}).status_code == 302
    assert photon == []


def test_post_only(client, photon, isolated_cache):
    assert client.get(URL, {"lat": "1", "lon": "1"}).status_code == 405


def test_picker_has_the_button(client, isolated_cache):
    html = client.get(reverse("journal:event_compose")).content.decode()
    assert 'class="secondary outline place-near"' in html
    assert URL in html
