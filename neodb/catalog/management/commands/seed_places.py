"""Fetch well known places from Wikidata, so that on a new instance a first
search for "Louvre" or "Tokyo" finds something. Every other place arrives
when a member picks it from the OpenStreetMap search.

Tiers, fetched in this order:

- countries: the sovereign states, from one Wikidata Query Service query
- cities: cities with a population at or above a minimum, the largest first,
  from one query
- curated: the fixed list below of world cities and cultural venues; it
  needs no query
- venues: museums, theatres, cinemas, concert halls, libraries, bookshops and
  convention centres with coordinates and a minimum number of sitelinks, the
  most linked first, from one query a class, as one query of all of them
  runs out of time

Each entity goes through the Wikidata site as a URL a member pastes does, so
its item, names, cover, coordinates and the join with an OpenStreetMap place
of the same QID come out the same; a place with an OpenStreetMap id has that
element fetched on the crawl queue. The site makes a Place only of an entity
whose direct "instance of" (P31) is a class of WikiData.PLACE_CLASSES and
none of another model, so the queries select those direct classes, not their
subclasses, and leave out the other models.

An entity whose Wikidata resource is already linked to an item is skipped
without a request, so a run can be repeated, and picks up where a failed or
stopped one ended. A place from OpenStreetMap that holds the QID only as a
lookup id is fetched once and joined to it.

A place with no "within" is put in the first of these that is a place in the
catalog already, of a broader kind (country, region, city, district, venue,
broadest first): the city the curated list names, then its direct P131
(located in) values, then its P17 (country). The P131 and P17 values of the
entity are kept in the metadata of its resource, so a later run that lists
the place again links it with no request, whatever the order of the runs; a
place fetched before they were kept gets only the city of the curated list.
Nothing is fetched to link. A "within" is changed only for a place inside
it that comes earlier among these, as a city for the country the venue is
in; one set to anything else, by an editor for one, is kept.

Politeness, after the User-Agent policy
(https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy),
https://wikitech.wikimedia.org/wiki/Robot_policy,
https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits and the query
limits of https://www.mediawiki.org/wiki/Wikidata_Query_Service/User_Manual:

- every request names the site in its User-Agent (NEODB_USER_AGENT), as a
  bulk job must, in place of the browser string of the downloader
- one query at a time, a minute after the previous one ended, given up after
  60 seconds; a refused query (429, 403, 503) is asked again once when it
  asks for a pause of at most 2 minutes, else no more queries go out in the
  run
- one request at a time to Wikidata and Commons, entity or picture, at most
  one a second, with no browser headers; after a 429 (or a 403 or 503 for a
  picture) the run waits a minute, halves its pace and tries once more, and
  stops if it is refused again
- the run stops after 10 places in a row have failed, and downloads no more
  pictures after 5 pictures in a row have failed
- an entity with no direct place class is not a place: its classes are not
  walked up, which would take more requests

A picture that could not be downloaded is counted in the summary, and a run
again adds it; a place with its cover, or with no picture on Wikidata, gets
no request.
"""

import contextvars
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, NamedTuple, TypeVar

import httpx
from auditlog.context import set_actor
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.management.base import CommandParser
from django.db import transaction

from catalog.common.downloaders import (
    RESPONSE_QUOTA_EXCEEDED,
    BasicImageDownloader,
    DownloadError,
    get_mock_mode,
)
from catalog.models import ExternalResource, IdType, Item, Place, PlaceKind
from catalog.models.place import place_from_ref
from catalog.sites.wikidata import WikiData, WikidataTypes
from common.management.base import CommandError, QueueWaitMixin, SiteCommand
from common.models.misc import is_missing_cover
from common.validators import is_valid_url

logger = logging.getLogger(__name__)

SPARQL_URL = "https://query.wikidata.org/sparql"
SPARQL_TIMEOUT = 60
# a row is a few hundred bytes; 5000 of them fit well within this
SPARQL_MAX_BYTES = 16 * 1024 * 1024
# tests answer queries through a mock transport
_transport: httpx.BaseTransport | None = None
# seconds between the starts of two requests to Wikidata or Commons; a 429
# doubles it. With a User-Agent that names the site, Wikimedia allows 200 API
# requests a minute; it allows a client it cannot identify 10.
ENTITY_INTERVAL = 1.0
MAX_ENTITY_INTERVAL = 30.0
# the API limits are counted per minute
RATE_LIMITED_WAIT = 60.0
# a pause asked by the Query Service that a run waits out, at most
MAX_QUERY_RETRY_AFTER = 120
# failed places in a row that end the run: the service is down or refuses
MAX_FAILURES_IN_A_ROW = 10
# failed pictures in a row after which a run downloads no more
MAX_PICTURE_FAILURES_IN_A_ROW = 5
# key of the resource metadata that keeps the P131, then P17, QIDs
LOCATED_IN = "located_in"
# seconds from the end of a query to the start of the next: the Query Service
# gives a client 60 seconds of processing time a minute, and in an outage one
# query a minute
QUERY_INTERVAL = 60.0

TIERS = ["countries", "cities", "curated", "venues"]
DEFAULT_LIMITS = {"countries": 250, "cities": 300, "venues": 500}
# whatever --limit says
HARD_CAPS = {"countries": 250, "cities": 2000, "venues": 5000}

# Each QID was checked on Wikidata for its label, coordinates and a direct
# class of WikiData.PLACE_CLASSES with none of another model. Famous
# bookshops are mostly typed "book vendor" (Q200764), which is not a place
# class, so one is here. Buenos Aires and Carnegie Hall have no place class.
CURATED_CITIES: list[tuple[str, str]] = [
    ("Tokyo", "Q1490"),
    ("Seoul", "Q8684"),
    ("Beijing", "Q956"),
    ("Shanghai", "Q8686"),
    ("Taipei", "Q1867"),
    ("Mumbai", "Q1156"),
    ("Istanbul", "Q406"),
    ("London", "Q84"),
    ("Paris", "Q90"),
    ("Berlin", "Q64"),
    ("New York City", "Q60"),
    ("Mexico City", "Q1489"),
    ("São Paulo", "Q174"),
    ("Cairo", "Q85"),
    ("Lagos", "Q8673"),
    ("Sydney", "Q3130"),
]

_CITY = dict(CURATED_CITIES)

# The third value is the city of the venue when that city is in the list, so a
# run puts the venue in it. Each was checked on Wikidata: the venue's P131
# chain reaches the city, or, for the London venues (whose chain ends in
# Greater London), the Sydney Opera House and COEX, its location, borough,
# description and coordinates place it there.
CURATED_VENUES: list[tuple[str, str, str | None]] = [
    # museums
    ("Louvre Museum", "Q19675", _CITY["Paris"]),
    ("Museum of Modern Art", "Q188740", _CITY["New York City"]),
    ("Tate Modern", "Q193375", _CITY["London"]),
    ("Museo del Prado", "Q160112", None),
    ("Uffizi Gallery", "Q51252", None),
    ("Rijksmuseum", "Q190804", None),
    ("The Palace Museum", "Q2047427", _CITY["Beijing"]),
    ("National Palace Museum", "Q540668", _CITY["Taipei"]),
    ("Tokyo National Museum", "Q653433", _CITY["Tokyo"]),
    ("M+", "Q10851500", None),
    ("São Paulo Museum of Art", "Q82941", _CITY["São Paulo"]),
    ("National Museum of Anthropology", "Q524249", _CITY["Mexico City"]),
    ("Egyptian Museum", "Q201219", _CITY["Cairo"]),
    ("Zeitz Museum of Contemporary Art Africa", "Q28003638", None),
    # theatres and opera houses
    ("Sydney Opera House", "Q45178", _CITY["Sydney"]),
    ("Palais Garnier", "Q187840", _CITY["Paris"]),
    ("La Scala", "Q5471", None),
    ("Royal Opera House", "Q55018", _CITY["London"]),
    ("Vienna State Opera", "Q209937", None),
    ("Teatro Colón", "Q827401", None),
    ("Shakespeare's Globe", "Q7725501", _CITY["London"]),
    ("La MaMa Experimental Theatre Club", "Q118287657", _CITY["New York City"]),
    ("National Centre for the Performing Arts", "Q860188", _CITY["Beijing"]),
    ("Esplanade Theatres on the Bay", "Q559113", None),
    ("Sejong Center", "Q496974", _CITY["Seoul"]),
    # concert halls
    ("Royal Albert Hall", "Q193639", _CITY["London"]),
    ("Walt Disney Concert Hall", "Q474326", None),
    ("Elbphilharmonie", "Q673223", None),
    ("Musikverein", "Q686720", None),
    ("Suntory Hall", "Q948552", _CITY["Tokyo"]),
    ("Sala São Paulo", "Q3243994", _CITY["São Paulo"]),
    # cinemas
    ("Le Grand Rex", "Q1809902", _CITY["Paris"]),
    ("Grauman's Chinese Theatre", "Q1122565", None),
    ("Castro Theatre", "Q2941518", None),
    ("Raj Mandir Cinema", "Q7285323", None),
    ("BFI Southbank", "Q683076", _CITY["London"]),
    # libraries
    ("Library of Congress", "Q131454", None),
    ("British Library", "Q23308", _CITY["London"]),
    ("National Library of China", "Q732353", _CITY["Beijing"]),
    ("Bibliotheca Alexandrina", "Q501851", None),
    ("Tianjin Binhai Library", "Q47088811", None),
    ("Vasconcelos Library", "Q6294156", _CITY["Mexico City"]),
    # bookshops
    ("Libreria Acqua Alta", "Q139964350", None),
    # convention centres
    ("Jacob K. Javits Convention Center", "Q564793", _CITY["New York City"]),
    ("Tokyo Big Sight", "Q1359125", _CITY["Tokyo"]),
    ("ExCeL London", "Q826480", _CITY["London"]),
    ("COEX Convention & Exhibition Center", "Q485389", _CITY["Seoul"]),
]

CURATED: list[tuple[str, str]] = CURATED_CITIES + [
    (name, qid) for name, qid, _city in CURATED_VENUES
]
# QID of a curated place: QID of the curated place it is in
CURATED_WITHIN: dict[str, str] = {
    qid: city for _name, qid, city in CURATED_VENUES if city
}

_QID_URI = re.compile(r"^https?://www\.wikidata\.org/entity/(Q[1-9]\d*)$")


class SeedEntry(NamedTuple):
    qid: str
    label: str
    # population or sitelinks, by which the query ranks it
    rank: float = 0
    # QID of the place it is in, as the curated list names it
    within: str | None = None


class SparqlError(Exception):
    def __init__(
        self,
        message: str,
        timed_out: bool = False,
        refused: bool = False,
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.timed_out = timed_out
        # the service asked for no more queries for a while
        self.refused = refused
        # the seconds it asked for, when it gave them as a number
        self.retry_after = retry_after


def _values(classes: Iterable[str]) -> str:
    return " ".join(f"wd:{c}" for c in classes)


def _classes_of(kind: PlaceKind) -> list[str]:
    return [c for c, (k, _type) in WikiData.PLACE_CLASSES.items() if k == kind]


def _excluded_classes(kind: PlaceKind) -> list[str]:
    """Direct classes that would make an entity of a class of ``kind``
    something else: the classes of other models, and the place classes of
    other kinds that come before it, as the first place class wins."""
    earlier: list[str] = []
    for c, (k, _type) in WikiData.PLACE_CLASSES.items():
        if k == kind:
            break
        earlier.append(c)
    return list(WikiData.TYPE_TO_MODEL_MAP) + earlier


def _common_filters(kind: PlaceKind) -> str:
    # P576: dissolved, abolished or demolished
    return f"""
  FILTER NOT EXISTS {{ ?item wdt:P576 [] }}
  FILTER NOT EXISTS {{
    ?item wdt:P31 ?other .
    VALUES ?other {{ {_values(_excluded_classes(kind))} }}
  }}
  OPTIONAL {{ ?item rdfs:label ?label . FILTER(LANG(?label) = "en") }}"""


def countries_query(limit: int) -> str:
    limit = max(1, min(limit, HARD_CAPS["countries"]))
    return f"""SELECT ?item ?label ?rank WHERE {{
  ?item wdt:P31 wd:{WikidataTypes.SOVEREIGN_STATE} ;
        wikibase:sitelinks ?rank .{_common_filters(PlaceKind.COUNTRY)}
}}
ORDER BY DESC(?rank)
LIMIT {limit}"""


def cities_query(min_population: int, limit: int) -> str:
    limit = max(1, min(limit, HARD_CAPS["cities"]))
    return f"""SELECT ?item ?label (MAX(?population) AS ?rank) WHERE {{
  VALUES ?class {{ {_values(_classes_of(PlaceKind.CITY))} }}
  ?item wdt:P31 ?class ;
        wdt:P1082 ?population .
  FILTER(?population >= {max(0, min_population)}){_common_filters(PlaceKind.CITY)}
}}
GROUP BY ?item ?label
ORDER BY DESC(?rank)
LIMIT {limit}"""


def venue_classes() -> list[str]:
    return _classes_of(PlaceKind.VENUE)


def venues_query(class_id: str, min_sitelinks: int, limit: int) -> str:
    limit = max(1, min(limit, HARD_CAPS["venues"]))
    # an entity with two coordinates is one row
    return f"""SELECT DISTINCT ?item ?label ?rank WHERE {{
  ?item wdt:P31 wd:{class_id} ;
        wdt:P625 [] ;
        wikibase:sitelinks ?rank .
  FILTER(?rank >= {max(0, min_sitelinks)}){_common_filters(PlaceKind.VENUE)}
}}
ORDER BY DESC(?rank)
LIMIT {limit}"""


def parse_bindings(data: Any, cap: int) -> list[SeedEntry]:
    """The entities of a SPARQL JSON answer, in its order, each once, at most
    ``cap``; a row that does not name an entity is skipped."""
    bindings = (
        (data.get("results") or {}).get("bindings") if isinstance(data, dict) else None
    )
    if not isinstance(bindings, list):
        raise SparqlError("the answer holds no results")
    entries: list[SeedEntry] = []
    seen: set[str] = set()
    for row in bindings:
        if len(entries) >= cap:
            break
        if not isinstance(row, dict):
            continue
        item = row.get("item")
        uri = item.get("value") if isinstance(item, dict) else None
        m = _QID_URI.match(uri) if isinstance(uri, str) else None
        if not m or m[1] in seen:
            continue
        label = row.get("label")
        text = label.get("value") if isinstance(label, dict) else None
        rank = row.get("rank")
        value = rank.get("value") if isinstance(rank, dict) else None
        try:
            weight = float(value) if isinstance(value, (str, int, float)) else 0.0
        except ValueError:
            weight = 0.0
        seen.add(m[1])
        entries.append(
            SeedEntry(
                m[1],
                text.strip() if isinstance(text, str) and text.strip() else m[1],
                weight,
            )
        )
    return entries


def run_query(query: str, cap: int) -> list[SeedEntry]:
    """Send one query to the Wikidata Query Service; raise SparqlError with
    a reason an admin can act on when it fails."""
    headers = {
        "User-Agent": settings.NEODB_USER_AGENT,
        "Accept": "application/sparql-results+json",
    }
    timed_out = SparqlError(f"no answer within {SPARQL_TIMEOUT} seconds", True)
    # the timeout of httpx bounds each read, not the answer, so the deadline is
    # checked as the answer arrives; a read that stalls can add one timeout
    deadline = _now() + SPARQL_TIMEOUT
    body = bytearray()
    try:
        with httpx.Client(transport=_transport) as client:
            with client.stream(
                "GET",
                SPARQL_URL,
                params={"query": query},
                headers=headers,
                timeout=SPARQL_TIMEOUT,
            ) as response:
                for chunk in response.iter_bytes():
                    body += chunk
                    if _now() > deadline:
                        raise timed_out
                    if len(body) > SPARQL_MAX_BYTES:
                        raise SparqlError("the answer is too large")
    except httpx.TimeoutException:
        raise timed_out
    except httpx.HTTPError as e:
        raise SparqlError(f"the request failed: {type(e).__name__}")
    status = response.status_code
    if status in (403, 429, 503):
        header = (response.headers.get("Retry-After") or "").strip()
        retry_after = int(header) if header.isdecimal() else None
        reason = {
            403: "the service refused the request (HTTP 403)",
            429: "too many requests (HTTP 429)",
            503: "the service is unavailable (HTTP 503)",
        }[status]
        if retry_after is not None:
            reason += f", try again in {retry_after} seconds"
        raise SparqlError(reason, refused=True, retry_after=retry_after)
    on_server = SparqlError("the query ran out of time on the server", True)
    if status != 200:
        if b"TimeoutException" in body:
            raise on_server
        raise SparqlError(f"HTTP {status}")
    try:
        data = json.loads(body)
    except ValueError:
        # an answer cut off by the deadline of the server ends in its error
        if b"TimeoutException" in body:
            raise on_server
        raise SparqlError("the answer is not JSON")
    return parse_bindings(data, cap)


class Present(NamedTuple):
    # the picture Wikidata gives, and whether the place lacks a cover
    cover_image_url: str | None
    missing_cover: bool
    # the P131, then P17, QIDs kept when it was fetched
    located_in: list[str]


def present_entities(qids: Iterable[str]) -> dict[str, Present]:
    """The QIDs whose Wikidata resource is linked to an item already."""
    qids = list(qids)
    found: dict[str, Present] = {}
    for start in range(0, len(qids), 1000):
        rows = ExternalResource.objects.filter(
            id_type=IdType.WikiData,
            id_value__in=qids[start : start + 1000],
            item__isnull=False,
        ).values_list(
            "id_value",
            "metadata__cover_image_url",
            "item__cover",
            f"metadata__{LOCATED_IN}",
        )
        for qid, url, cover, located_in in rows:
            found[qid] = Present(
                url if isinstance(url, str) and url else None,
                is_missing_cover(cover),
                _qids(located_in),
            )
    return found


_QID = re.compile(r"Q[1-9]\d*")
# the broadest kind first
_KIND_ORDER: dict[str | None, int] = {kind.value: n for n, kind in enumerate(PlaceKind)}


def _qids(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [q for q in values if isinstance(q, str) and _QID.fullmatch(q)]


class _SeedSite(WikiData):
    """The Wikidata site, keeping the claims of the entity it scrapes, so
    that the run reads where the place is without another request."""

    statements: dict[str, list] | None = None

    def _fetch_entity_by_id(self, entity_id: str) -> dict:
        data = super()._fetch_entity_by_id(entity_id)
        if entity_id == self.id_value and isinstance(data, dict):
            self.statements = self._normalize_entity(data)["statements"]
        return data

    def located_in(self) -> list[str]:
        """QIDs of the direct P131 values, then of the P17 values."""
        statements = self.statements or {}
        return _qids([q for prop in ("P131", "P17") for q in statements.get(prop, [])])

    def _walk_ancestor_types(
        self, instance_of: list[str], subclass_of: list[str]
    ) -> type[Item] | None:
        # a place has a direct place class; the walk would fetch more classes
        raise NotAPlace("not a place: no direct class of a place or another model")


def _broader(parent: Place, place: Place) -> bool:
    parent_rank = _KIND_ORDER.get(parent.kind)
    rank = _KIND_ORDER.get(place.kind)
    return parent_rank is not None and rank is not None and parent_rank < rank


def _place_of(qid: str) -> Place | None:
    return place_from_ref({"external_resources": [{"url": WikiData.id_to_url(qid)}]})


def put_within(place: Place, candidates: Iterable[str]) -> Place | None:
    """Put a place in the first candidate QID that is a place in the catalog
    of a broader kind; that place, or None when nothing changed. Nothing is
    fetched. A "within" set already changes only to a candidate inside it
    that comes before it, as a city for the country it is in; one set to a
    place that is no candidate, by an editor for one, is kept."""
    found = [p for p in map(_place_of, dict.fromkeys(candidates)) if p is not None]
    named = {p.pk for p in found}
    options = [p for p in found if p.pk != place.pk and _broader(p, place)]
    if not options:
        return None
    with transaction.atomic():
        # the row as it is now: an editor may have set a within since
        row = Place.objects.select_for_update().filter(pk=place.pk).first()
        if row is None:
            return None
        current = row.live_within if row.within_id is not None else None
        if row.within_id is not None and (current is None or current.pk not in named):
            return None
        for parent in options:
            if current is not None:
                if parent.pk == current.pk:
                    return None
                if current.pk not in {a.pk for a in parent.ancestors}:
                    continue
            row.within = parent
            try:
                # the check the edit form makes, a cycle included
                row.clean()
            except ValidationError:
                row.within = current
                continue
            # only the link: a crawl job may be merging into the place now
            row.save(update_fields=["within"])
            place.within = parent
            return parent
    return None


ENTITY_ACCEPT = "application/json"
PICTURE_ACCEPT = "image/*"


def _headers(accept: str) -> dict[str, str]:
    """Headers of a request of the run: the site in the User-Agent, and
    none of the browser headers of the downloader."""
    return {
        "User-Agent": settings.NEODB_USER_AGENT,
        "Accept": accept,
        "Accept-Encoding": "gzip, deflate",
    }


class _PictureDownloader(BasicImageDownloader):
    """Tells a refusal (429, 403, 503) apart from a picture that cannot be
    had; the image downloader counts all of them as failed downloads."""

    # the parent is inferred to return only the codes it names
    def validate_response(self, response: Any) -> int:  # pyrefly: ignore[bad-override]
        # a requests.Response of an error status is falsy, so no truth test
        if response is not None and response.status_code in (403, 429, 503):
            return RESPONSE_QUOTA_EXCEEDED
        return super().validate_response(response)


def download_picture(url: str) -> tuple[bytes, str] | None:
    """The picture at ``url`` and its extension, None when it cannot be had;
    a refusal raises DownloadError."""
    if not get_mock_mode() and not is_valid_url(url):
        return None
    downloader = _PictureDownloader(url)
    downloader.headers = _headers(PICTURE_ACCEPT)
    try:
        content = downloader.download().content
    except DownloadError as e:
        if e.response_type == RESPONSE_QUOTA_EXCEEDED:
            raise
        logger.warning("unable to download a picture", extra={"url": url})
        return None
    if not content or not downloader.extention:
        return None
    return content, downloader.extention


def _now() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


@dataclass
class Tally:
    fetched: int = 0
    present: int = 0
    # in a tier before this one in the same run: fetched, listed or failed
    earlier: int = 0
    covers_added: int = 0
    # put in the place they are in
    linked: int = 0
    failed: list[str] = field(default_factory=list)
    no_cover: list[str] = field(default_factory=list)
    error: str = ""


class Stop(Exception):
    """Ends the run; its message says why."""


class NotAPlace(Exception):
    pass


T = TypeVar("T")


_SKIPPED = "pictures were skipped in this run; a run again adds it"


def _needs_cover(item: Item | None) -> bool:
    """A live item with no cover; a deleted or merged one gets none."""
    return (
        item is not None
        and not item.is_deleted
        and item.merged_to_item_id is None
        and not item.has_cover()
    )


def _reason(qid: str, e: Exception) -> str:
    """What an admin reads for a failed place; the unexpected is logged."""
    if isinstance(e, NotAPlace):
        return str(e)
    if isinstance(e, DownloadError):
        # an expected third-party failure, so a warning
        logger.warning(f"unable to fetch {qid}", extra={"exception": e})
        return "download failed"
    logger.error(f"error fetching {qid}", extra={"exception": e})
    return str(e) or type(e).__name__


class Command(QueueWaitMixin, SiteCommand):
    help = "Fetch well known places from Wikidata, in tiers"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--tier",
            action="append",
            choices=TIERS,
            help="fetch this tier; repeat for several (default: curated)",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help=(
                "at most this many entities a tier (default: all curated ones, "
                "250 countries, 300 cities, 500 venues; at most 250, 2000 and "
                "5000)"
            ),
        )
        parser.add_argument(
            "--city-population",
            type=int,
            default=1_000_000,
            help="smallest population of a city in the cities tier (default: 1000000)",
        )
        parser.add_argument(
            "--venue-sitelinks",
            type=int,
            default=40,
            help="fewest sitelinks of a venue in the venues tier (default: 40)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help=(
                "list the entities that would be fetched and fetch none; the "
                "countries, cities and venues tiers still send their queries"
            ),
        )
        self.add_wait_arguments(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        # a place added here names no member as its editor
        contextvars.copy_context().run(self._handle_without_actor, options)

    def _handle_without_actor(self, options: dict[str, Any]) -> None:
        with set_actor(None):
            self._run(options)

    def _run(self, options: dict[str, Any]) -> None:
        limit: int | None = options["limit"]
        if limit is not None and limit < 1:
            raise CommandError("--limit must be at least 1")
        if options["city_population"] < 0 or options["venue_sitelinks"] < 0:
            raise CommandError(
                "--city-population and --venue-sitelinks cannot be negative"
            )
        chosen = set(options["tier"] or ["curated"])
        self.dry_run: bool = options["dry_run"]
        self.interval = ENTITY_INTERVAL
        self.next_request = 0.0
        self.last_query: float | None = None
        self.failures_in_a_row = 0
        self.picture_failures_in_a_row = 0
        self.pictures_off = False
        # the QIDs this run fetched, listed, gave a cover or failed on
        self.seen: set[str] = set()
        tallies: dict[str, Tally] = {}
        # why the run stopped, and the refusal of the Query Service
        stopped: str | None = None
        refused: str | None = None
        for tier in TIERS:
            if tier not in chosen:
                continue
            tally = tallies[tier] = Tally()
            self.stdout.write(self.style.MIGRATE_HEADING(tier))
            if refused is not None and tier != "curated":
                tally.error = "no query sent, as the Query Service refused one"
                self.stdout.write(self.style.ERROR(f"  {tally.error}"))
                continue
            try:
                entries = self._entries(tier, limit, options, tally)
            except SparqlError as e:
                tally.error = f"query failed: {e}"
                self.stdout.write(self.style.ERROR(f"  {tally.error}"))
                if e.refused:
                    refused = str(e)
                continue
            try:
                self._seed(entries, tally)
            except Stop as e:
                stopped = tally.error = str(e)
                self.stdout.write(self.style.ERROR(f"  {tally.error}"))
                break
        self._summary(tallies)
        if refused is not None:
            self.stdout.write(
                self.style.WARNING(
                    f"The Query Service refused a query: {refused}. Wait the "
                    "time it asks, or an hour when it gives none, and run the "
                    "command again; it skips what is fetched."
                )
            )
        if stopped is not None:
            self.stdout.write(
                self.style.WARNING(
                    "Run the command again later; it skips what is fetched."
                )
            )
        if self.pictures_off:
            self.stdout.write(
                self.style.WARNING(
                    f"Pictures were skipped after {MAX_PICTURE_FAILURES_IN_A_ROW} "
                    "failed in a row; run the command again later to add the covers."
                )
            )
        if options["wait"] and not self.dry_run:
            self._wait(options["wait_timeout"])
        self.stdout.write(self.style.SUCCESS("Done."))

    def _entries(
        self, tier: str, limit: int | None, options: dict[str, Any], tally: Tally
    ) -> list[SeedEntry]:
        if tier == "curated":
            entries = [
                SeedEntry(qid, name, 0, CURATED_WITHIN.get(qid))
                for name, qid in CURATED
            ]
            return entries[:limit] if limit else entries
        cap = min(limit or DEFAULT_LIMITS[tier], HARD_CAPS[tier])
        if tier == "countries":
            return self._query(countries_query(cap), cap)
        if tier == "cities":
            return self._query(cities_query(options["city_population"], cap), cap)
        sitelinks = options["venue_sitelinks"]
        by_qid: dict[str, SeedEntry] = {}
        failed: list[str] = []
        for class_id in venue_classes():
            try:
                entries = self._query(venues_query(class_id, sitelinks, cap), cap)
            except SparqlError as e:
                if e.refused:
                    raise
                # the other classes still count; a run again asks this one again
                failed.append(class_id)
                self.stdout.write(
                    self.style.ERROR(f"  query of class {class_id} failed: {e}")
                )
                continue
            for entry in entries:
                by_qid.setdefault(entry.qid, entry)
        if failed:
            tally.error = f"query failed for class {', '.join(failed)}"
        return sorted(by_qid.values(), key=lambda e: -e.rank)[:cap]

    def _query(self, query: str, cap: int) -> list[SeedEntry]:
        """Run a query a minute after the previous one ended: a query that
        ran for a minute has used the processing time of that minute. A
        refusal that asks for a short pause is waited out and asked again
        once."""
        for attempt in (1, 2):
            if self.last_query is not None:
                wait = self.last_query + QUERY_INTERVAL - _now()
                if wait > 0:
                    _sleep(wait)
            start = _now()
            try:
                entries = run_query(query, cap)
            except SparqlError as e:
                retry = e.retry_after
                if (
                    attempt == 2
                    or not e.refused
                    or retry is None
                    or retry > MAX_QUERY_RETRY_AFTER
                ):
                    raise
                self.stdout.write(
                    self.style.WARNING(
                        f"  the Query Service asked to wait {retry}s; asking again once"
                    )
                )
                _sleep(retry)
                continue
            finally:
                self.last_query = _now()
            self.stdout.write(
                f"  query: {len(entries)} entities in {self.last_query - start:.1f}s"
            )
            return entries
        raise AssertionError("unreachable")

    def _seed(self, entries: list[SeedEntry], tally: Tally) -> None:
        present = present_entities(e.qid for e in entries)
        for entry in entries:
            qid = entry.qid
            if qid in self.seen:
                tally.earlier += 1
                continue
            known = present.get(qid)
            if known is not None:
                tally.present += 1
                if known.missing_cover and known.cover_image_url:
                    # a picture an earlier run could not download
                    self._add_cover(entry, tally)
                candidates = [entry.within] if entry.within else []
                candidates += known.located_in
                if candidates and not self.dry_run:
                    place = _place_of(qid)
                    if place is not None:
                        self._link(place, candidates, tally)
                continue
            self.seen.add(qid)
            if self.dry_run:
                tally.fetched += 1
                self.stdout.write(f"  would fetch {qid} {entry.label}")
                continue
            result = self._step(entry, tally, lambda: self._fetch(qid))
            if result is None:
                continue
            tally.fetched += 1
            place, located_in, no_cover = result
            self.stdout.write(f"  {place.display_title}")
            if no_cover:
                tally.no_cover.append(f"{qid} {entry.label}: {no_cover}")
            candidates = [entry.within] if entry.within else []
            self._link(place, candidates + located_in, tally)

    def _link(self, place: Place, candidates: list[str], tally: Tally) -> None:
        parent = put_within(place, candidates)
        if parent is not None:
            tally.linked += 1
            self.stdout.write(
                f"  {place.display_title} is now in {parent.display_title}"
            )

    def _add_cover(self, entry: SeedEntry, tally: Tally) -> None:
        self.seen.add(entry.qid)
        if self.dry_run:
            self.stdout.write(f"  would add the cover of {entry.qid} {entry.label}")
            return
        if self.pictures_off:
            tally.no_cover.append(f"{entry.qid} {entry.label}: {_SKIPPED}")
            return
        added = self._step(entry, tally, lambda: self._download_cover(entry.qid))
        if added:
            tally.covers_added += 1
            self.stdout.write(f"  added the cover of {entry.label}")
        elif added is False:
            tally.no_cover.append(
                f"{entry.qid} {entry.label}: the picture could not be downloaded"
            )

    def _step(self, entry: SeedEntry, tally: Tally, work: Callable[[], T]) -> T | None:
        """Run the requests of one place; None when they failed, counted."""
        try:
            result = work()
        except Stop:
            raise
        except Exception as e:
            reason = _reason(entry.qid, e)
            tally.failed.append(f"{entry.qid} {entry.label}: {reason}")
            self.stdout.write(self.style.ERROR(f"  {entry.label}: {reason}"))
            self.failures_in_a_row += 1
            if self.failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                raise Stop(f"{MAX_FAILURES_IN_A_ROW} places in a row failed; stopped")
            return None
        self.failures_in_a_row = 0
        return result

    def _pace(self) -> None:
        wait = self.next_request - _now()
        if wait > 0:
            _sleep(wait)
        self.next_request = _now() + self.interval

    def _paced(self, request: Callable[[], T]) -> T:
        """Send one request to Wikidata or Commons at the pace of the run; a
        refusal slows the run down and is asked again once, then ends it."""
        for attempt in (1, 2):
            self._pace()
            try:
                return request()
            except DownloadError as e:
                if e.response_type != RESPONSE_QUOTA_EXCEEDED:
                    raise
                if attempt == 2:
                    raise Stop("Wikimedia refused requests twice; stopped")
                self.stdout.write(
                    self.style.WARNING(
                        f"  Wikimedia refused a request; waiting {RATE_LIMITED_WAIT:.0f}s"
                    )
                )
                _sleep(RATE_LIMITED_WAIT)
                self.interval = min(self.interval * 2, MAX_ENTITY_INTERVAL)
        raise AssertionError("unreachable")

    def _picture(self, url: str) -> tuple[bytes, str] | None:
        """Download a picture in its turn, unless pictures failed too often
        in this run."""
        if self.pictures_off:
            return None
        picture = self._paced(lambda: download_picture(url))
        if picture:
            self.picture_failures_in_a_row = 0
            return picture
        self.picture_failures_in_a_row += 1
        if self.picture_failures_in_a_row >= MAX_PICTURE_FAILURES_IN_A_ROW:
            self.pictures_off = True
            self.stdout.write(
                self.style.WARNING(
                    f"  {MAX_PICTURE_FAILURES_IN_A_ROW} pictures in a row failed; "
                    "no more pictures in this run"
                )
            )
        return None

    def _fetch(self, qid: str) -> tuple[Place, list[str], str]:
        """Fetch one entity as a place, with its picture; the place, the
        QIDs it is located in, and why it has no cover when it has none.
        Raises when it fails."""
        site = _SeedSite(id_value=qid)
        site.request_headers = _headers(ENTITY_ACCEPT)
        content = self._paced(site.scrape)
        model = content.metadata.get("preferred_model")
        if model != Place.__name__:
            # nothing is saved for an entity that is not a place
            raise NotAPlace(f"not a place but {model}")
        located_in = site.located_in()
        # kept, so that a later run links the place with no request
        content.metadata[LOCATED_IN] = located_in
        url = content.metadata.get("cover_image_url")
        picture = None
        skipped = self.pictures_off
        if isinstance(url, str) and url:
            picture = self._picture(url)
            if picture:
                content.cover_image, content.cover_image_extention = picture
            else:
                # else the resource downloads it once more, unpaced
                del content.metadata["cover_image_url"]
        resource = site.get_resource()
        if resource.pk and resource.ready:
            # an earlier fetch left the resource without an item; the item is
            # made from this content, not from that one
            resource.update_content(content)
        resource = site.get_resource_ready(preloaded_content=content)
        if resource is None or resource.item is None:
            raise NotAPlace("no place")
        if url and not picture:
            # kept, so that a run again adds the cover
            resource.metadata["cover_image_url"] = url
            resource.save(update_fields=["metadata"])
        item = resource.item
        if not isinstance(item, Place):
            raise NotAPlace("no place")
        if item.has_cover():
            no_cover = ""
        elif url and skipped:
            no_cover = _SKIPPED
        elif url:
            no_cover = "the picture could not be downloaded; a run again adds it"
        else:
            no_cover = "Wikidata has no picture"
        return item, located_in, no_cover

    def _download_cover(self, qid: str) -> bool | None:
        """Download the picture of a fetched place that has no cover; None
        when there is nothing to do."""
        resource = ExternalResource.objects.filter(
            id_type=IdType.WikiData, id_value=qid
        ).first()
        url = (resource.metadata or {}).get("cover_image_url") if resource else None
        if resource is None or not _needs_cover(resource.item) or not url:
            return None
        picture = self._picture(url)
        if not picture:
            return False
        image, extension = picture
        with transaction.atomic():
            # the rows as they are after the wait and the download, of which
            # only the cover is saved
            resource = (
                ExternalResource.objects.select_for_update()
                .filter(pk=resource.pk)
                .first()
            )
            item = (
                Item.objects.select_for_update().filter(pk=resource.item_id).first()
                if resource is not None and resource.item_id is not None
                else None
            )
            if resource is None or item is None or not _needs_cover(item):
                return None
            resource.cover = ContentFile(image, name=f"temp.{extension}")
            resource.save(update_fields=["cover"])
            item.cover = resource.cover
            item.save(update_fields=["cover"])
        return True

    def _summary(self, tallies: dict[str, Tally]) -> None:
        self.stdout.write(self.style.MIGRATE_HEADING("Summary"))
        verb = "would fetch" if self.dry_run else "fetched"
        for tier, tally in tallies.items():
            line = (
                f"  {tier}: {tally.fetched} {verb}, {tally.present} already "
                f"present, {len(tally.failed)} failed"
            )
            if tally.earlier:
                line += f", {tally.earlier} in an earlier tier"
            if tally.covers_added:
                line += f", {tally.covers_added} covers added"
            if tally.linked:
                line += f", {tally.linked} put in the place they are in"
            if tally.no_cover:
                line += f", {len(tally.no_cover)} without a cover"
            if tally.error:
                line += f"; {tally.error}"
            self.stdout.write(line)
        no_cover = [(t, e) for t, tally in tallies.items() for e in tally.no_cover]
        if no_cover:
            self.stdout.write(self.style.WARNING(f"No cover for {len(no_cover)}:"))
            for tier, entry in no_cover:
                self.stdout.write(f"  {tier}: {entry}")
        failed = [(t, e) for t, tally in tallies.items() for e in tally.failed]
        if failed:
            self.stdout.write(self.style.ERROR(f"Failed for {len(failed)}:"))
            for tier, entry in failed:
                self.stdout.write(f"  {tier}: {entry}")
