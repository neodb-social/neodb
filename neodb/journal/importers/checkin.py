"""What the importers of check-ins from Swarm and Anchor share.

A visit becomes a check-in only at a place of the catalog. The place of a
venue is found, in this order, by:

1. the place that an import found for the venue before, which is kept for
   all members (``_remember``), with no member in its key;
2. a place of the catalog near the point of the venue, whose name matches;
3. a Photon search for the name, biased to the point: a result near enough
   whose name matches is read through the OpenStreetMap site, as a pick in
   the "Where" field is;
4. else the visit is not imported, and is listed for the member, who can
   add the place and import again.

The point of a Swarm visit is where the phone was, so its place may be
further from it than from the point of an Anchor venue (Venue). A venue
with no point is matched only by step 1, or by its full name among the
places the member has a check-in or a mark at, when one place has that name.
Nothing creates a place from the data of the import alone.

The data of an import tells where the member was. A point is used in memory
only: it is kept in no check-in, task or log line, and goes to Photon only
rounded, to 2 decimals for where a phone was and to 3 for the point of a
venue. No name or point of a visit goes to a log line or to an exception
message, and common.sentry drops the variables of the frames of these
modules.
"""

import contextvars
import datetime
import hashlib
import logging
import math
import re
import statistics
import time
import unicodedata
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, NoReturn

from auditlog.context import set_actor
from django.core.cache import cache
from django.db import connection, transaction
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from catalog.common import SiteManager
from catalog.common.rate_limit import RedisRateLimiter
from catalog.models import Item, Place
from catalog.models.place import (
    EARTH_RADIUS_M,
    NEARBY_LIMIT_MAX,
    POINT_KINDS,
    PlaceKind,
)
from catalog.search import release_fetch_lock
from catalog.search.utils import FETCH_URL_LOCK_TTL
from catalog.sites.osm import OpenStreetMap, nominatim_url, photon_url
from common.storage import delete_media
from journal.models import Checkin, ShelfMember
from journal.search.index import JournalIndex
from takahe.models import Hashtag, Post
from users.models import APIdentity, Task, TaskCancelled

from .base import BaseImporter

if TYPE_CHECKING:
    _ImporterBase = BaseImporter
else:
    _ImporterBase = object

logger = logging.getLogger(__name__)

# in the metadata of an imported check-in: the visit it was made from
IMPORT_REF_KEY = "import_ref"
# metres from the point of a venue to its place: in the catalog, and in
# the answer of Photon
VENUE_MATCH_RADIUS_M = 75
VENUE_SEARCH_RADIUS_M = 150
# metres from where a phone was to the place of its venue: PHONE_RADIUS_M,
# widened by the accuracy of the phone up to PHONE_MAX_RADIUS_M, and up to
# PHONE_MAX_RADIUS_M in the answer of Photon
PHONE_RADIUS_M = 150
PHONE_MAX_RADIUS_M = 300
# decimals of a point sent to Photon: where a phone was goes out as for
# "Near me" (about 1 km), the point of a venue to about 100 m
PHONE_DECIMALS = 2
VENUE_DECIMALS = 3
# results of one Photon search
SEARCH_SIZE = 10
# Venues one import may look up online; the rest are listed as not looked
# up yet, for the next import. The public Photon server is for "very
# occasional searches", and the usage policy of Nominatim allows at most one
# request a second and no bulk geocoding. At one request a second for the
# whole site, 300 venues hold the slot for 5 to 10 minutes.
MAX_LOOKUPS = 300
# after this many failed searches in a row, the import stops searching
MAX_FAILURES_IN_A_ROW = 5
# how long the place an import found for a venue is kept, for all imports;
# "none found" is kept a short time, as a member may add the place
FOUND_TTL = 30 * 24 * 3600
NOT_FOUND_TTL = 24 * 3600
# seconds an import waits for its turn of geocoder_limiter, as a downloader
# does; with no turn by then, the venue is not looked up
LIMITER_WAIT = 120
# a new version of what the cache keeps for a venue changes this
_CACHE_VERSION = 1
# visits in one import; an export above this is refused
MAX_VISITS = 100_000
# characters of the text of a visit that are kept
MAX_TEXT = 5000
# characters of a name, an id or the like
MAX_NAME = 500
# lines of the list of venues not found
MAX_UNRESOLVED_LINES = 1000
PROGRESS_SAVE_EVERY = 25
PROGRESS_SAVE_SECONDS = 5.0
INDEX_BATCH = 100

# one request to Photon or Nominatim a second for all imports of check-ins
# of the site together; a lookup on Nominatim also takes its own slot of
# nominatim_limiter, which interactive picks share
geocoder_limiter = RedisRateLimiter(key="ratelimit:checkin_import", rate=1.0)

# a word in brackets is often the name in another language
_BRACKETS = re.compile(r"[(\[{【「『](.*?)[)\]}】」』]")
_LEGAL_SUFFIXES = frozenset(
    {"inc", "ltd", "llc", "co", "corp", "gmbh", "ag", "sa", "srl", "bv", "plc", "kk"}
)
_LEADING_WORDS = frozenset({"the"})
_MIN_KEY = 2
# an @, or a character reference to one, that the mention parser could read
# as the start of a mention once it drops tags and decodes references; an @
# after a letter, as in an email address, or after "/", as in a link, starts
# none
_HANDLE = re.compile(r"(?<![\w/])@|&(?:#0*64|#[xX]0*40|commat);?")
# control characters other than tab and newline, and lone surrogates of
# JSON, which a database cannot store
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]")


def _key_of(text: str) -> str:
    # marks are dropped only from Latin letters: a kana with a voicing mark
    # is another letter
    out: list[str] = []
    for ch in unicodedata.normalize("NFKD", text):
        category = unicodedata.category(ch)
        if category == "Mn":
            if out and ord(out[-1]) < 0x250:
                continue
            out.append(ch)
        elif category[0] in "PSZC":
            out.append(" ")
        else:
            out.append(ch)
    words = unicodedata.normalize("NFKC", "".join(out)).split()
    if len(words) > 1 and words[0] in _LEADING_WORDS:
        words = words[1:]
    while len(words) > 1 and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    return "".join(words)


def _scripts(text: str) -> set[str]:
    """The scripts of the letters of a text, as LATIN, CJK or KATAKANA."""
    return {
        unicodedata.name(ch, "?").split(" ")[0]
        for ch in text
        if unicodedata.category(ch).startswith("L")
    }


def _folded(name: str) -> str:
    return unicodedata.normalize("NFKC", name).casefold().replace("&", " and ")


def _usable(key: str) -> str:
    return key if len(key) >= _MIN_KEY else ""


def full_key(name: str | None) -> str:
    """The key of all of a name, words in brackets too; "" for none."""
    return _usable(_key_of(_folded(name))) if name else ""


@dataclass(frozen=True)
class NameKeys:
    """The keys a name matches by (name_keys)."""

    # of all of the name; and of it without the words in brackets, when
    # these are in another script
    whole: frozenset[str]
    # of the words in brackets that are in another script than the rest
    inner: frozenset[str]

    def match(self, other: "NameKeys") -> bool:
        # the words in brackets match only all of the other name, or it
        # without its own words in brackets: two places may both be
        # "(新宿店)" or "(Starbucks)"
        return bool(
            self.whole & other.whole
            or self.inner & other.whole
            or self.whole & other.inner
        )


def name_keys(name: str | None) -> NameKeys:
    """The keys a name matches by.

    The rule: Unicode NFKC, case folded, "&" read as "and"; marks dropped
    from Latin letters; punctuation, symbols and spaces dropped; a leading
    "the" and trailing company suffixes (Inc, Ltd, LLC, Co, Corp, GmbH, AG,
    SA, SRL, BV, PLC, KK) dropped. A name gives a key for all of it. Words in
    brackets in another script than the rest are its name in another
    language, so the name without them gives a key, and so do they, which
    matches only one of these two keys of the other name: "Tokyo Station
    (東京駅)" names the same place as "東京駅" and as "Tokyo Station". Words
    in brackets in the same script tell which place, as in "Starbucks
    (Shibuya)", which is not "Starbucks". A key shorter than two characters
    is not used.
    """
    if not name:
        return NameKeys(frozenset(), frozenset())
    text = _folded(name)
    outer = _BRACKETS.sub(" ", text)
    whole = {_usable(_key_of(text))}
    inner = set()
    outer_scripts = _scripts(outer)
    for words in _BRACKETS.findall(text):
        scripts = _scripts(words)
        if scripts and outer_scripts and not scripts & outer_scripts:
            inner.add(_usable(_key_of(words)))
    if inner:
        whole.add(_usable(_key_of(outer)))
    return NameKeys(frozenset(whole - {""}), frozenset(inner - {""}))


def names_match(name: str | None, others: Iterable[str]) -> bool:
    keys = name_keys(name)
    return bool(keys.whole) and any(keys.match(name_keys(o)) for o in others)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """The great-circle distance between two points, in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(h, 1.0)))


def source_text(value: Any, limit: int = MAX_NAME) -> str:
    """A string of an export or a record, without the characters a database
    cannot store, at most ``limit`` characters; "" for any other value."""
    if not isinstance(value, str):
        return ""
    return _CONTROL.sub("", value).strip()[:limit]


def source_name(value: Any) -> str:
    """A name of an export or a record, on one line."""
    return " ".join(source_text(value).split())


def plain_text(text: Any) -> str:
    """The text of a visit as plain text for a check-in.

    It is escaped where it is shown, but the mention parser reads it as
    HTML. Each ``@`` that could start a mention there becomes a full width
    one, so that an edit of the check-in later, which reads the text for
    mentions again, mentions nobody either; the import itself makes posts
    that mention nobody (``mentions_when_save``).
    """
    return _HANDLE.sub("＠", source_text(text, MAX_TEXT))


def phone_radius(accuracy: float | None) -> float:
    """How far the place of a venue may be from where the phone was."""
    widened = PHONE_RADIUS_M + max(accuracy or 0.0, 0.0)
    return min(widened, PHONE_MAX_RADIUS_M)


def phone_venue(accuracy: float | None) -> dict[str, Any]:
    """The fields of a Venue whose point is where a phone was."""
    return {
        "catalog_radius_m": phone_radius(accuracy),
        "search_radius_m": float(PHONE_MAX_RADIUS_M),
        "decimals": PHONE_DECIMALS,
    }


@dataclass(frozen=True)
class Venue:
    """A place of a visit, as the source names it."""

    # visits with one key are at one venue
    key: str
    name: str
    latitude: float | None = None
    longitude: float | None = None
    # metres from the point to the place, in the catalog and on Photon, and
    # decimals of the point sent to Photon; the defaults are for the point of
    # a venue, phone_venue for where a phone was
    catalog_radius_m: float = VENUE_MATCH_RADIUS_M
    search_radius_m: float = VENUE_SEARCH_RADIUS_M
    decimals: int = VENUE_DECIMALS
    # the venue for the places kept for all imports; None to keep none
    cache_key: str | None = None
    # a page of the venue, for the list of venues not found
    link: str = ""

    @property
    def has_point(self) -> bool:
        return self.latitude is not None and self.longitude is not None


@dataclass
class Visit:
    """A visit read from a source, before it is a check-in.

    ``ref`` names the visit in its source and is kept in the metadata of the
    check-in. ``visibility`` is the narrowest that the source asks for.
    """

    ref: str
    time: datetime.datetime
    venue: Venue
    text: str = ""
    visibility: int = 0


class Found(StrEnum):
    PLACE = "place"
    NOT_FOUND = "not_found"
    NO_POINT = "no_point"
    NO_NAME = "no_name"
    ERROR = "error"
    NOT_SEARCHED = "not_searched"


@dataclass(frozen=True)
class Resolution:
    found: Found
    place: Place | None = None


def place_search_on() -> bool:
    """Whether a venue not in the catalog may be looked up on Photon and
    read from Nominatim."""
    return (
        bool(photon_url())
        and bool(nominatim_url())
        and any(s is OpenStreetMap for s in SiteManager.get_sites_for_search())
    )


def _place_names(place: Place) -> list[str]:
    names = [place.display_title, place.title or ""]
    names += [
        t.get("text") or "" for t in place.localized_title or [] if isinstance(t, dict)
    ]
    return [n for n in names if n]


def _live_place(item: Item | None) -> Place | None:
    item = item.final_item if item else None
    return item if isinstance(item, Place) and not item.is_deleted else None


def _venue_cache_key(venue_key: str) -> str:
    digest = hashlib.sha256(venue_key.encode("utf-8", "surrogatepass")).hexdigest()
    return f"checkin_import:venue:v{_CACHE_VERSION}:{digest}"


@dataclass
class PlaceResolver:
    """Finds the place of the catalog for each venue, once per venue."""

    owner: APIdentity
    max_lookups: int = MAX_LOOKUPS
    lookups: int = 0
    failures_in_a_row: int = 0
    _resolved: dict[str, Resolution] = field(default_factory=dict)
    # full name key: the places of the member with it
    _known: dict[str, dict[int, Place]] | None = None

    def __post_init__(self) -> None:
        self.search_on = place_search_on()

    def resolve(self, venue: Venue) -> Resolution:
        if venue.key not in self._resolved:
            try:
                resolution = self._resolve(venue)
            except Exception as e:
                # the error may hold the venue, so only its type is logged
                logger.error(f"finding the place of a visit failed: {type(e).__name__}")
                resolution = Resolution(Found.ERROR)
            self._resolved[venue.key] = resolution
        return self._resolved[venue.key]

    def checked_in(self, place: Place) -> None:
        """Tell that the member now has a check-in at ``place``."""
        if self._known is not None:
            self._add_known(place)

    def _resolve(self, venue: Venue) -> Resolution:
        if not name_keys(venue.name).whole:
            return Resolution(Found.NO_NAME)
        place = self._remembered(venue)
        if place:
            return Resolution(Found.PLACE, place)
        if not venue.has_point:
            place = self._known_place(venue.name)
            return (
                Resolution(Found.PLACE, place) if place else Resolution(Found.NO_POINT)
            )
        place = self._catalog_place(venue)
        if place:
            self._remember(venue, place)
            return Resolution(Found.PLACE, place)
        if not self.search_on or self._none_lately(venue):
            return Resolution(Found.NOT_FOUND)
        resolution = self._search(venue)
        if resolution.found in (Found.PLACE, Found.NOT_FOUND):
            self._remember(venue, resolution.place)
        return resolution

    # ---- the places found before, for all imports -----------------------

    def _remembered(self, venue: Venue) -> Place | None:
        """The place an import found for the venue before, if it has the
        name of the venue and is near its point: any member may upload an
        export that names a venue, so this is not trusted alone."""
        if not venue.cache_key:
            return None
        pk = cache.get(_venue_cache_key(venue.cache_key))
        if not pk:
            return None
        place = _live_place(Item.objects.filter(pk=pk).first())
        if place is None or not names_match(venue.name, _place_names(place)):
            return None
        if (
            venue.latitude is not None
            and venue.longitude is not None
            and place.latitude is not None
            and place.longitude is not None
            and distance_m(
                venue.latitude, venue.longitude, place.latitude, place.longitude
            )
            > venue.search_radius_m
        ):
            return None
        return place

    @staticmethod
    def _none_key(venue: Venue) -> str:
        # by the name too: a member who names a venue falsely keeps Photon
        # from that venue under that name only, not under its true one
        assert venue.cache_key
        return _venue_cache_key(f"{venue.cache_key}|none|{full_key(venue.name)}")

    def _none_lately(self, venue: Venue) -> bool:
        return bool(venue.cache_key) and cache.get(self._none_key(venue)) is not None

    @classmethod
    def _remember(cls, venue: Venue, place: Place | None) -> None:
        if not venue.cache_key:
            return
        if place:
            cache.set(_venue_cache_key(venue.cache_key), place.pk, FOUND_TTL)
        else:
            cache.set(cls._none_key(venue), 0, NOT_FOUND_TTL)

    # ---- the catalog -----------------------------------------------------

    def _add_known(self, place: Place) -> None:
        assert self._known is not None
        for name in _place_names(place):
            key = full_key(name)
            if key:
                self._known.setdefault(key, {})[place.pk] = place

    def _known_place(self, name: str) -> Place | None:
        """The one place the member has a check-in or a mark at whose full
        name is ``name``."""
        if self._known is None:
            self._known = {}
            places = Place.objects.filter(
                pk__in=Checkin.objects.filter(owner=self.owner).values("item_id")
            ) | Place.objects.filter(
                pk__in=ShelfMember.objects.filter(owner=self.owner).values("item_id")
            )
            for place in places.filter(is_deleted=False, merged_to_item__isnull=True):
                self._add_known(place)
        found = self._known.get(full_key(name), {})
        return next(iter(found.values())) if len(found) == 1 else None

    def _catalog_place(self, venue: Venue) -> Place | None:
        assert venue.latitude is not None and venue.longitude is not None
        for place in Place.nearby(
            venue.latitude,
            venue.longitude,
            venue.catalog_radius_m,
            NEARBY_LIMIT_MAX,
            kinds=POINT_KINDS,
        ):
            if names_match(venue.name, _place_names(place)):
                return place
        return None

    # ---- OpenStreetMap ---------------------------------------------------

    def _search(self, venue: Venue) -> Resolution:
        assert venue.latitude is not None and venue.longitude is not None
        if self.failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
            return Resolution(Found.ERROR)
        if self.lookups >= self.max_lookups:
            return Resolution(Found.NOT_SEARCHED)
        # never unpaced: with no turn in time, the next import looks it up
        if not geocoder_limiter.wait_for_slot(LIMITER_WAIT):
            return Resolution(Found.NOT_SEARCHED)
        self.lookups += 1
        try:
            candidates = OpenStreetMap.venue_search(
                venue.name,
                venue.latitude,
                venue.longitude,
                SEARCH_SIZE,
                venue.decimals,
            )
        except Exception as e:
            self.failures_in_a_row += 1
            logger.warning(f"place search of an import failed: {type(e).__name__}")
            return Resolution(Found.ERROR)
        self.failures_in_a_row = 0
        lat, lon = venue.latitude, venue.longitude
        near = sorted(
            (distance_m(lat, lon, c.latitude, c.longitude), i, c)
            for i, c in enumerate(candidates)
        )
        for d, _i, candidate in near:
            if d > venue.search_radius_m:
                break
            if candidate.kind != PlaceKind.VENUE:
                continue
            if names_match(venue.name, [candidate.name]):
                return self._fetch(candidate.url)
        return Resolution(Found.NOT_FOUND)

    def _fetch(self, url: str) -> Resolution:
        site = SiteManager.get_site_by_url(url, detect_redirection=False)
        if not isinstance(site, OpenStreetMap) or not site.url:
            return Resolution(Found.NOT_FOUND)
        item = site.get_item()
        if item is None:
            # the lock of the url that place_pick takes (get_fetch_lock),
            # without the lock of the member, which holds for 3 seconds
            if not cache.add(f"_fetch_lock:{site.url}", 1, FETCH_URL_LOCK_TTL):
                return Resolution(Found.ERROR)
            if not geocoder_limiter.wait_for_slot(LIMITER_WAIT):
                release_fetch_lock(site.url)
                return Resolution(Found.NOT_SEARCHED)
            try:
                site.get_resource_ready()
            except Exception as e:
                logger.warning(f"place lookup of an import failed: {type(e).__name__}")
            item = site.get_item()
            if item is None:
                release_fetch_lock(site.url)
                return Resolution(Found.ERROR)
        place = _live_place(item)
        return Resolution(Found.PLACE, place) if place else Resolution(Found.NOT_FOUND)


class CheckinImportCancelled(TaskCancelled):
    """The member cancelled the import.

    As RymCancelled: the cancel view writes ``phase=cancelled`` and the
    failed state to the database, and the worker reads them again before
    each save, so that it never saves its own metadata over them.
    """


class CheckinSourceError(TaskCancelled):
    """A file or a repository that cannot be read, or an import that cannot
    run now: the task fails with the message it has, and nothing is reported
    as an error."""


@contextmanager
def member_lock(user_pk: int) -> Iterator[bool]:
    """Whether this run holds the lock of the member, which one import of
    check-ins of the member holds for all its run.

    A Postgres advisory lock of the session: a worker that dies loses its
    connection, and with it the lock.
    """
    key = f"checkin_import:{user_pk}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(hashtext(%s))", [key])
        row = cursor.fetchone()
    locked = bool(row and row[0])
    try:
        yield locked
    finally:
        if locked:
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_unlock(hashtext(%s))", [key])
            except Exception as e:
                logger.warning(f"unable to release an import lock: {type(e).__name__}")


def group_venues(visits: list[Visit]) -> None:
    """Give the visits of one venue one point and radius, the medians of
    theirs, as a phone was at another point each time. Kept in memory only."""
    grouped: dict[str, list[tuple[float, float, float]]] = {}
    first: dict[str, Venue] = {}
    for v in visits:
        venue = v.venue
        if venue.latitude is not None and venue.longitude is not None:
            grouped.setdefault(venue.key, []).append(
                (venue.latitude, venue.longitude, venue.catalog_radius_m)
            )
            first.setdefault(venue.key, venue)
    venues = {
        key: replace(
            first[key],
            latitude=statistics.median(p[0] for p in points),
            longitude=statistics.median(p[1] for p in points),
            catalog_radius_m=statistics.median(p[2] for p in points),
        )
        for key, points in grouped.items()
    }
    for v in visits:
        v.venue = venues.get(v.venue.key, v.venue)


@dataclass
class _Unresolved:
    name: str
    link: str
    found: Found
    first: datetime.date
    last: datetime.date
    count: int = 1


class CheckinImportMixin(_ImporterBase):
    """The run of an import of check-ins; the importer reads the visits.

    Each visit becomes a check-in with a post, as one made on this site, but
    the import sends nothing: the post is made in the state after fan-out,
    as the Twitter importer does, so no follower or other server gets it,
    and it mentions nobody; the mark of a place visited first writes no
    ATProto record and sends no webhook. A later edit or delete of the
    check-in is sent as any other is, within its visibility. A place the
    import adds to the catalog names no member as its editor. A visit
    already imported, with its ref in the metadata of a check-in, is
    skipped, as is one at the same place and time as another check-in of the
    member. A visit the member deleted is imported again. One import of
    check-ins of a member runs at a time (member_lock).
    """

    DefaultMetadata = {
        **BaseImporter.DefaultMetadata,
        "visibility": 2,
        "unresolved": 0,
        "unresolved_items": [],
        "notes": [],
        "phase": "",
    }

    _saved_at: float = 0.0
    _unresolved: dict[str, _Unresolved] | None = None

    def read_visits(self) -> list[Visit]:
        raise NotImplementedError

    def make_resolver(self) -> PlaceResolver:
        return PlaceResolver(self.user.identity)

    # ---- progress -----------------------------------------------------

    def _raise_if_cancelled(self) -> None:
        row = Task.objects.filter(pk=self.pk).values_list("state", "metadata").first()
        if row is None:
            raise CheckinImportCancelled()
        state, metadata = row
        if state == Task.States.failed or (metadata or {}).get("phase") == "cancelled":
            raise CheckinImportCancelled()

    def progress(self, result: str) -> None:
        self.metadata["processed"] += 1
        self.metadata[result] = self.metadata.get(result, 0) + 1
        self._save_progress()

    def _summary(self) -> str:
        m = self.metadata
        return _(
            "{imported} imported, {skipped} skipped, {unresolved} not found, {failed} failed."
        ).format(
            imported=m.get("imported", 0),
            skipped=m.get("skipped", 0),
            unresolved=m.get("unresolved", 0),
            failed=m.get("failed", 0),
        )

    def _save_progress(self, force: bool = False) -> None:
        now = time.monotonic()
        if (
            not force
            and now - self._saved_at < PROGRESS_SAVE_SECONDS
            and self.metadata["processed"] % PROGRESS_SAVE_EVERY
        ):
            return
        self._raise_if_cancelled()
        self._saved_at = now
        self.metadata["unresolved_items"] = self._unresolved_lines()
        message = self._summary()
        if not force and self.metadata["total"]:
            percent = round(self.metadata["processed"] / self.metadata["total"] * 100)
            message = f"{percent}% - {message}"
        self.message = " ".join([message, *self.metadata.get("notes", [])])
        self.save(update_fields=["metadata", "message"])

    def _fail(self, message: str) -> NoReturn:
        """End the run, with ``message`` for the member."""
        self._raise_if_cancelled()
        self.metadata["phase"] = "failed"
        self.message = message
        self.save(update_fields=["metadata", "message"])
        raise CheckinSourceError(message)

    def _note_unresolved(self, visit: Visit, found: Found) -> None:
        if self._unresolved is None:
            self._unresolved = {}
        day = visit.time.date()
        entry = self._unresolved.get(visit.venue.key)
        if entry is None:
            self._unresolved[visit.venue.key] = _Unresolved(
                visit.venue.name, visit.venue.link, found, day, day
            )
            return
        entry.count += 1
        entry.first = min(entry.first, day)
        entry.last = max(entry.last, day)

    def _unresolved_lines(self) -> list[str]:
        """The venues not found, with their names, dates and links, and no
        point."""
        reasons = {
            Found.NOT_FOUND: _("place not found"),
            Found.NO_POINT: _("no position, so matched only by name"),
            Found.NO_NAME: _("no place name"),
            Found.ERROR: _("place search failed, import again later"),
            Found.NOT_SEARCHED: _("not looked up yet; import again to continue"),
        }
        entries = sorted(
            (self._unresolved or {}).values(), key=lambda e: (e.first, e.name)
        )
        lines = []
        for e in entries[:MAX_UNRESOLVED_LINES]:
            if e.count == 1:
                when = e.first.isoformat()
            else:
                when = ngettext(
                    "{first} to {last}, {count} visit",
                    "{first} to {last}, {count} visits",
                    e.count,
                ).format(
                    first=e.first.isoformat(), last=e.last.isoformat(), count=e.count
                )
            parts = [e.name or _("no name"), when, e.link, str(reasons[e.found])]
            lines.append(" | ".join(p for p in parts if p))
        more = len(entries) - MAX_UNRESOLVED_LINES
        if more > 0:
            lines.append(
                ngettext(
                    "and {count} more place", "and {count} more places", more
                ).format(count=more)
            )
        return lines

    # ---- check-ins ----------------------------------------------------

    def _create_checkin(self, visit: Visit, place: Place, visibility: int) -> Checkin:
        """A check-in as Checkin.check_in makes it, with a post that is
        never delivered and mentions nobody.

        The transaction of this database is inside that of takahe, so it
        commits first: when it fails, no post is left without its check-in.
        When the commit of takahe fails after it, a check-in is left with no
        post, which a later edit of it makes.
        """
        owner = self.user.identity
        with transaction.atomic(using="takahe"), transaction.atomic():
            checkin = Checkin(
                owner=owner,
                item=place,
                content=visit.text,
                visibility=visibility,
                created_time=Checkin.visit_time(visit.time),
                metadata={IMPORT_REF_KEY: visit.ref},
            )
            checkin.save(post_when_save=False, index_when_save=False)
            checkin.mark_been_there(announce=False)
            # the text came from elsewhere: no @ in it, however written,
            # makes the post mention anyone, or look anyone up
            checkin.mentions_when_save = []
            post = checkin.sync_to_timeline()
            if post:
                post.mentions.clear()
            # no FanOut row is made for a post past its fan-out, so no
            # follower or other server is told about it
            if post and post.state != "fanned_out":
                Post.objects.filter(pk=post.pk).update(state="fanned_out")
                post.state = "fanned_out"
        # fan-out is what registers hashtags
        for tag in (post.hashtags if post else None) or []:
            Hashtag.ensure_hashtag(tag, update=True)
        return checkin

    @staticmethod
    def _index(checkins: list[Checkin]) -> None:
        if not checkins:
            return
        try:
            index = JournalIndex.instance()
            index.replace_docs(index.pieces_to_docs(checkins))
        except Exception as e:
            logger.error(f"indexing imported check-ins failed: {type(e).__name__}")

    def import_visit(
        self,
        visit: Visit,
        resolver: PlaceResolver,
        imported: set[str],
        instants: set[tuple[int, datetime.datetime]],
    ) -> tuple[str, Checkin | None]:
        if visit.ref in imported:
            return "skipped", None
        resolution = resolver.resolve(visit.venue)
        place = resolution.place
        if place is None:
            self._note_unresolved(visit, resolution.found)
            return "unresolved", None
        when = Checkin.visit_time(visit.time)
        if (place.pk, when) in instants:
            # the same visit, from another source or made by hand
            return "skipped", None
        visibility = max(int(self.metadata.get("visibility", 2)), visit.visibility)
        try:
            checkin = self._create_checkin(visit, place, visibility)
        except Exception as e:
            logger.error(f"importing a check-in failed: {type(e).__name__}")
            self.metadata["failed_items"].append(
                _("{date}: unable to save the check-in").format(
                    date=visit.time.date().isoformat()
                )
            )
            return "failed", None
        imported.add(visit.ref)
        instants.add((place.pk, checkin.created_time))
        resolver.checked_in(place)
        return "imported", checkin

    def _forget_upload(self) -> None:
        path = self.metadata.get("file")
        if not path:
            return
        try:
            delete_media(path)
        except Exception as e:
            logger.warning(f"{self} unable to delete the upload: {type(e).__name__}")
        # read again: a cancel may have changed the stored metadata
        fresh = (
            Task.objects.filter(pk=self.pk).values_list("metadata", flat=True).first()
        )
        if fresh is not None:
            fresh["file"] = None
            Task.objects.filter(pk=self.pk).update(metadata=fresh)
        self.metadata["file"] = None

    def run(self) -> None:
        # in a copy of the context, as set_actor does not give the actor of
        # the task back when it ends
        contextvars.copy_context().run(self._run_without_actor)

    def _run_without_actor(self) -> None:
        # the history of a place that the import adds to the catalog would
        # name the member as its editor on the page of the place, which
        # would tell where the member was; the import writes nothing else
        # that the history keeps
        with set_actor(None):
            try:
                with member_lock(self.user_id) as locked:
                    if not locked:
                        self._fail(
                            _(
                                "Another import of check-ins is running for you. Import again when it has ended."
                            )
                        )
                    self._run_import()
            finally:
                self._forget_upload()

    def _run_import(self) -> None:
        self.metadata.update(
            phase="running", failed_items=[], unresolved_items=[], notes=[]
        )
        self._unresolved = {}
        try:
            visits = self.read_visits()
        except CheckinSourceError as e:
            self._fail(str(e))
        visits.sort(key=lambda v: v.time)
        group_venues(visits)
        owner = self.user.identity
        # read once: with the lock of the member, no other import of
        # check-ins adds to them while this one runs
        refs = (
            Checkin.objects.filter(owner=owner, metadata__has_key=IMPORT_REF_KEY)
            .values_list(f"metadata__{IMPORT_REF_KEY}", flat=True)
            .iterator()
        )
        imported = {r for r in refs if isinstance(r, str)}
        instants = set(
            Checkin.objects.filter(owner=owner)
            .values_list("item_id", "created_time")
            .iterator()
        )
        resolver = self.make_resolver()
        # read_visits counts the records it could not read as processed
        self.metadata["total"] = self.metadata["processed"] + len(visits)
        self._save_progress(force=True)
        pending: list[Checkin] = []
        try:
            for visit in visits:
                result, checkin = self.import_visit(visit, resolver, imported, instants)
                if checkin:
                    pending.append(checkin)
                    if len(pending) >= INDEX_BATCH:
                        self._index(pending)
                        pending = []
                self.progress(result)
        finally:
            # also when the member cancels: what was imported is found
            self._index(pending)
        found = {e.found for e in (self._unresolved or {}).values()}
        notes: list[str] = []
        if not resolver.search_on:
            notes.append(
                _(
                    "This server does not search OpenStreetMap, so only places already in the catalog were found."
                )
            )
        if Found.NOT_SEARCHED in found:
            notes.append(
                _(
                    "Some places were not looked up yet, as one import looks up at most {count}: import again to continue."
                ).format(count=resolver.max_lookups)
            )
        if Found.NO_POINT in found:
            notes.append(
                _(
                    "Check-ins without a position were matched only by the place found for their venue before, or by their full name among the places you checked in at or marked."
                )
            )
        self.metadata["notes"] = [*self.metadata.get("notes", []), *notes]
        self.metadata["phase"] = "done"
        self._save_progress(force=True)
