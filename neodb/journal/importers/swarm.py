"""Import check-ins from the data export of Foursquare Swarm.

The export is a zip with ``checkins1.json``, ``checkins2.json`` and so on
(older ones have one ``checkins.json``), next to photos, tips, lists and the
like, which are not read. Each check-in file is ``{"count": n, "items":
[...]}``. A check-in has ``id``; ``createdAt``, a UTC time such as
``2024-11-14 05:00:09.000000`` (a number of seconds in old exports);
``timeZoneOffset``, the local zone in minutes; ``venue`` with ``id``,
``name`` and ``url``; ``shout``, its text; ``visibility`` (public, friends,
closeFriends or private); and in most exports ``lat`` and ``lng``.

The zip is read in memory, never extracted, and only the check-in files at
its top or in one folder are opened.
"""

import datetime
import json
import posixpath
import re
import zipfile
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
    plain_text,
)

_CHECKIN_FILE = re.compile(r"^checkins\d*\.json$", re.IGNORECASE)
# a zip holds photos too, so its members are many
MAX_ZIP_MEMBERS = 100_000
MAX_CHECKIN_FILES = 100
# uncompressed size of one check-in file
MAX_CHECKIN_FILE_SIZE = 64 * 1024 * 1024
# a zone offset beyond this is not one
_MAX_OFFSET_MINUTES = 18 * 60

_VISIBILITY = {
    "public": VisibilityType.Public,
    "friends": VisibilityType.Follower_Only,
    "closefriends": VisibilityType.Private,
    "private": VisibilityType.Private,
}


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
    """The check-in files of an export, in name order.

    Raises CheckinSourceError for a zip that names a file outside it, has
    too many files, or has a check-in file that is too large.
    """
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_MEMBERS:
        raise CheckinSourceError(_("The zip file has too many files."))
    found = []
    for info in infos:
        if _unsafe_name(info.filename):
            raise CheckinSourceError(_("The zip file names a file outside of it."))
        if info.is_dir() or not _CHECKIN_FILE.match(posixpath.basename(info.filename)):
            continue
        if info.filename.count("/") > 1:
            continue
        if info.file_size > MAX_CHECKIN_FILE_SIZE:
            raise CheckinSourceError(
                _("{name} is too large.").format(name=info.filename)
            )
        found.append(info)
    if len(found) > MAX_CHECKIN_FILES:
        raise CheckinSourceError(_("The zip file has too many check-in files."))

    def order(info: zipfile.ZipInfo) -> tuple[str, int]:
        number = re.sub(r"\D", "", posixpath.basename(info.filename))
        return posixpath.dirname(info.filename), int(number) if number else 0

    return sorted(found, key=order)


def _items(raw: bytes, name: str) -> list[Any]:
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
    dt: datetime.datetime | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            dt = datetime.datetime.fromtimestamp(value, datetime.UTC)
        except OverflowError, OSError, ValueError:
            return None
    elif isinstance(value, str) and value.strip():
        try:
            dt = parse_datetime(value.strip())
        except ValueError:
            return None
        if dt is not None and dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
    if dt is None:
        return None
    if (
        isinstance(offset, int)
        and not isinstance(offset, bool)
        and abs(offset) <= _MAX_OFFSET_MINUTES
    ):
        dt = dt.astimezone(datetime.timezone(datetime.timedelta(minutes=offset)))
    return dt


def _text(value: Any, limit: int = 500) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def parse_checkin(item: Any) -> Visit | None:
    """A visit from one item of a check-in file.

    None for an item that is not a check-in. Raises ValueError for a
    check-in without an id or a time.
    """
    if not isinstance(item, dict):
        raise ValueError("not an object")
    kind = item.get("type")
    if isinstance(kind, str) and kind.lower() != "checkin":
        return None
    checkin_id = _text(item.get("id"), 100)
    if not checkin_id:
        raise ValueError("no id")
    when = parse_time(item.get("createdAt"), item.get("timeZoneOffset"))
    if when is None:
        raise ValueError("no time")
    venue = item.get("venue") if isinstance(item.get("venue"), dict) else {}
    assert isinstance(venue, dict)
    name = _text(venue.get("name"))
    venue_id = _text(venue.get("id"), 100)
    point = coerce_coordinates(item.get("lat"), item.get("lng"))
    if point is None:
        location = venue.get("location")
        if isinstance(location, dict):
            point = coerce_coordinates(location.get("lat"), location.get("lng"))
    if point == (0.0, 0.0):
        point = None
    visibility = _VISIBILITY.get(_text(item.get("visibility")).lower(), 0)
    if item.get("private") is True:
        visibility = VisibilityType.Private
    if venue_id:
        key = f"swarm:{venue_id}"
    elif name and point:
        # one name may be a chain with venues in many cities
        key = f"swarm-name:{name}|{point[0]:.2f},{point[1]:.2f}"
    else:
        key = f"swarm-visit:{checkin_id}"
    return Visit(
        ref=f"swarm:{checkin_id}",
        time=when,
        venue=Venue(
            key=key,
            name=name,
            latitude=point[0] if point else None,
            longitude=point[1] if point else None,
        ),
        text=plain_text(item.get("shout")),
        visibility=int(visibility),
    )


def read_export(path: str) -> tuple[list[Visit], int]:
    """The visits of an export zip or of one check-in file, and the number
    of check-ins that could not be read."""
    raw_files: list[tuple[str, list[Any]]] = []
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            members = checkin_members(zf)
            if not members:
                raise CheckinSourceError(_("The zip file has no check-in files."))
            for info in members:
                with zf.open(info) as f:
                    raw = f.read(MAX_CHECKIN_FILE_SIZE + 1)
                if len(raw) > MAX_CHECKIN_FILE_SIZE:
                    raise CheckinSourceError(
                        _("{name} is too large.").format(name=info.filename)
                    )
                raw_files.append((info.filename, _items(raw, info.filename)))
    else:
        with open(path, "rb") as f:
            raw = f.read(MAX_CHECKIN_FILE_SIZE + 1)
        if len(raw) > MAX_CHECKIN_FILE_SIZE:
            raise CheckinSourceError(_("The file is too large."))
        raw_files.append(("checkins.json", _items(raw, "checkins.json")))
    if sum(len(items) for _name, items in raw_files) > MAX_VISITS:
        raise CheckinSourceError(
            _("The export has more than {count} check-ins.").format(count=MAX_VISITS)
        )
    visits: list[Visit] = []
    bad = 0
    seen: set[str] = set()
    for _name, items in raw_files:
        for item in items:
            try:
                visit = parse_checkin(item)
            except ValueError:
                bad += 1
                continue
            if visit and visit.ref not in seen:
                seen.add(visit.ref)
                visits.append(visit)
    return visits, bad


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
        visits, bad = read_export(self.local_path())
        self.metadata["failed"] += bad
        self.metadata["processed"] += bad
        if bad:
            self.metadata["failed_items"].append(
                ngettext(
                    "{count} check-in in the file has no id or time.",
                    "{count} check-ins in the file have no id or time.",
                    bad,
                ).format(count=bad)
            )
        return visits
