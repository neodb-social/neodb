"""Import check-ins from the data export of Foursquare Swarm.

The export is a zip with ``checkins1.json``, ``checkins2.json`` and so on
(older ones have one ``checkins.json``), at its top or in a folder, next to
photos, tips, lists, CSV copies and the like, which are not read. Each
check-in file is ``{"count": n, "items": [...]}``. A check-in has ``id``;
``createdAt``, a UTC time such as ``2024-11-14 05:00:09.000000`` (whole
seconds in exports of 2019); ``timeZoneOffset``, minutes east of UTC;
``type``, where ``venueless`` and ``shout`` have no venue; ``venue`` with
``id``, ``name`` and ``url``; ``shout``, its text; ``visibility`` (public,
friends, closeFriends or private) or ``private``; and, in exports made after
December 2024, ``lat``, ``lng`` and ``hacc``.

``lat`` and ``lng`` are where the phone was, ``hacc`` how sure it was, in
metres. They are used in memory only, to find the place of the venue near
them (checkin.phone_venue), go to Photon only rounded to 2 decimals, and are
kept nowhere: not in a check-in, the task, a cache, a log line or an error.
Nor is ``canonicalUrl``, a token that shares the check-in, or ``url``
kept: a check-in keeps ``swarm:<id>`` of its visit, and the places found
are kept by ``swarm:<id>`` of the venue.

The zip is read in memory, never extracted, and only its check-in files are
opened.
"""

import datetime
import json
import posixpath
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import Any

from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from catalog.models.place import coerce_coordinates
from journal.models.common import VisibilityType

from .base import BaseImporter
from .checkin import (
    MAX_VISITS,
    CheckinImportMixin,
    CheckinSourceError,
    Venue,
    Visit,
    phone_venue,
    plain_text,
    source_name,
    source_text,
)

_CHECKIN_FILE = re.compile(r"^checkins\d*\.json$", re.IGNORECASE)
# a zip holds photos too, so its members are many
MAX_ZIP_MEMBERS = 100_000
MAX_CHECKIN_FILES = 100
# uncompressed size of one check-in file, and of all of them; older exports
# put all the check-ins of a long history in one checkins.json
MAX_CHECKIN_FILE_SIZE = 32 * 1024 * 1024
MAX_CHECKIN_TOTAL_SIZE = 256 * 1024 * 1024
# JSON objects of one check-in file, counted as "{" before it is parsed. A
# check-in has about 5 to 10 objects (it, its venue, its comments and so
# on), so MAX_VISITS of them stay far below this; a file of "[{},{},...]"
# is refused before it becomes millions of Python dicts, each of some
# hundred bytes in memory.
MAX_OBJECTS_PER_FILE = 2_000_000
# a zone offset beyond this is not one
_MAX_OFFSET_MINUTES = 18 * 60
_NO_VENUE_TYPES = frozenset({"venueless", "shout"})
_VENUE_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
_VENUE_PAGE = re.compile(
    r"^https?://(?:www\.)?foursquare\.com/v/(?:[^/?#]+/)?([0-9A-Za-z_-]{1,64})/?$",
    re.IGNORECASE,
)
# what an unreadable zip raises
_ZIP_ERRORS = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    NotImplementedError,
    RuntimeError,
    EOFError,
    OSError,
    zlib.error,
)

_VISIBILITY = {
    "public": VisibilityType.Public,
    "friends": VisibilityType.Follower_Only,
    "closefriends": VisibilityType.Private,
    "private": VisibilityType.Private,
}


def _is_venue_page(url: str, venue_id: str) -> bool:
    """Whether ``url`` is the page of the venue on Foursquare."""
    match = _VENUE_PAGE.match(url.strip())
    return bool(match) and match.group(1) == venue_id


def _unsafe_name(name: str) -> bool:
    parts = name.split("/")
    return (
        name.startswith("/")
        or "\\" in name
        or "\x00" in name
        or ".." in parts
        or bool(re.match(r"^[A-Za-z]:", name))
    )


def checkin_members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """The check-in files of an export, at any depth, in name order.

    Raises CheckinSourceError for a zip that names a file outside it, has
    too many files, or has check-in files that are too large.
    """
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_MEMBERS:
        raise CheckinSourceError(_("The zip file has too many files."))
    found = []
    total = 0
    for info in infos:
        if _unsafe_name(info.filename):
            raise CheckinSourceError(_("The zip file names a file outside of it."))
        if info.is_dir() or not _CHECKIN_FILE.match(posixpath.basename(info.filename)):
            continue
        if info.file_size > MAX_CHECKIN_FILE_SIZE:
            raise CheckinSourceError(
                _("{name} is too large.").format(name=info.filename)
            )
        total += info.file_size
        found.append(info)
    if len(found) > MAX_CHECKIN_FILES:
        raise CheckinSourceError(_("The zip file has too many check-in files."))
    if total > MAX_CHECKIN_TOTAL_SIZE:
        raise CheckinSourceError(_("The check-in files in the zip file are too large."))

    def order(info: zipfile.ZipInfo) -> tuple[str, int]:
        number = re.sub(r"\D", "", posixpath.basename(info.filename))
        return posixpath.dirname(info.filename), int(number) if number else 0

    return sorted(found, key=order)


def _items(raw: bytes, name: str) -> list[Any]:
    if raw.count(b"{") > MAX_OBJECTS_PER_FILE:
        raise CheckinSourceError(
            _("{name} holds too many objects to be a check-in file.").format(name=name)
        )
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        raise CheckinSourceError(_("{name} is not valid JSON.").format(name=name))
    if isinstance(data, dict):
        data = data.get("items")
    if not isinstance(data, list):
        raise CheckinSourceError(
            _("{name} is not a list of check-ins.").format(name=name)
        )
    return data


def parse_time(value: Any, offset: Any) -> datetime.datetime | None:
    """The time of a check-in, aware and in its local zone when known."""
    try:
        dt: datetime.datetime | None = None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            dt = datetime.datetime.fromtimestamp(value, datetime.UTC)
        elif isinstance(value, str) and value.strip():
            dt = parse_datetime(value.strip())
            if dt is not None and dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.UTC)
        if dt is None:
            return None
        if (
            isinstance(offset, int)
            and not isinstance(offset, bool)
            and abs(offset) <= _MAX_OFFSET_MINUTES
        ):
            # a time near year 1 or 9999 has no local time in some zones
            dt = dt.astimezone(datetime.timezone(datetime.timedelta(minutes=offset)))
        return dt
    except OverflowError, OSError, ValueError:
        return None


def _visibility(item: dict[str, Any]) -> int:
    """The narrowest visibility the check-in asks for: one marked private,
    or with a visibility not known here, is private; one with none leaves it
    to the form."""
    if item.get("private") is True:
        return VisibilityType.Private
    value = item.get("visibility")
    if value is None:
        return VisibilityType.Public
    if not isinstance(value, str):
        return VisibilityType.Private
    return _VISIBILITY.get(value.strip().lower(), VisibilityType.Private)


def _accuracy(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if 0 <= value < 1e6 else 0.0


def parse_checkin(item: Any) -> Visit | None:
    """A visit from one item of a check-in file.

    None for a check-in with no venue. Raises ValueError for an item that is
    not a check-in, or one without an id or a time.
    """
    if not isinstance(item, dict):
        raise ValueError("not an object")
    kind = item.get("type")
    venue = item.get("venue")
    if (
        isinstance(kind, str) and kind.strip().lower() in _NO_VENUE_TYPES
    ) or not isinstance(venue, dict):
        return None
    checkin_id = source_text(item.get("id"), 100)
    if not checkin_id:
        raise ValueError("no id")
    when = parse_time(item.get("createdAt"), item.get("timeZoneOffset"))
    if when is None:
        raise ValueError("no time")
    name = source_name(venue.get("name"))
    venue_id = source_text(venue.get("id"), 100)
    if not _VENUE_ID.fullmatch(venue_id):
        venue_id = ""
    if not name and not venue_id:
        return None
    point = coerce_coordinates(item.get("lat"), item.get("lng"))
    # where the phone was, or else the point of the venue itself
    fields: dict[str, Any] = phone_venue(_accuracy(item.get("hacc")))
    if point is None:
        location = venue.get("location")
        if isinstance(location, dict):
            point = coerce_coordinates(location.get("lat"), location.get("lng"))
            fields = {}
    if point == (0.0, 0.0):
        point = None
    url = venue.get("url")
    link = (
        f"https://foursquare.com/v/{venue_id}"
        if venue_id and isinstance(url, str) and _is_venue_page(url, venue_id)
        else ""
    )
    return Visit(
        ref=f"swarm:{checkin_id}",
        time=when,
        venue=Venue(
            key=f"swarm:{venue_id}" if venue_id else f"swarm-visit:{checkin_id}",
            name=name,
            latitude=point[0] if point else None,
            longitude=point[1] if point else None,
            cache_key=f"swarm:{venue_id}" if venue_id else None,
            link=link,
            **fields,
        ),
        text=plain_text(item.get("shout")),
        visibility=_visibility(item),
    )


@dataclass
class Export:
    """What an export holds: its visits, and the check-ins it could not
    read or that have no venue."""

    visits: list[Visit] = field(default_factory=list)
    bad: int = 0
    no_venue: int = 0
    _count: int = 0
    _seen: set[str] = field(default_factory=set)

    def add(self, items: list[Any]) -> None:
        self._count += len(items)
        if self._count > MAX_VISITS:
            raise CheckinSourceError(
                _("The export has more than {count} check-ins.").format(
                    count=MAX_VISITS
                )
            )
        for item in items:
            try:
                visit = parse_checkin(item)
            except ValueError:
                self.bad += 1
                continue
            if visit is None:
                self.no_venue += 1
            elif visit.ref not in self._seen:
                self._seen.add(visit.ref)
                self.visits.append(visit)


def _read_zip(path: str, export: Export) -> None:
    with zipfile.ZipFile(path) as zf:
        members = checkin_members(zf)
        if not members:
            raise CheckinSourceError(_("The zip file has no check-in files."))
        total = 0
        for info in members:
            with zf.open(info) as f:
                raw = f.read(MAX_CHECKIN_FILE_SIZE + 1)
            total += len(raw)
            if len(raw) > MAX_CHECKIN_FILE_SIZE:
                raise CheckinSourceError(
                    _("{name} is too large.").format(name=info.filename)
                )
            if total > MAX_CHECKIN_TOTAL_SIZE:
                raise CheckinSourceError(
                    _("The check-in files in the zip file are too large.")
                )
            # each file is read into visits before the next one is opened
            export.add(_items(raw, info.filename))
            del raw


def read_export(path: str) -> Export:
    """The visits of an export zip or of one check-in file."""
    export = Export()
    try:
        if zipfile.is_zipfile(path):
            _read_zip(path, export)
            return export
        with open(path, "rb") as f:
            raw = f.read(MAX_CHECKIN_FILE_SIZE + 1)
    except CheckinSourceError:
        raise
    except _ZIP_ERRORS:
        raise CheckinSourceError(_("The file cannot be read."))
    if len(raw) > MAX_CHECKIN_FILE_SIZE:
        raise CheckinSourceError(_("The file is too large."))
    export.add(_items(raw, "checkins.json"))
    return export


class SwarmImporter(CheckinImportMixin, BaseImporter):
    """Import the check-ins of a Foursquare Swarm export (see the module)."""

    class Meta:
        app_label = "journal"  # workaround bug in TypedModel

    @classmethod
    def validate_file(cls, uploaded_file) -> bool:
        if not uploaded_file:
            return False
        try:
            if zipfile.is_zipfile(uploaded_file):
                uploaded_file.seek(0)
                with zipfile.ZipFile(uploaded_file) as zf:
                    return bool(checkin_members(zf))
            uploaded_file.seek(0)
            head = uploaded_file.read(64).removeprefix(b"\xef\xbb\xbf").lstrip()
            return head[:1] in (b"{", b"[")
        except Exception:
            return False
        finally:
            try:
                uploaded_file.seek(0)
            except Exception:
                pass

    def read_visits(self) -> list[Visit]:
        export = read_export(self.local_path())
        m = self.metadata
        m["failed"] += export.bad
        m["skipped"] += export.no_venue
        m["processed"] += export.bad + export.no_venue
        if export.bad:
            m["failed_items"].append(
                ngettext(
                    "{count} check-in in the file has no id or time.",
                    "{count} check-ins in the file have no id or time.",
                    export.bad,
                ).format(count=export.bad)
            )
        if export.no_venue:
            m["notes"].append(
                ngettext(
                    "{count} check-in has no venue and was skipped.",
                    "{count} check-ins have no venue and were skipped.",
                    export.no_venue,
                ).format(count=export.no_venue)
            )
        return export.visits
