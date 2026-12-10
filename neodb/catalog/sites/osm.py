"""
OpenStreetMap

An element is fetched from Nominatim's lookup endpoint rather than the OSM
API: Nominatim gives a centre point for ways and relations too, the address
parts and the names per language in one request. Place search uses Photon.
Both base URLs are site settings; the public Nominatim instance allows one
request per second (https://operations.osmfoundation.org/policies/nominatim/)
and asks for an identifying User-Agent.

Requests carry no Accept-Language, so addresses come back in the local
language and do not depend on the language of the instance.

OSM data is licensed under the ODbL; a place page whose data came from here
shows the "© OpenStreetMap contributors" credit.

The place an element sits in (within) is not filled from here: Nominatim
returns the names of the enclosing areas, not their OSM ids.
"""

import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from django.conf import settings
from django.utils.translation import get_language

from catalog.common import *
from catalog.common.downloaders import DownloadError
from catalog.common.rate_limit import RateLimitedDownloader, RedisRateLimiter
from catalog.models import *
from catalog.models.place import coerce_coordinates
from catalog.search import ExternalSearchResultItem, record_search_failure
from common.models import SiteConfig
from common.models.lang import detect_language

from .wikidata import WIKIDATA_PREFERRED_LANGS

_logger = logging.getLogger(__name__)

OSM_URL = "https://www.openstreetmap.org/"
_ELEMENT_PREFIX = {"node": "N", "way": "W", "relation": "R"}
_PHOTON_ELEMENTS = {"N": "node", "W": "way", "R": "relation"}
# languages the public Photon instance accepts; any other value is a 400
_PHOTON_LANGUAGES = {"de", "en", "fr"}
# kinds of results that are not places a member would visit
_PHOTON_EXCLUDED_KEYS = ("highway", "railway", "public_transport")
# kinds of places near a point that a member would check in at; without
# them, the nearest results are artworks, tombs and plots of grass
_PHOTON_NEAR_KEYS = ("amenity", "tourism", "shop", "leisure")
_PHOTON_NEAR_EXCLUDED = ("tourism:artwork",)
# kilometres around the point that a lookup without text searches
_PHOTON_NEAR_RADIUS_KM = 1
# highway=* values that are stops, which a venue of a check-in may be
_VENUE_HIGHWAY_VALUES = frozenset({"bus_stop", "platform"})

nominatim_limiter = RedisRateLimiter(key="ratelimit:nominatim", rate=1.0)


def _headers() -> dict[str, str]:
    return {"User-Agent": settings.NEODB_USER_AGENT, "Accept": "application/json"}


def nominatim_url() -> str:
    return (SiteConfig.system.nominatim_url or "").rstrip("/")


def photon_url() -> str:
    return (SiteConfig.system.photon_url or "").rstrip("/")


# (OSM key, OSM value) -> place type; an unlisted venue becomes "other"
_PLACE_TYPES: dict[tuple[str, str], PlaceType] = {
    ("amenity", "cinema"): PlaceType.CINEMA,
    ("amenity", "theatre"): PlaceType.THEATER,
    ("amenity", "library"): PlaceType.LIBRARY,
    ("amenity", "music_venue"): PlaceType.MUSIC_VENUE,
    ("amenity", "conference_centre"): PlaceType.CONVENTION_CENTER,
    ("amenity", "exhibition_centre"): PlaceType.CONVENTION_CENTER,
    ("amenity", "cafe"): PlaceType.CAFE,
    ("amenity", "restaurant"): PlaceType.RESTAURANT,
    ("amenity", "bar"): PlaceType.BAR,
    ("amenity", "pub"): PlaceType.BAR,
    ("tourism", "museum"): PlaceType.MUSEUM,
    ("tourism", "gallery"): PlaceType.GALLERY,
    ("tourism", "attraction"): PlaceType.LANDMARK,
    ("shop", "books"): PlaceType.BOOKSTORE,
    ("leisure", "park"): PlaceType.PARK,
}

# place=* values of areas
_AREA_KINDS: dict[str, PlaceKind] = {
    "country": PlaceKind.COUNTRY,
    "state": PlaceKind.REGION,
    "region": PlaceKind.REGION,
    "province": PlaceKind.REGION,
    "county": PlaceKind.REGION,
    "city": PlaceKind.CITY,
    "town": PlaceKind.CITY,
    "village": PlaceKind.CITY,
    "municipality": PlaceKind.CITY,
    "borough": PlaceKind.DISTRICT,
    "suburb": PlaceKind.DISTRICT,
    "quarter": PlaceKind.DISTRICT,
    "neighbourhood": PlaceKind.DISTRICT,
    "city_district": PlaceKind.DISTRICT,
    "district": PlaceKind.DISTRICT,
}


def _kind_by_rank(place_rank: Any) -> PlaceKind:
    """Kind of an administrative boundary from its Nominatim place rank.

    The rank follows admin_level (2 is rank 4, 4 is 8, 8 is 16), which is
    steadier than addresstype: Paris is a suburb by addresstype.
    """
    try:
        rank = int(place_rank)
    except TypeError, ValueError:
        return PlaceKind.REGION
    if rank <= 4:
        return PlaceKind.COUNTRY
    if rank <= 12:
        return PlaceKind.REGION
    if rank <= 19:
        return PlaceKind.CITY
    return PlaceKind.DISTRICT


def classify(
    category: str, osm_type: str, place_rank: Any = None
) -> tuple[PlaceKind, PlaceType | None]:
    """Kind and type of an element from its main OSM key and value."""
    if category == "place" and osm_type in _AREA_KINDS:
        return _AREA_KINDS[osm_type], None
    if category == "boundary" and osm_type == "administrative":
        return _kind_by_rank(place_rank), None
    if category == "historic":
        return PlaceKind.VENUE, PlaceType.LANDMARK
    return PlaceKind.VENUE, _PLACE_TYPES.get((category, osm_type), PlaceType.OTHER)


def _first(d: dict, *keys: str) -> str | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def nominatim_address(address: dict, kind: PlaceKind) -> dict[str, str]:
    """Address parts above the place itself: an area's own name is not
    part of its address, so a city keeps only its region and country."""
    a = address if isinstance(address, dict) else {}
    result: dict[str, str] = {}
    country = a.get("country_code")
    if isinstance(country, str) and country:
        result["country"] = country.upper()
    if kind in (PlaceKind.COUNTRY, PlaceKind.REGION):
        return result
    region = _first(a, "state", "province", "region")
    if region:
        result["region"] = region
    if kind == PlaceKind.CITY:
        return result
    locality = _first(a, "city", "town", "village", "municipality", "hamlet")
    if locality:
        result["locality"] = locality
    if kind == PlaceKind.DISTRICT:
        return result
    postcode = _first(a, "postcode")
    if postcode:
        result["postal_code"] = postcode
    road = _first(a, "road", "pedestrian", "square")
    if road:
        number = _first(a, "house_number")
        result["street"] = f"{number} {road}" if number else road
    return result


def localized_names(name: str | None, namedetails: dict) -> list[dict[str, str]]:
    """The default name first, then names in the site's preferred languages."""
    names = namedetails if isinstance(namedetails, dict) else {}
    tagged = {
        key[5:].lower(): text.strip()
        for key, text in names.items()
        if key.startswith("name:") and isinstance(text, str) and text.strip()
    }
    by_lang = {
        lang: tagged[lang] for lang in WIKIDATA_PREFERRED_LANGS if lang in tagged
    }
    titles: list[dict[str, str]] = []
    default = (name or names.get("name") or "").strip()
    if default:
        lang = next(
            (lang for lang, text in by_lang.items() if text == default), None
        ) or detect_language(default)
        titles.append({"lang": lang, "text": default})
    for lang, text in by_lang.items():
        if {"lang": lang, "text": text} not in titles:
            titles.append({"lang": lang, "text": text})
    return titles


class NominatimDownloader(RateLimitedDownloader):
    def validate_response(self, response) -> int:
        r = super().validate_response(response)
        if r != RESPONSE_OK or response is None:
            return r
        try:
            data = response.json()
        except ValueError:
            return RESPONSE_INVALID_CONTENT
        # an unknown element is answered with an empty list, not a 404
        return (
            RESPONSE_OK if isinstance(data, list) and data else RESPONSE_INVALID_CONTENT
        )


@dataclass(frozen=True)
class PhotonPlace:
    """A place in the answer of a Photon search, with its point."""

    url: str
    name: str
    latitude: float
    longitude: float
    kind: PlaceKind


def _download_error(url: str, msg: str) -> DownloadError:
    downloader = BasicDownloader(url)
    downloader.response_type = RESPONSE_INVALID_CONTENT
    return DownloadError(downloader, msg)


@SiteManager.register
class OpenStreetMap(AbstractSite):
    SITE_NAME = SiteName.OpenStreetMap
    ID_TYPE = IdType.OpenStreetMap
    URL_PATTERNS = [
        r"^\w+://(?:www\.)?openstreetmap\.org/((?:node|way|relation)/\d+)(?:[/?#].*)?$",
        r"^\w+://places\.pub/((?:node|way|relation)/\d+)(?:[/?#].*)?$",
    ]
    # Wikidata keeps one property per element type (P11693 node, P10689 way,
    # P402 relation); catalog.sites.wikidata maps them to this id type
    WIKI_PROPERTY_ID = ""
    DEFAULT_MODEL = Place

    @classmethod
    def id_to_url(cls, id_value: str) -> str:
        return OSM_URL + id_value

    @classmethod
    def lookup_url(cls, base: str, id_value: str) -> str | None:
        element, _, number = id_value.partition("/")
        prefix = _ELEMENT_PREFIX.get(element)
        if not prefix or not number.isdigit():
            return None
        # a fixed parameter order keeps the URL, and so the test fixture name, stable
        params = {
            "osm_ids": f"{prefix}{number}",
            "format": "jsonv2",
            "addressdetails": 1,
            "extratags": 1,
            "namedetails": 1,
        }
        return f"{base}/lookup?{urlencode(params)}"

    def scrape(self) -> ResourceContent:
        base = nominatim_url()
        if not base:
            raise _download_error(self.url or "", "Nominatim URL is not configured")
        api_url = self.lookup_url(base, self.id_value or "")
        if not api_url:
            raise ParseError(self, "id")
        data = (
            NominatimDownloader(api_url, nominatim_limiter, headers=_headers())
            .download()
            .json()
        )
        return self.content_from_lookup(data[0])

    def content_from_lookup(self, r: dict) -> ResourceContent:
        names = r.get("namedetails") or {}
        title = (r.get("name") or names.get("name") or "").strip()
        if not title:
            raise ParseError(self, "name")
        kind, place_type = classify(
            r.get("category") or "", r.get("type") or "", r.get("place_rank")
        )
        extratags = r.get("extratags") or {}
        coordinates = coerce_coordinates(r.get("lat"), r.get("lon"))
        metadata: dict[str, Any] = {
            "title": title,
            "localized_title": localized_names(title, names),
            "kind": kind.value,
            "place_type": place_type.value if place_type else "",
            "latitude": coordinates[0] if coordinates else None,
            "longitude": coordinates[1] if coordinates else None,
            "address": nominatim_address(r.get("address") or {}, kind),
            "official_site": _first(extratags, "website", "contact:website", "url"),
            "opening_hours": _first(extratags, "opening_hours"),
        }
        content = ResourceContent(metadata=metadata)
        wikidata = extratags.get("wikidata")
        if isinstance(wikidata, str) and re.fullmatch(r"Q\d+", wikidata.strip()):
            content.lookup_ids[IdType.WikiData] = wikidata.strip()
        return content

    @classmethod
    def _search_result(cls, feature: dict) -> ExternalSearchResultItem | None:
        p = feature.get("properties") or {}
        element = _PHOTON_ELEMENTS.get(p.get("osm_type") or "")
        osm_id = p.get("osm_id")
        name = p.get("name")
        if not element or not isinstance(osm_id, int) or not name:
            return None
        kind, place_type = classify(p.get("osm_key") or "", p.get("osm_value") or "")
        label = (
            PlaceType(place_type).label
            if place_type and place_type != PlaceType.OTHER
            else PlaceKind(kind).label
        )
        where = ", ".join(
            v
            for v in [p.get("city"), p.get("state"), p.get("country")]
            if isinstance(v, str) and v and v != name
        )
        return ExternalSearchResultItem(
            ItemCategory.Place,
            SiteName.OpenStreetMap,
            cls.id_to_url(f"{element}/{osm_id}"),
            name,
            " • ".join(str(s) for s in [label, where] if s),
            "",
            "",
        )

    @classmethod
    def search_url(cls, base: str, q: str, page_size: int) -> str:
        lang = (get_language() or "").split("-")[0]
        params: list[tuple[str, str | int]] = [("q", q), ("limit", page_size)]
        if lang in _PHOTON_LANGUAGES:
            params.append(("lang", lang))
        params += [("osm_tag", f"!{k}") for k in _PHOTON_EXCLUDED_KEYS]
        return f"{base}/api?{urlencode(params)}"

    @classmethod
    def near_url(
        cls, base: str, latitude: float, longitude: float, q: str, size: int
    ) -> str:
        """A Photon lookup of places near a point, which goes out rounded to
        2 decimals (about 1 km): a search biased to it with text, else a
        reverse lookup around it."""
        point: list[tuple[str, str | int]] = [
            ("lat", f"{latitude:.2f}"),
            ("lon", f"{longitude:.2f}"),
        ]
        lang = (get_language() or "").split("-")[0]
        langs: list[tuple[str, str | int]] = (
            [("lang", lang)] if lang in _PHOTON_LANGUAGES else []
        )
        if q:
            params = [("q", q), *point, ("limit", size), *langs]
            params += [("osm_tag", f"!{k}") for k in _PHOTON_EXCLUDED_KEYS]
            return f"{base}/api?{urlencode(params)}"
        params = [*point, ("radius", _PHOTON_NEAR_RADIUS_KM), ("limit", size), *langs]
        params += [("osm_tag", k) for k in _PHOTON_NEAR_KEYS]
        params += [("osm_tag", f"!{k}") for k in _PHOTON_NEAR_EXCLUDED]
        return f"{base}/reverse?{urlencode(params)}"

    @classmethod
    def venue_url(
        cls,
        base: str,
        name: str,
        latitude: float,
        longitude: float,
        size: int,
        decimals: int = 2,
    ) -> str:
        """A Photon search for a venue by its name, biased to a point, which
        goes out rounded to ``decimals``: 2 (about 1 km) for where a member
        was, as for "Near me", 3 (about 100 m) for the point of a venue.

        No language goes with it, so names come back in their local script,
        and no kind is left out: an import of check-ins may match a station
        or a stop (venue_search).
        """
        decimals = 2 if decimals < 3 else 3
        params: list[tuple[str, str | int]] = [
            ("q", name),
            ("lat", f"{latitude:.{decimals}f}"),
            ("lon", f"{longitude:.{decimals}f}"),
            ("limit", size),
        ]
        return f"{base}/api?{urlencode(params)}"

    @classmethod
    def venue_search(
        cls,
        name: str,
        latitude: float,
        longitude: float,
        size: int = 10,
        decimals: int = 2,
    ) -> list[PhotonPlace]:
        """Places named like ``name`` near a point, from Photon, for an import
        of check-ins: stations and stops are among them, roads are not.

        Raises for a failed request or an answer that is not Photon's, so
        that a caller can tell a failure from no match. Nothing is logged
        here: the address holds the point.
        """
        base = photon_url()
        if not base:
            raise ValueError("Photon URL is not configured")
        with httpx.Client() as client:
            response = client.get(
                cls.venue_url(base, name, latitude, longitude, size, decimals),
                headers=_headers(),
                timeout=10,
            )
            response.raise_for_status()
            features = response.json().get("features")
        if not isinstance(features, list):
            raise ValueError("unexpected Photon answer")
        places: list[PhotonPlace] = []
        for feature in features:
            if not isinstance(feature, dict):
                continue
            p = feature.get("properties") or {}
            element = _PHOTON_ELEMENTS.get(p.get("osm_type") or "")
            osm_id = p.get("osm_id")
            title = p.get("name")
            point = (feature.get("geometry") or {}).get("coordinates")
            if (
                not element
                or not isinstance(osm_id, int)
                or not isinstance(title, str)
                or not title.strip()
                or not isinstance(point, list)
                or len(point) < 2
            ):
                continue
            # GeoJSON puts the longitude first
            coordinates = coerce_coordinates(point[1], point[0])
            if coordinates is None:
                continue
            osm_key, osm_value = p.get("osm_key") or "", p.get("osm_value") or ""
            if osm_key == "highway" and osm_value not in _VENUE_HIGHWAY_VALUES:
                continue
            kind, _type = classify(osm_key, osm_value)
            places.append(
                PhotonPlace(
                    url=cls.id_to_url(f"{element}/{osm_id}"),
                    name=title.strip(),
                    latitude=coordinates[0],
                    longitude=coordinates[1],
                    kind=kind,
                )
            )
        return places

    @classmethod
    async def near_task(
        cls, latitude: float, longitude: float, q: str, size: int
    ) -> list[ExternalSearchResultItem]:
        base = photon_url()
        if not base:
            return []
        results: list[ExternalSearchResultItem] = []
        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(
                    cls.near_url(base, latitude, longitude, q, size),
                    headers=_headers(),
                    timeout=3,
                )
                response.raise_for_status()
                for feature in response.json().get("features") or []:
                    item = cls._search_result(feature)
                    if item:
                        results.append(item)
            # neither the URL nor the error goes to the log: both hold the
            # position
            except httpx.TimeoutException:
                _logger.warning("Photon nearby lookup timeout")
                record_search_failure(cls.SITE_NAME.value, "timeout")
            except Exception as e:
                _logger.warning(f"Photon nearby lookup error: {type(e).__name__}")
                record_search_failure(cls.SITE_NAME.value, "error")
        return results

    @classmethod
    async def search_task(
        cls, q: str, page: int, category: str, page_size: int
    ) -> list[ExternalSearchResultItem]:
        # only the place tab: an "all" search would send every book or film
        # query to a shared free service. Photon has no offset, so one page.
        base = photon_url()
        if category != "place" or page > 1 or not base:
            return []
        results: list[ExternalSearchResultItem] = []
        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(
                    cls.search_url(base, q, page_size), headers=_headers(), timeout=3
                )
                response.raise_for_status()
                for feature in response.json().get("features") or []:
                    item = cls._search_result(feature)
                    if item:
                        results.append(item)
            except httpx.TimeoutException:
                _logger.warning("Photon search timeout", extra={"query": q})
                record_search_failure(cls.SITE_NAME.value, "timeout")
            except httpx.HTTPError as e:
                _logger.warning(
                    "Photon search error", extra={"query": q, "exception": e}
                )
                record_search_failure(cls.SITE_NAME.value, "error")
            except Exception as e:
                _logger.error("Photon search error", extra={"query": q, "exception": e})
                record_search_failure(cls.SITE_NAME.value, "error")
        return results
