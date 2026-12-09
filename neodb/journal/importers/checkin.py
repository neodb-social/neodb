"""What the importers of check-ins from Swarm and Anchor share.

A visit becomes a check-in only at a place of the catalog. The place of a
venue is found, in this order, by:

1. a place of the catalog within MATCH_RADIUS_M of the venue, whose name
   matches;
2. a Photon search for the name, biased to the venue: a result within
   SEARCH_RADIUS_M whose name matches is read through the OpenStreetMap
   site, as a pick in the "Where" field is;
3. else the visit is not imported, and is listed for the member, who can
   add the place and import again.

A venue with no point is matched only by its name, among the places that the
member checked in to before, and only when one place has that name. Names
match when one of their keys (name_keys) is the same. Nothing creates a
place from the data of the import alone.

The data of an import tells where the member was. No name or position of a
visit goes to a log line or to an exception message, and common.sentry drops
the variables of the frames of these modules.
"""

import datetime
import hashlib
import logging
import math
import re
import statistics
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from catalog.common import SiteManager
from catalog.models import Place
from catalog.models.place import (
    EARTH_RADIUS_M,
    NEARBY_LIMIT_MAX,
    POINT_KINDS,
    PlaceKind,
)
from catalog.sites.osm import (
    OpenStreetMap,
    PhotonPlace,
    nominatim_limiter,
    nominatim_url,
    photon_url,
)
from common.storage import delete_media
from journal.models import Checkin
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
# a place of the catalog this close to a venue may be its place
MATCH_RADIUS_M = 75
# a Photon result this close to a venue may be its place
SEARCH_RADIUS_M = 150
# results of one Photon search
SEARCH_SIZE = 10
# at most one request to Photon or Nominatim in this many seconds
REQUEST_INTERVAL = 1.0
# venues one import may search online; the rest wait for the next import
MAX_LOOKUPS = 2000
# after this many failed searches in a row, the import stops searching
MAX_FAILURES_IN_A_ROW = 5
# a Photon answer is kept for this long, so that an import again after the
# member added a few places does not ask Photon the same again
SEARCH_CACHE_TTL = 7 * 24 * 3600
# visits in one import; an export above this is refused
MAX_VISITS = 100_000
# characters of the text of a visit that are kept
MAX_TEXT = 5000
# lines of the list of venues not found
MAX_UNRESOLVED_LINES = 1000
PROGRESS_SAVE_EVERY = 25
PROGRESS_SAVE_SECONDS = 5.0
INDEX_BATCH = 100

# a word in brackets is often the name in another language
_BRACKETS = re.compile(r"[(\[{【「『](.*?)[)\]}】」』]")
_LEGAL_SUFFIXES = frozenset(
    {"inc", "ltd", "llc", "co", "corp", "gmbh", "ag", "sa", "srl", "bv", "plc", "kk"}
)
_LEADING_WORDS = frozenset({"the"})
_MIN_KEY = 2
# an @ that the mention parser would read as a mention
_HANDLE = re.compile(r"(?<![\w/@])@(?=\w)")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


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


def name_keys(name: str | None) -> set[str]:
    """The keys a name matches by.

    The rule: Unicode NFKC, case folded, "&" read as "and"; marks dropped
    from Latin letters; punctuation, symbols and spaces dropped; a leading
    "the" and trailing company suffixes (Inc, Ltd, LLC, Co, Corp, GmbH, AG,
    SA, SRL, BV, PLC, KK) dropped. A name gives a key for all of it and one
    for it without the words in brackets. Words in brackets in another
    script than the rest give a key too, as "Tokyo Station (東京駅)" names
    the same place as "東京駅"; in the same script they tell where, as in
    "Starbucks (Terminal 2)", and give none. A key shorter than two
    characters is not used.
    """
    if not name:
        return set()
    text = unicodedata.normalize("NFKC", name).casefold().replace("&", " and ")
    outer = _BRACKETS.sub(" ", text)
    variants = [text, outer]
    outer_scripts = _scripts(outer)
    for inner in _BRACKETS.findall(text):
        inner_scripts = _scripts(inner)
        if inner_scripts and outer_scripts and not inner_scripts & outer_scripts:
            variants.append(inner)
    return {key for v in variants if len(key := _key_of(v)) >= _MIN_KEY}


def names_match(name: str | None, others: Iterable[str]) -> bool:
    keys = name_keys(name)
    return bool(keys) and any(keys & name_keys(o) for o in others)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """The great-circle distance between two points, in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(h, 1.0)))


def plain_text(text: Any) -> str:
    """The text of a visit as plain text for a check-in.

    It is escaped where it is shown. An ``@`` before a word becomes a full
    width one, so that the post of the check-in mentions nobody here.
    """
    if not isinstance(text, str):
        return ""
    text = _CONTROL.sub("", text).strip()[:MAX_TEXT]
    return _HANDLE.sub("＠", text)


@dataclass(frozen=True)
class Venue:
    """A place of a visit, as the source names it."""

    key: str
    name: str
    latitude: float | None = None
    longitude: float | None = None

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
    NO_NAME = "no_name"
    ERROR = "error"
    NOT_SEARCHED = "not_searched"


@dataclass(frozen=True)
class Resolution:
    found: Found
    place: Place | None = None


class Pacer:
    """Lets ``wait`` return at most once in ``interval`` seconds."""

    def __init__(
        self,
        interval: float = REQUEST_INTERVAL,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.interval = interval
        self.clock = clock
        self.sleep = sleep
        self._last: float | None = None

    def wait(self) -> None:
        now = self.clock()
        if self._last is not None:
            delay = self._last + self.interval - now
            if delay > 0:
                self.sleep(delay)
                now = self._last + self.interval
        self._last = now


def place_search_on() -> bool:
    """Whether a venue not in the catalog may be searched on Photon."""
    return bool(photon_url()) and any(
        s is OpenStreetMap for s in SiteManager.get_sites_for_search()
    )


def _place_names(place: Place) -> list[str]:
    names = [place.display_title, place.title or ""]
    names += [
        t.get("text") or "" for t in place.localized_title or [] if isinstance(t, dict)
    ]
    return [n for n in names if n]


@dataclass
class PlaceResolver:
    """Finds the place of the catalog for each venue, once per venue."""

    owner: APIdentity
    pacer: Pacer = field(default_factory=Pacer)
    max_lookups: int = MAX_LOOKUPS
    lookups: int = 0
    failures_in_a_row: int = 0
    _cache: dict[str, Resolution] = field(default_factory=dict)
    _known: dict[int, Place] | None = None

    def __post_init__(self) -> None:
        self.search_on = place_search_on()
        self.fetch_on = bool(nominatim_url())

    def resolve(self, venue: Venue) -> Resolution:
        if venue.key not in self._cache:
            try:
                resolution = self._resolve(venue)
            except Exception as e:
                # the error may hold the venue, so only its type is logged
                logger.error(f"finding the place of a visit failed: {type(e).__name__}")
                resolution = Resolution(Found.ERROR)
            self._cache[venue.key] = resolution
        return self._cache[venue.key]

    def checked_in(self, place: Place) -> None:
        """Tell that the member now has a check-in at ``place``."""
        if self._known is not None:
            self._known[place.pk] = place

    def _resolve(self, venue: Venue) -> Resolution:
        if not name_keys(venue.name):
            return Resolution(Found.NO_NAME)
        if not venue.has_point:
            place = self._known_place(venue.name)
            return (
                Resolution(Found.PLACE, place) if place else Resolution(Found.NOT_FOUND)
            )
        place = self._catalog_place(venue)
        if place:
            return Resolution(Found.PLACE, place)
        if not self.search_on:
            return Resolution(Found.NOT_FOUND)
        return self._search(venue)

    def _known_place(self, name: str) -> Place | None:
        if self._known is None:
            ids = Checkin.objects.filter(owner=self.owner).values("item_id")
            self._known = {
                p.pk: p
                for p in Place.objects.filter(
                    pk__in=ids, is_deleted=False, merged_to_item__isnull=True
                )
            }
        found = [p for p in self._known.values() if names_match(name, _place_names(p))]
        return found[0] if len(found) == 1 else None

    def _catalog_place(self, venue: Venue) -> Place | None:
        assert venue.latitude is not None and venue.longitude is not None
        for place in Place.nearby(
            venue.latitude,
            venue.longitude,
            MATCH_RADIUS_M,
            NEARBY_LIMIT_MAX,
            kinds=POINT_KINDS,
        ):
            if names_match(venue.name, _place_names(place)):
                return place
        return None

    @staticmethod
    def _cache_key(venue: Venue) -> str:
        assert venue.latitude is not None and venue.longitude is not None
        # Photon names its results in the language asked for
        lang = (get_language() or "").split("-")[0]
        seed = f"{lang}|{venue.name}|{venue.latitude:.3f}|{venue.longitude:.3f}"
        return "checkin_import:photon:" + hashlib.sha256(seed.encode()).hexdigest()

    def _search(self, venue: Venue) -> Resolution:
        assert venue.latitude is not None and venue.longitude is not None
        key = self._cache_key(venue)
        cached = cache.get(key)
        if cached is not None:
            candidates = [PhotonPlace(**c) for c in cached]
        else:
            if self.failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                return Resolution(Found.ERROR)
            if self.lookups >= self.max_lookups:
                return Resolution(Found.NOT_SEARCHED)
            self.lookups += 1
            self.pacer.wait()
            # the slot Nominatim lookups take too, so that imports of all
            # members together ask one of the two at most once a second
            nominatim_limiter.acquire()
            try:
                candidates = OpenStreetMap.venue_search(
                    venue.name, venue.latitude, venue.longitude, SEARCH_SIZE
                )
            except Exception as e:
                self.failures_in_a_row += 1
                logger.warning(f"place search of an import failed: {type(e).__name__}")
                return Resolution(Found.ERROR)
            self.failures_in_a_row = 0
            cache.set(key, [asdict(c) for c in candidates], SEARCH_CACHE_TTL)
        lat, lon = venue.latitude, venue.longitude
        near = sorted(
            (distance_m(lat, lon, c.latitude, c.longitude), i, c)
            for i, c in enumerate(candidates)
        )
        for d, _i, candidate in near:
            if d > SEARCH_RADIUS_M:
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
            if not self.fetch_on:
                return Resolution(Found.NOT_FOUND)
            self.pacer.wait()
            try:
                site.get_resource_ready()
            except Exception as e:
                logger.warning(f"place lookup of an import failed: {type(e).__name__}")
                return Resolution(Found.ERROR)
            item = site.get_item()
            if item is None:
                return Resolution(Found.ERROR)
        item = item.final_item
        if not isinstance(item, Place) or item.is_deleted:
            return Resolution(Found.NOT_FOUND)
        return Resolution(Found.PLACE, item)


class CheckinSourceError(TaskCancelled):
    """A file or a repository that cannot be read: the task fails with the
    message it has, and nothing is reported as an error."""


def _median_point(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    if not points:
        return None
    return statistics.median(p[0] for p in points), statistics.median(
        p[1] for p in points
    )


def group_venues(visits: list[Visit]) -> None:
    """Give the visits of one venue one point: the median of their points,
    as a source may tell where the member stood rather than the venue."""
    points: dict[str, list[tuple[float, float]]] = {}
    for v in visits:
        if v.venue.latitude is not None and v.venue.longitude is not None:
            points.setdefault(v.venue.key, []).append(
                (v.venue.latitude, v.venue.longitude)
            )
    venues: dict[str, Venue] = {}
    for v in visits:
        venue = venues.get(v.venue.key)
        if venue is None:
            point = _median_point(points.get(v.venue.key, []))
            venue = Venue(
                v.venue.key,
                v.venue.name,
                point[0] if point else None,
                point[1] if point else None,
            )
            venues[v.venue.key] = venue
        v.venue = venue


@dataclass
class _Unresolved:
    name: str
    latitude: float | None
    longitude: float | None
    found: Found
    first: datetime.date
    last: datetime.date
    count: int = 1


class CheckinImportMixin(_ImporterBase):
    """The run of an import of check-ins; the importer reads the visits.

    Each visit becomes a check-in with a post, as one made on this site, but
    the post is never delivered: it is made in the state after fan-out, as
    the Twitter importer does, so no follower or other server gets it. A
    visit already imported, with its ref in the metadata of a check-in, is
    skipped, as is one at the same place and time as another check-in of the
    member. A visit the member deleted is imported again.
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
        fresh = (
            Task.objects.filter(pk=self.pk).values_list("metadata", flat=True).first()
        )
        if fresh and fresh.get("phase") == "cancelled":
            raise TaskCancelled()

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

    def _note_unresolved(self, visit: Visit, found: Found) -> None:
        if self._unresolved is None:
            self._unresolved = {}
        day = visit.time.date()
        entry = self._unresolved.get(visit.venue.key)
        if entry is None:
            self._unresolved[visit.venue.key] = _Unresolved(
                visit.venue.name,
                visit.venue.latitude,
                visit.venue.longitude,
                found,
                day,
                day,
            )
            return
        entry.count += 1
        entry.first = min(entry.first, day)
        entry.last = max(entry.last, day)

    def _unresolved_lines(self) -> list[str]:
        reasons = {
            Found.NOT_FOUND: _("place not found"),
            Found.NO_NAME: _("no place name"),
            Found.ERROR: _("place search failed, import again later"),
            Found.NOT_SEARCHED: _("not searched yet, import again to continue"),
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
            where = (
                f"{e.latitude:.5f}, {e.longitude:.5f}"
                if e.latitude is not None and e.longitude is not None
                else _("no position")
            )
            name = e.name or _("no name")
            lines.append(f"{name} | {when} | {where} | {reasons[e.found]}")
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
        never delivered."""
        owner = self.user.identity
        with transaction.atomic():
            checkin = Checkin(
                owner=owner,
                item=place,
                content=visit.text,
                visibility=visibility,
                created_time=Checkin.visit_time(visit.time),
                metadata={IMPORT_REF_KEY: visit.ref},
            )
            checkin.save(post_when_save=False, index_when_save=False)
            checkin.mark_been_there()
            with transaction.atomic(using="takahe"):
                post = checkin.sync_to_timeline()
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
        if (
            Checkin.objects.filter(owner=self.user.identity)
            .filter(
                Q(**{f"metadata__{IMPORT_REF_KEY}": visit.ref})
                | Q(item=place, created_time=when)
            )
            .exists()
        ):
            # made since the import started, by another import that runs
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
        try:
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
            self.metadata["phase"] = "failed"
            self.message = str(e)
            self.save(update_fields=["metadata", "message"])
            raise
        visits.sort(key=lambda v: v.time)
        group_venues(visits)
        owner = self.user.identity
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
        for visit in visits:
            result, checkin = self.import_visit(visit, resolver, imported, instants)
            if checkin:
                pending.append(checkin)
                if len(pending) >= INDEX_BATCH:
                    self._index(pending)
                    pending = []
            self.progress(result)
        self._index(pending)
        notes: list[str] = []
        if not resolver.search_on:
            notes.append(
                _(
                    "This server does not search OpenStreetMap, so only places already in the catalog were found."
                )
            )
        if any(
            e.found == Found.NOT_SEARCHED for e in (self._unresolved or {}).values()
        ):
            notes.append(
                _(
                    "Some places were not searched, as one import searches at most {count}: import again to continue."
                ).format(count=resolver.max_lookups)
            )
        self.metadata["notes"] = [*self.metadata.get("notes", []), *notes]
        self.metadata["phase"] = "done"
        self._save_progress(force=True)
