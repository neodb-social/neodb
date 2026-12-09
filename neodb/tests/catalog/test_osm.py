import asyncio
import uuid
from pathlib import Path

import httpx
import pytest
from django.utils import translation

from catalog.common import SiteManager, use_local_response
from catalog.common.downloaders import DownloadError, get_mock_file
from catalog.models import (
    ExternalResource,
    IdType,
    ItemCategory,
    People,
    PeopleType,
    Place,
    PlaceKind,
    PlaceType,
    SiteName,
)
from catalog.sites.osm import (
    OpenStreetMap,
    PhotonPlace,
    classify,
    localized_names,
    nominatim_address,
)
from catalog.search import ExternalSearchResultItem, ExternalSources
from catalog.sites import FediverseInstance
from common.models import SiteConfig
from common.sentry import before_breadcrumb

_TEST_DATA = Path(__file__).parent.parent.parent / "test_data"


@pytest.fixture
def system_options(monkeypatch):
    monkeypatch.setattr(SiteConfig, "__forced__", True, raising=False)
    monkeypatch.setattr(SiteConfig, "system", SiteConfig.system.model_copy(deep=True))
    return SiteConfig.system


def _content(url: str):
    site = SiteManager.get_site_by_url(url)
    assert site is not None
    return site.scrape()


class TestOSMUrl:
    def test_parse(self):
        for url in [
            "https://www.openstreetmap.org/node/690982176",
            "https://openstreetmap.org/node/690982176",
            "http://www.openstreetmap.org/node/690982176#map=19/48.87/2.35",
            "https://www.openstreetmap.org/node/690982176?layers=N",
            "https://places.pub/node/690982176",
        ]:
            site = SiteManager.get_site_by_url(url)
            assert site is not None, url
            assert site.ID_TYPE == IdType.OpenStreetMap
            assert site.id_value == "node/690982176"
            assert site.url == "https://www.openstreetmap.org/node/690982176"

    def test_element_types(self):
        for element in ["node", "way", "relation"]:
            site = SiteManager.get_site_by_url(
                f"https://www.openstreetmap.org/{element}/7444"
            )
            assert site is not None
            assert site.id_value == f"{element}/7444"

    def test_not_an_element(self):
        for url in [
            "https://www.openstreetmap.org/changeset/1",
            "https://www.openstreetmap.org/user/someone",
            "https://www.openstreetmap.org/node/abc",
            "https://www.openstreetmap.org/#map=12/48.85/2.35",
        ]:
            assert not OpenStreetMap.validate_url(url), url

    def test_lookup_url(self):
        base = "https://nominatim.example.org"
        assert OpenStreetMap.lookup_url(base, "way/24642569") == (
            "https://nominatim.example.org/lookup?osm_ids=W24642569"
            "&format=jsonv2&addressdetails=1&extratags=1&namedetails=1"
        )
        assert OpenStreetMap.lookup_url(base, "area/1") is None
        assert OpenStreetMap.lookup_url(base, "node/x") is None


class TestOSMMapping:
    def test_classify(self):
        assert classify("amenity", "cinema") == (PlaceKind.VENUE, PlaceType.CINEMA)
        assert classify("amenity", "theatre") == (PlaceKind.VENUE, PlaceType.THEATER)
        assert classify("tourism", "museum") == (PlaceKind.VENUE, PlaceType.MUSEUM)
        assert classify("shop", "books") == (PlaceKind.VENUE, PlaceType.BOOKSTORE)
        assert classify("amenity", "pub") == (PlaceKind.VENUE, PlaceType.BAR)
        assert classify("historic", "castle") == (PlaceKind.VENUE, PlaceType.LANDMARK)
        assert classify("amenity", "arts_centre") == (PlaceKind.VENUE, PlaceType.OTHER)
        assert classify("", "") == (PlaceKind.VENUE, PlaceType.OTHER)

    def test_classify_areas(self):
        assert classify("place", "city") == (PlaceKind.CITY, None)
        assert classify("place", "town") == (PlaceKind.CITY, None)
        assert classify("place", "country") == (PlaceKind.COUNTRY, None)
        assert classify("place", "state") == (PlaceKind.REGION, None)
        assert classify("place", "suburb") == (PlaceKind.DISTRICT, None)
        assert classify("boundary", "administrative", 4) == (PlaceKind.COUNTRY, None)
        assert classify("boundary", "administrative", 8) == (PlaceKind.REGION, None)
        assert classify("boundary", "administrative", 15) == (PlaceKind.CITY, None)
        assert classify("boundary", "administrative", 20) == (
            PlaceKind.DISTRICT,
            None,
        )
        assert classify("boundary", "administrative", None) == (
            PlaceKind.REGION,
            None,
        )

    def test_address_levels(self):
        a = {
            "house_number": "4",
            "road": "Kensington Gore",
            "suburb": "Knightsbridge",
            "city": "City of Westminster",
            "state": "England",
            "postcode": "SW7 2AP",
            "country_code": "gb",
        }
        assert nominatim_address(a, PlaceKind.VENUE) == {
            "street": "4 Kensington Gore",
            "locality": "City of Westminster",
            "region": "England",
            "postal_code": "SW7 2AP",
            "country": "GB",
        }
        assert nominatim_address(a, PlaceKind.DISTRICT) == {
            "locality": "City of Westminster",
            "region": "England",
            "country": "GB",
        }
        assert nominatim_address(a, PlaceKind.CITY) == {
            "region": "England",
            "country": "GB",
        }
        assert nominatim_address(a, PlaceKind.COUNTRY) == {"country": "GB"}
        assert nominatim_address(None, PlaceKind.VENUE) == {}  # type: ignore[arg-type]

    def test_localized_names(self, monkeypatch):
        monkeypatch.setattr("catalog.sites.osm.WIKIDATA_PREFERRED_LANGS", ["en", "zh"])
        names = {
            "name": "Musée du Louvre",
            "name:en": "Louvre Museum",
            "name:fr": "Musée du Louvre",
            "name:zh": "卢浮宫博物馆",
            "alt_name:zh": "卢浮宫",
        }
        assert localized_names("Musée du Louvre", names) == [
            {"lang": "fr", "text": "Musée du Louvre"},
            {"lang": "en", "text": "Louvre Museum"},
            {"lang": "zh", "text": "卢浮宫博物馆"},
        ]
        assert localized_names(
            "Royal Albert Hall", {"name:en": "Royal Albert Hall"}
        ) == [{"lang": "en", "text": "Royal Albert Hall"}]
        assert localized_names(None, {}) == []


@pytest.mark.django_db(databases="__all__")
class TestOSMScrape:
    @use_local_response
    def test_cinema(self):
        content = _content("https://www.openstreetmap.org/node/690982176")
        m = content.metadata
        assert m["title"] == "Le Grand Rex"
        assert m["kind"] == "venue"
        assert m["place_type"] == "cinema"
        assert m["latitude"] == pytest.approx(48.8705334)
        assert m["longitude"] == pytest.approx(2.3476486)
        assert m["address"] == {
            "country": "FR",
            "region": "Île-de-France",
            "locality": "Paris",
            "postal_code": "75002",
            "street": "Boulevard Poissonnière",
        }
        assert m["official_site"] == "https://www.legrandrex.com"
        assert m["opening_hours"] is None
        assert content.lookup_ids == {IdType.WikiData: "Q1809902"}

    @use_local_response
    def test_museum(self):
        m = _content("https://www.openstreetmap.org/relation/7515426").metadata
        assert m["title"] == "Musée du Louvre"
        assert m["kind"] == "venue"
        assert m["place_type"] == "museum"
        assert m["opening_hours"].startswith("Mo,Th,Sa-Su 09:00-18:00")
        assert m["official_site"] == "https://www.louvre.fr"
        assert {"lang": "en", "text": "Louvre Museum"} in m["localized_title"]
        assert m["localized_title"][0]["text"] == "Musée du Louvre"

    @use_local_response
    def test_city(self):
        content = _content("https://www.openstreetmap.org/relation/7444")
        m = content.metadata
        assert m["title"] == "Paris"
        assert m["kind"] == "city"
        assert m["place_type"] == ""
        assert m["address"] == {"country": "FR", "region": "Île-de-France"}
        assert m["official_site"] == "https://www.paris.fr"
        assert content.lookup_ids == {IdType.WikiData: "Q90"}

    @use_local_response
    def test_theater_with_house_number(self):
        m = _content("https://www.openstreetmap.org/way/372860405").metadata
        assert m["place_type"] == "theater"
        assert m["address"]["street"] == "4 Kensington Gore"
        assert m["address"]["country"] == "GB"
        assert m["official_site"] == "http://www.royalalberthall.com/"

    @use_local_response
    def test_item(self):
        site = SiteManager.get_site_by_url(
            "https://www.openstreetmap.org/node/251373380"
        )
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        place = resource.item
        assert isinstance(place, Place)
        assert place.display_title == "Shakespeare and Company"
        assert place.kind == PlaceKind.VENUE
        assert place.place_type == PlaceType.BOOKSTORE
        assert place.opening_hours == "Mo-Sa 10:00-20:00; Su 12:00-19:00"
        assert isinstance(place.latitude, float)
        assert place.geo_uri == "geo:48.8525747,2.3471123"
        assert place.osm_url == "https://www.openstreetmap.org/node/251373380"
        assert place.has_osm_data
        assert place.display_address.startswith("37 Rue de la Bûcherie, Paris")
        assert place.within is None

    @use_local_response
    def test_venue_known_as_an_organization(self):
        # Wikidata may have made the same entity an organization before
        org = People.objects.create(
            metadata={"localized_name": [{"lang": "fr", "text": "Le Grand Rex"}]},
            people_type=PeopleType.ORGANIZATION,
        )
        org_resource = ExternalResource.objects.create(
            item=org,
            id_type=IdType.WikiData,
            id_value="Q1809902",
            url="https://www.wikidata.org/wiki/Q1809902",
        )
        site = SiteManager.get_site_by_url(
            "https://www.openstreetmap.org/node/690982176"
        )
        assert site is not None
        resource = site.get_resource_ready()
        assert resource is not None
        assert isinstance(resource.item, Place)
        org_resource.refresh_from_db()
        assert org_resource.item_id == org.pk
        org.refresh_from_db()
        assert not org.is_deleted and org.merged_to_item_id is None

    @use_local_response
    def test_unknown_element(self):
        site = SiteManager.get_site_by_url("https://www.openstreetmap.org/node/1")
        assert site is not None
        with pytest.raises(DownloadError):
            site.scrape()

    def test_nominatim_off(self, system_options):
        system_options.nominatim_url = ""
        site = SiteManager.get_site_by_url("https://www.openstreetmap.org/node/1")
        assert site is not None
        with pytest.raises(DownloadError, match="not configured"):
            site.scrape()


class TestOSMSearch:
    def _patch(self, monkeypatch, status: int = 200) -> list[str]:
        requests: list[str] = []

        async def get(self, url, **kwargs):
            requests.append(url)
            content = (
                (_TEST_DATA / get_mock_file(url)).read_bytes() if status == 200 else b""
            )
            return httpx.Response(
                status, request=httpx.Request("GET", url), content=content
            )

        monkeypatch.setattr(httpx.AsyncClient, "get", get)
        return requests

    def test_default_service(self):
        assert SiteConfig.system.photon_url == "https://photon.komoot.io"
        assert SiteConfig.system.nominatim_url == "https://nominatim.openstreetmap.org"

    def test_search(self, monkeypatch):
        requests = self._patch(monkeypatch)
        with translation.override("en"):
            results = asyncio.run(OpenStreetMap.search_task("Louvre", 1, "place", 5))
        assert requests == [
            "https://photon.komoot.io/api?q=Louvre&limit=5&lang=en"
            "&osm_tag=%21highway&osm_tag=%21railway&osm_tag=%21public_transport"
        ]
        assert len(results) == 5
        r = results[0]
        assert r.category == ItemCategory.Place
        assert r.source_site == SiteName.OpenStreetMap
        assert r.source_url == "https://www.openstreetmap.org/relation/7515426"
        assert r.display_title == "Louvre Museum"
        assert r.subtitle == "museum • Paris, Île-de-France, France"
        assert results[2].subtitle == "city • Île-de-France, France"

    def test_search_language(self, monkeypatch):
        requests = self._patch(monkeypatch, status=500)
        with translation.override("zh-hans"):
            asyncio.run(OpenStreetMap.search_task("Louvre", 1, "place", 5))
        assert "lang=" not in requests[0]

    def test_search_only_place_tab(self, monkeypatch, system_options):
        requests = self._patch(monkeypatch)
        assert asyncio.run(OpenStreetMap.search_task("Louvre", 1, "all", 5)) == []
        assert asyncio.run(OpenStreetMap.search_task("Louvre", 1, "book", 5)) == []
        assert asyncio.run(OpenStreetMap.search_task("Louvre", 2, "place", 5)) == []
        system_options.photon_url = ""
        assert asyncio.run(OpenStreetMap.search_task("Louvre", 1, "place", 5)) == []
        assert requests == []

    def test_search_cache_per_language(self, monkeypatch):
        calls: list[str] = []

        class Site:
            @classmethod
            async def search_task(cls, q, page, category, page_size):
                lang = translation.get_language() or ""
                calls.append(lang)
                url = f"https://www.openstreetmap.org/node/{len(calls)}"
                return [
                    ExternalSearchResultItem(
                        ItemCategory.Place,
                        SiteName.OpenStreetMap,
                        url,
                        lang,
                        "",
                        "",
                        "",
                    )
                ]

        monkeypatch.setattr(
            SiteManager, "get_sites_for_search", staticmethod(lambda: [Site])
        )
        monkeypatch.setattr(
            FediverseInstance, "search_tasks", staticmethod(lambda *a, **k: [])
        )
        q = f"q{uuid.uuid4().hex}"
        titles = []
        for lang in ("en", "fr", "en"):
            with translation.override(lang):
                titles.append(
                    [r.display_title for r in ExternalSources.search(q, 1, "place")]
                )
        assert titles == [["en"], ["fr"], ["en"]]
        assert calls == ["en", "fr"]

    def test_search_error(self, monkeypatch):
        requests = self._patch(monkeypatch, status=500)
        assert asyncio.run(OpenStreetMap.search_task("Louvre", 1, "place", 5)) == []
        assert len(requests) == 1


_VENUES = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [2.3376, 48.8606]},
            "properties": {
                "osm_type": "N",
                "osm_id": 123,
                "name": "Café Test",
                "osm_key": "amenity",
                "osm_value": "cafe",
            },
        },
        {
            "geometry": {"coordinates": [2.35, 48.85]},
            "properties": {
                "osm_type": "R",
                "osm_id": 7,
                "name": "Paris",
                "osm_key": "place",
                "osm_value": "city",
            },
        },
        {
            "geometry": {"coordinates": [2.3377, 48.8607]},
            "properties": {
                "osm_type": "N",
                "osm_id": 11,
                "name": "Gare Test",
                "osm_key": "railway",
                "osm_value": "station",
            },
        },
        {
            "geometry": {"coordinates": [2.3378, 48.8608]},
            "properties": {
                "osm_type": "N",
                "osm_id": 12,
                "name": "Arrêt Test",
                "osm_key": "highway",
                "osm_value": "bus_stop",
            },
        },
        {
            "geometry": {"coordinates": [2.3379, 48.8609]},
            "properties": {
                "osm_type": "W",
                "osm_id": 13,
                "name": "Rue Test",
                "osm_key": "highway",
                "osm_value": "residential",
            },
        },
        {
            "geometry": {"coordinates": [2.3]},
            "properties": {"osm_type": "N", "osm_id": 8, "name": "No point"},
        },
        {
            "geometry": {"coordinates": [2.3, 48.8]},
            "properties": {"osm_type": "X", "osm_id": 9, "name": "Bad type"},
        },
        {
            "geometry": {"coordinates": [2.3, 48.8]},
            "properties": {"osm_type": "N", "osm_id": 10},
        },
        "not a feature",
    ],
}


class TestPhotonVenueSearch:
    def _patch(self, monkeypatch, body, status: int = 200) -> list[str]:
        requests: list[str] = []

        def get(self, url, **kwargs):
            requests.append(url)
            return httpx.Response(status, request=httpx.Request("GET", url), json=body)

        monkeypatch.setattr(httpx.Client, "get", get)
        return requests

    def test_venue_search(self, monkeypatch):
        requests = self._patch(monkeypatch, _VENUES)
        with translation.override("en"):
            places = OpenStreetMap.venue_search("Café Test", 48.860649, 2.337644, 10)
        # the point goes out rounded to 2 decimals, with no language and
        # no kind left out
        assert requests == [
            "https://photon.komoot.io/api?q=Caf%C3%A9+Test&lat=48.86&lon=2.34&limit=10"
        ]
        assert "48.860" not in requests[0] and "2.337" not in requests[0]
        # stations and stops are places of a check-in, roads are not
        assert places == [
            PhotonPlace(
                "https://www.openstreetmap.org/node/123",
                "Café Test",
                48.8606,
                2.3376,
                PlaceKind.VENUE,
            ),
            PhotonPlace(
                "https://www.openstreetmap.org/relation/7",
                "Paris",
                48.85,
                2.35,
                PlaceKind.CITY,
            ),
            PhotonPlace(
                "https://www.openstreetmap.org/node/11",
                "Gare Test",
                48.8607,
                2.3377,
                PlaceKind.VENUE,
            ),
            PhotonPlace(
                "https://www.openstreetmap.org/node/12",
                "Arrêt Test",
                48.8608,
                2.3378,
                PlaceKind.VENUE,
            ),
        ]

    def test_venue_point_goes_out_to_3_decimals(self, monkeypatch):
        requests = self._patch(monkeypatch, _VENUES)
        OpenStreetMap.venue_search("Café Test", 48.860649, 2.337644, 10, 3)
        assert "lat=48.861&lon=2.338&" in requests[0]
        # never finer
        url = OpenStreetMap.venue_url("https://p.example", "x", 1.23456, 2.0, 5, 7)
        assert "lat=1.235&" in url

    def test_venue_search_sends_no_language(self, monkeypatch):
        requests = self._patch(monkeypatch, _VENUES)
        for lang in ("fr", "zh-hans"):
            with translation.override(lang):
                OpenStreetMap.venue_search("Café Test", 48.86, 2.33)
        assert all("lang=" not in r for r in requests)

    @pytest.mark.parametrize(
        "status,body",
        [(500, {}), (404, _VENUES), (200, {"features": "x"}), (200, [1])],
    )
    def test_venue_search_failure_raises(self, monkeypatch, status, body):
        self._patch(monkeypatch, body, status)
        with pytest.raises(Exception):
            OpenStreetMap.venue_search("Café Test", 48.86, 2.33)

    def test_venue_search_off(self, monkeypatch, system_options):
        requests = self._patch(monkeypatch, _VENUES)
        system_options.photon_url = ""
        with pytest.raises(ValueError):
            OpenStreetMap.venue_search("Café Test", 48.86, 2.33)
        assert requests == []

    def test_venue_search_breadcrumb_keeps_no_venue(self):
        url = OpenStreetMap.venue_url(
            "https://photon.komoot.io", "Secret Café", 48.8606, 2.3376, 10
        )
        query = url.split("?", 1)[1]
        crumb = before_breadcrumb(
            {"type": "http", "data": {"url": url, "http.query": query}}, {}
        )
        assert crumb["data"] == {
            "url": "https://photon.komoot.io/api",
            "http.query": "",
        }
