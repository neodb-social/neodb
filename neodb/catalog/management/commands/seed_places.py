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
  most linked first, from one query, or one query a class if that one runs
  out of time

Each entity goes through the Wikidata site as a URL a member pastes does, so
its item, names, cover, coordinates and the join with an OpenStreetMap place
of the same QID come out the same; a place with an OpenStreetMap id has that
element fetched on the crawl queue. The site makes a Place only of an entity
whose direct "instance of" (P31) is a class of WikiData.PLACE_CLASSES and
none of another model, so the queries select those direct classes, not their
subclasses, and leave out the other models.

An entity whose Wikidata resource is already linked to an item is skipped
without a request, so a run can be repeated, and picks up where a failed or
stopped one ended. Nothing links a place to the city or country it is in:
neither site fills Place.within.

Politeness, after https://wikitech.wikimedia.org/wiki/Robot_policy,
https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits and the query
limits of https://www.mediawiki.org/wiki/Wikidata_Query_Service/User_Manual:
one query at a time, a minute apart, with a 60 second timeout and the
User-Agent of the instance; one entity at a time, at most one a second, with the User-Agent of
the downloader of the site; after a 429 the run waits a minute, halves its
pace and tries once more, and stops if it is refused again.
"""

import contextvars
import json
import logging
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, NamedTuple

import httpx
from auditlog.context import set_actor
from django.conf import settings
from django.core.management.base import CommandParser

from catalog.common.downloaders import RESPONSE_QUOTA_EXCEEDED, DownloadError
from catalog.models import ExternalResource, IdType, Place, PlaceKind
from catalog.sites.wikidata import WikiData, WikidataTypes
from common.management.base import CommandError, SiteCommand

from .seed_catalog import QueueWaitMixin

logger = logging.getLogger(__name__)

SPARQL_URL = "https://query.wikidata.org/sparql"
SPARQL_TIMEOUT = 60
# a row is a few hundred bytes; 5000 of them fit well within this
SPARQL_MAX_BYTES = 16 * 1024 * 1024
# tests answer queries through a mock transport
_transport: httpx.BaseTransport | None = None
# seconds between the starts of two entity fetches; a 429 doubles it. A
# client that Wikimedia cannot identify may make 10 API requests a minute.
ENTITY_INTERVAL = 1.0
MAX_ENTITY_INTERVAL = 30.0
# the API limits are counted per minute
RATE_LIMITED_WAIT = 60.0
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

CURATED_VENUES: list[tuple[str, str]] = [
    # museums
    ("Louvre Museum", "Q19675"),
    ("Museum of Modern Art", "Q188740"),
    ("Tate Modern", "Q193375"),
    ("Museo del Prado", "Q160112"),
    ("Uffizi Gallery", "Q51252"),
    ("Rijksmuseum", "Q190804"),
    ("The Palace Museum", "Q2047427"),
    ("National Palace Museum", "Q540668"),
    ("Tokyo National Museum", "Q653433"),
    ("M+", "Q10851500"),
    ("São Paulo Museum of Art", "Q82941"),
    ("National Museum of Anthropology", "Q524249"),
    ("Egyptian Museum", "Q201219"),
    ("Zeitz Museum of Contemporary Art Africa", "Q28003638"),
    # theatres and opera houses
    ("Sydney Opera House", "Q45178"),
    ("Palais Garnier", "Q187840"),
    ("La Scala", "Q5471"),
    ("Royal Opera House", "Q55018"),
    ("Vienna State Opera", "Q209937"),
    ("Teatro Colón", "Q827401"),
    ("Shakespeare's Globe", "Q7725501"),
    ("La MaMa Experimental Theatre Club", "Q118287657"),
    ("National Centre for the Performing Arts", "Q860188"),
    ("Esplanade Theatres on the Bay", "Q559113"),
    ("Sejong Center", "Q496974"),
    # concert halls
    ("Royal Albert Hall", "Q193639"),
    ("Walt Disney Concert Hall", "Q474326"),
    ("Elbphilharmonie", "Q673223"),
    ("Musikverein", "Q686720"),
    ("Suntory Hall", "Q948552"),
    ("Sala São Paulo", "Q3243994"),
    # cinemas
    ("Le Grand Rex", "Q1809902"),
    ("Grauman's Chinese Theatre", "Q1122565"),
    ("Castro Theatre", "Q2941518"),
    ("Raj Mandir Cinema", "Q7285323"),
    ("BFI Southbank", "Q683076"),
    # libraries
    ("Library of Congress", "Q131454"),
    ("British Library", "Q23308"),
    ("National Library of China", "Q732353"),
    ("Bibliotheca Alexandrina", "Q501851"),
    ("Tianjin Binhai Library", "Q47088811"),
    ("Vasconcelos Library", "Q6294156"),
    # bookshops
    ("Libreria Acqua Alta", "Q139964350"),
    # convention centres
    ("Jacob K. Javits Convention Center", "Q564793"),
    ("Tokyo Big Sight", "Q1359125"),
    ("ExCeL London", "Q826480"),
    ("COEX Convention & Exhibition Center", "Q485389"),
]

CURATED: list[tuple[str, str]] = CURATED_CITIES + CURATED_VENUES

_QID_URI = re.compile(r"^https?://www\.wikidata\.org/entity/(Q[1-9]\d*)$")


class SeedEntry(NamedTuple):
    qid: str
    label: str
    # population or sitelinks, by which the query ranks it
    rank: float = 0


class SparqlError(Exception):
    def __init__(self, message: str, timed_out: bool = False, refused: bool = False):
        super().__init__(message)
        self.timed_out = timed_out
        # the service asked for no more queries for a while
        self.refused = refused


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


def venues_query(classes: list[str], min_sitelinks: int, limit: int) -> str:
    limit = max(1, min(limit, HARD_CAPS["venues"]))
    # an entity of two of the classes is one row
    return f"""SELECT DISTINCT ?item ?label ?rank WHERE {{
  VALUES ?class {{ {_values(classes)} }}
  ?item wdt:P31 ?class ;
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
    # the timeout of httpx bounds each read, so a slow answer is cut here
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
    if response.status_code in (429, 503):
        retry = response.headers.get("Retry-After") or "60"
        reason = (
            "too many requests"
            if response.status_code == 429
            else "the service is unavailable"
        )
        raise SparqlError(f"{reason}, try again in {retry} seconds", refused=True)
    if response.status_code != 200:
        if b"TimeoutException" in body:
            raise SparqlError("the query ran out of time on the server", True)
        raise SparqlError(f"HTTP {response.status_code}")
    try:
        data = json.loads(body)
    except ValueError:
        raise SparqlError("the answer is not JSON")
    return parse_bindings(data, cap)


def present_qids(qids: Iterable[str]) -> set[str]:
    """QIDs whose Wikidata resource is linked to an item already."""
    qids = list(qids)
    found: set[str] = set()
    for start in range(0, len(qids), 1000):
        found.update(
            ExternalResource.objects.filter(
                id_type=IdType.WikiData,
                id_value__in=qids[start : start + 1000],
                item__isnull=False,
            ).values_list("id_value", flat=True)
        )
    return found


def _now() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


@dataclass
class Tally:
    fetched: int = 0
    present: int = 0
    failed: list[str] = field(default_factory=list)
    error: str = ""


class RateLimited(Exception):
    pass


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
                "countries, cities and venues tiers still send their query"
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
        self.next_fetch = 0.0
        self.last_query: float | None = None
        tallies: dict[str, Tally] = {}
        stopped = False
        refused = False
        for tier in TIERS:
            if tier not in chosen:
                continue
            tally = tallies[tier] = Tally()
            self.stdout.write(self.style.MIGRATE_HEADING(tier))
            if refused and tier != "curated":
                # it asked for a pause longer than this run should wait
                tally.error = "no query sent, as the Query Service refused one"
                self.stdout.write(self.style.ERROR(f"  {tally.error}"))
                continue
            try:
                entries = self._entries(tier, limit, options, tally)
            except SparqlError as e:
                refused |= e.refused
                tally.error = f"query failed: {e}"
                self.stdout.write(self.style.ERROR(f"  {tally.error}"))
                continue
            try:
                self._seed(entries, tally)
            except RateLimited:
                tally.error = "Wikidata refused requests (HTTP 429); stopped"
                self.stdout.write(self.style.ERROR(f"  {tally.error}"))
                stopped = True
                break
        self._summary(tallies)
        if stopped:
            self.stdout.write(
                self.style.WARNING(
                    "Run the command again later; it skips what is fetched."
                )
            )
        if options["wait"] and not self.dry_run:
            self._wait(options["wait_timeout"])
        self.stdout.write(self.style.SUCCESS("Done."))

    def _entries(
        self, tier: str, limit: int | None, options: dict[str, Any], tally: Tally
    ) -> list[SeedEntry]:
        if tier == "curated":
            entries = [SeedEntry(qid, name) for name, qid in CURATED]
            return entries[:limit] if limit else entries
        cap = min(limit or DEFAULT_LIMITS[tier], HARD_CAPS[tier])
        if tier == "countries":
            return self._query(countries_query(cap), cap)
        if tier == "cities":
            return self._query(cities_query(options["city_population"], cap), cap)
        classes = venue_classes()
        sitelinks = options["venue_sitelinks"]
        try:
            return self._query(venues_query(classes, sitelinks, cap), cap)
        except SparqlError as e:
            if not e.timed_out:
                raise
        self.stdout.write(
            self.style.WARNING("  the query ran out of time; one query a class")
        )
        by_qid: dict[str, SeedEntry] = {}
        failed: list[str] = []
        for class_id in classes:
            try:
                entries = self._query(venues_query([class_id], sitelinks, cap), cap)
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
        ran for a minute has used the processing time of that minute."""
        if self.last_query is not None:
            wait = self.last_query + QUERY_INTERVAL - _now()
            if wait > 0:
                _sleep(wait)
        start = _now()
        try:
            entries = run_query(query, cap)
        finally:
            self.last_query = _now()
        self.stdout.write(
            f"  query: {len(entries)} entities in {self.last_query - start:.1f}s"
        )
        return entries

    def _seed(self, entries: list[SeedEntry], tally: Tally) -> None:
        present = present_qids(e.qid for e in entries)
        for entry in entries:
            if entry.qid in present:
                tally.present += 1
                continue
            if self.dry_run:
                tally.fetched += 1
                self.stdout.write(f"  would fetch {entry.qid} {entry.label}")
                continue
            reason = self._fetch(entry.qid)
            if reason:
                tally.failed.append(f"{entry.qid} {entry.label}: {reason}")
                self.stdout.write(self.style.ERROR(f"  {entry.label}: {reason}"))
            else:
                tally.fetched += 1

    def _pace(self) -> None:
        wait = self.next_fetch - _now()
        if wait > 0:
            _sleep(wait)
        self.next_fetch = _now() + self.interval

    def _fetch(self, qid: str) -> str | None:
        """Fetch one entity as a place; the reason it failed, or None."""
        site = WikiData(id_value=qid)
        for attempt in (1, 2):
            self._pace()
            try:
                content = site.scrape()
                model = content.metadata.get("preferred_model")
                if model != Place.__name__:
                    # nothing is saved for an entity that is not a place
                    return f"not a place but {model}"
                resource = site.get_resource_ready(preloaded_content=content)
            except DownloadError as e:
                if e.response_type != RESPONSE_QUOTA_EXCEEDED:
                    logger.warning(f"unable to fetch {qid}", extra={"exception": e})
                    return "download failed"
                if attempt == 2:
                    raise RateLimited()
                self.stdout.write(
                    self.style.WARNING(
                        f"  Wikidata asked to slow down; waiting {RATE_LIMITED_WAIT:.0f}s"
                    )
                )
                _sleep(RATE_LIMITED_WAIT)
                self.interval = min(self.interval * 2, MAX_ENTITY_INTERVAL)
                continue
            except Exception as e:
                logger.error(f"error fetching {qid}", extra={"exception": e})
                return str(e) or type(e).__name__
            item = resource.item if resource else None
            if not isinstance(item, Place):
                return "no place"
            self.stdout.write(f"  {item.display_title}")
            return None
        return None

    def _summary(self, tallies: dict[str, Tally]) -> None:
        self.stdout.write(self.style.MIGRATE_HEADING("Summary"))
        verb = "would fetch" if self.dry_run else "fetched"
        for tier, tally in tallies.items():
            line = (
                f"  {tier}: {tally.fetched} {verb}, {tally.present} already "
                f"present, {len(tally.failed)} failed"
            )
            if tally.error:
                line += f"; {tally.error}"
            self.stdout.write(line)
        failed = [(t, f) for t, tally in tallies.items() for f in tally.failed]
        if failed:
            self.stdout.write(self.style.ERROR(f"Failed for {len(failed)}:"))
            for tier, entry in failed:
                self.stdout.write(f"  {tier}: {entry}")
