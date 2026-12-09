"""Import check-ins from Anchor (dropanchor.app), an app on ATProto.

Anchor closed in April 2026: its repositories are archived and its domain
is for sale. This import reads the check-ins that remain in the member's own
ATProto repository. Its lexicon may no longer be served, so
the shapes of its records are pinned here, as Anchor published them, and
nothing is resolved at run time.

A record of ``app.dropanchor.checkin`` has ``createdAt``, the time of the
visit (its key, a TID, is not), and ``text``, which may be "". Its venue
comes in one of three shapes, and any key may be missing:

1. ``geo`` (``latitude`` and ``longitude`` as strings), ``address``
   (``name``, ``street``, ``locality``, ``region``, ``postalCode``,
   ``country``) and at times ``fsq`` (``fsqPlaceId``, ``name``,
   ``latitude``, ``longitude``), ``image`` and ``category``;
2. older records: ``coordinates`` (strings or numbers) and ``addressRef``,
   a strong ref to a ``community.lexicon.location.address`` record, which
   is read only from the same repository;
3. older records: ``locations``, a list of such geo and address objects.

The name of the venue is ``address.name``, else ``fsq.name``, else
``geo.name``. Its point is that of ``geo``, else of ``fsq``: the point of
the venue, not of the member, so it is matched as one (checkin.Venue) and
goes to Photon rounded to 3 decimals.

Only the repository of the ATProto account linked to the member is read, by
its DID, never one named by a handle that a member types, so nobody imports
the visits of another person. It is read with an unauthenticated
``com.atproto.repo.listRecords`` on its PDS, page by page; a page is read as
a stream of at most PAGE_BYTES in at most REQUEST_SECONDS, and no redirect
is followed. All the pages of one import, the addresses too, may hold at
most READ_BYTES and take at most READ_SECONDS, and only the keys that the
import reads are kept of each record.
"""

import datetime
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from atproto_identity.did.resolver import DidResolver
from django.conf import settings
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from catalog.models.place import coerce_coordinates
from common.validators import is_valid_url

from .base import BaseImporter
from .checkin import (
    MAX_NAME,
    MAX_TEXT,
    MAX_VISITS,
    CheckinImportMixin,
    CheckinSourceError,
    Venue,
    Visit,
    full_key,
    plain_text,
    source_name,
)

logger = logging.getLogger(__name__)

CHECKIN_COLLECTION = "app.dropanchor.checkin"
ADDRESS_COLLECTION = "community.lexicon.location.address"
PAGE_SIZE = 100
# pages of one collection; with PAGE_SIZE this holds MAX_VISITS records
MAX_PAGES = MAX_VISITS // PAGE_SIZE
# bytes of one page, and seconds to read it, so that a slow or hostile PDS
# holds no worker for long
PAGE_BYTES = 8 * 1024 * 1024
REQUEST_SECONDS = 60
REQUEST_TIMEOUT = 15
# bytes, and seconds, of all that one import reads from the repository, the
# addresses too, so that a large or slow PDS holds no worker and no memory
# for long
READ_BYTES = 64 * 1024 * 1024
READ_SECONDS = 10 * 60
# keys kept of a record and of the places in it; the rest is dropped as each
# page is read
_CHECKIN_KEYS = (
    "createdAt",
    "text",
    "geo",
    "coordinates",
    "address",
    "addressRef",
    "fsq",
    "locations",
)
_PLACE_KEYS = (
    "$type",
    "name",
    "latitude",
    "longitude",
    "uri",
    "fsqPlaceId",
    "street",
    "locality",
    "region",
    "postalCode",
    "country",
)
_MAX_LOCATIONS = 10
_MAX_URI = 2048
_ADDRESS_KEYS = ("street", "locality", "region", "postalCode", "country")
# the characters of an ATProto record key; the URI is kept as the ref of a
# check-in, so nothing else may be in it
_RECORD_KEY = re.compile(r"[A-Za-z0-9._:~-]{1,512}")


def resolve_pds(did: str, fallback: str | None = None) -> str:
    """The PDS of a DID from its DID document, else ``fallback``."""
    pds = None
    try:
        doc = DidResolver(timeout=10).resolve(did)
        pds = doc.get_pds_endpoint() if doc else None
    except Exception as e:
        logger.warning(f"unable to resolve a DID for an import: {type(e).__name__}")
    pds = (pds or fallback or "").rstrip("/")
    if not pds or not is_valid_url(pds):
        raise CheckinSourceError(
            _("Unable to find the server of your ATProto account.")
        )
    return pds


@dataclass
class ReadBudget:
    """What is left of READ_BYTES and READ_SECONDS for one import."""

    bytes_left: int = field(default_factory=lambda: READ_BYTES)
    deadline: float = field(default_factory=lambda: time.monotonic() + READ_SECONDS)

    def spend(self, size: int) -> None:
        self.bytes_left -= size
        if self.bytes_left < 0:
            raise CheckinSourceError(
                _(
                    "Your ATProto repository holds more than {size} MB of records to read; one import reads at most that."
                ).format(size=READ_BYTES // (1024 * 1024))
            )

    def check_time(self) -> None:
        if time.monotonic() > self.deadline:
            raise CheckinSourceError(
                _(
                    "Reading your ATProto repository took more than {minutes} minutes. Try again later."
                ).format(minutes=READ_SECONDS // 60)
            )


def get_json(
    url: str, params: dict[str, Any], budget: ReadBudget | None = None
) -> dict[str, Any]:
    """The JSON object a GET of ``url`` answers, read as a stream of at most
    PAGE_BYTES in at most REQUEST_SECONDS, and within ``budget``."""
    budget = budget or ReadBudget()
    budget.check_time()
    deadline = min(time.monotonic() + REQUEST_SECONDS, budget.deadline)
    chunks: list[bytes] = []
    size = 0
    with httpx.Client(timeout=REQUEST_TIMEOUT, follow_redirects=False) as client:
        with client.stream(
            "GET",
            url,
            params=params,
            headers={
                "User-Agent": settings.NEODB_USER_AGENT,
                "Accept": "application/json",
            },
        ) as response:
            response.raise_for_status()
            declared = response.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > PAGE_BYTES:
                raise ValueError("answer too large")
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > PAGE_BYTES:
                    raise ValueError("answer too large")
                budget.spend(len(chunk))
                if time.monotonic() > deadline:
                    budget.check_time()
                    raise TimeoutError("answer too slow")
                chunks.append(chunk)
    data = json.loads(b"".join(chunks))
    if not isinstance(data, dict):
        raise ValueError("unexpected answer")
    return data


def _scalar(value: Any, limit: int = MAX_NAME) -> Any:
    if isinstance(value, str):
        return value[:limit]
    return value if isinstance(value, (int, float)) else None


def _uri(value: Any) -> str | None:
    # a URI is matched whole, so a long one is dropped, never cut
    return value if isinstance(value, str) and len(value) <= _MAX_URI else None


def _slim_place(value: Any) -> Any:
    if not isinstance(value, dict):
        return None
    return {
        k: _uri(value[k]) if k == "uri" else _scalar(value[k])
        for k in _PLACE_KEYS
        if k in value
    }


def slim_checkin(record: Any) -> dict[str, Any] | None:
    """Of a check-in record, only what parse_record reads."""
    if not isinstance(record, dict):
        return None
    value = record.get("value")
    if isinstance(value, dict):
        kept: dict[str, Any] = {}
        for key in _CHECKIN_KEYS:
            if key not in value:
                continue
            item = value[key]
            if key == "text":
                kept[key] = item[:MAX_TEXT] if isinstance(item, str) else None
            elif key == "createdAt":
                kept[key] = _scalar(item)
            elif key == "locations":
                kept[key] = [
                    _slim_place(loc)
                    for loc in (item if isinstance(item, list) else [])[:_MAX_LOCATIONS]
                ]
            else:
                kept[key] = _slim_place(item)
        value = kept
    return {"uri": _uri(record.get("uri")), "value": value}


def slim_address(record: Any) -> dict[str, Any] | None:
    """Of an address record, its URI and name only."""
    if not isinstance(record, dict) or not isinstance(record.get("value"), dict):
        return None
    name = _scalar(record["value"].get("name"))
    return {"uri": _uri(record.get("uri")), "value": {"name": name}}


def list_records(
    pds: str,
    did: str,
    collection: str,
    budget: ReadBudget | None = None,
    keep: Callable[[Any], dict[str, Any] | None] = slim_checkin,
) -> list[dict[str, Any]]:
    """The records of a collection in a repository, at most MAX_VISITS,
    each as ``keep`` slims it.

    A repository without the collection has none. Paging stops at a page
    with no records or no cursor. Raises CheckinSourceError for more records
    than MAX_VISITS or beyond ``budget``, and the error of the request for a
    failed one.
    """
    budget = budget or ReadBudget()
    records: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    for _page in range(MAX_PAGES):
        params: dict[str, Any] = {
            "repo": did,
            "collection": collection,
            "limit": PAGE_SIZE,
        }
        if cursor:
            params["cursor"] = cursor
        data = get_json(f"{pds}/xrpc/com.atproto.repo.listRecords", params, budget)
        page = data.get("records")
        if not isinstance(page, list):
            raise ValueError("unexpected answer")
        records += [kept for r in page if (kept := keep(r)) is not None]
        if len(records) > MAX_VISITS:
            break
        cursor = data.get("cursor")
        if not page or not isinstance(cursor, str) or not cursor or cursor in seen:
            return records
        seen.add(cursor)
    raise CheckinSourceError(
        _("Your repository has more than {count} records of Anchor.").format(
            count=MAX_VISITS
        )
    )


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def parse_time(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.UTC)


def _point(d: dict[str, Any]) -> tuple[float, float] | None:
    point = coerce_coordinates(d.get("latitude"), d.get("longitude"))
    return None if point == (0.0, 0.0) else point


def _locations(value: dict[str, Any]) -> tuple[dict, dict, dict]:
    """The geo, address and fsq objects of a record of the third shape."""
    geo: dict[str, Any] = {}
    address: dict[str, Any] = {}
    fsq: dict[str, Any] = {}
    locations = value.get("locations")
    for loc in locations if isinstance(locations, list) else []:
        loc = _dict(loc)
        kind = loc.get("$type")
        kind = kind.rsplit(".", 1)[-1] if isinstance(kind, str) else ""
        if kind == "fsq" or "fsqPlaceId" in loc:
            fsq = fsq or loc
        elif kind == "address" or (not kind and any(k in loc for k in _ADDRESS_KEYS)):
            address = address or loc
        elif kind == "geo" or "latitude" in loc:
            geo = geo or loc
    return geo, address, fsq


def parse_record(
    record: dict[str, Any], did: str, addresses: dict[str, dict[str, Any]]
) -> Visit:
    """A visit from an ``app.dropanchor.checkin`` record of ``did``.

    Raises ValueError for a record that is not one, or has no time.
    """
    uri = record.get("uri")
    value = record.get("value")
    prefix = f"at://{did}/{CHECKIN_COLLECTION}/"
    if (
        not isinstance(uri, str)
        or not uri.startswith(prefix)
        or not _RECORD_KEY.fullmatch(uri[len(prefix) :])
        or not isinstance(value, dict)
    ):
        raise ValueError("not a check-in of this repository")
    when = parse_time(value.get("createdAt"))
    if when is None:
        raise ValueError("no time")
    geo, address, fsq = _locations(value)
    geo = _dict(value.get("geo")) or _dict(value.get("coordinates")) or geo
    address = _dict(value.get("address")) or address
    fsq = _dict(value.get("fsq")) or fsq
    if not address:
        ref = _dict(value.get("addressRef")).get("uri")
        if isinstance(ref, str) and ref.startswith(f"at://{did}/{ADDRESS_COLLECTION}/"):
            address = addresses.get(ref, {})
    point = _point(geo) or _point(fsq)
    name = next(
        (n for n in (source_name(d.get("name")) for d in (address, fsq, geo)) if n),
        "",
    )
    key = full_key(name)
    if key and point:
        # one name may be a chain with venues in many cities
        venue_key = f"anchor:{key}|{point[0]:.4f},{point[1]:.4f}"
        cache_key = venue_key
    else:
        venue_key = f"anchor-visit:{uri}"
        cache_key = None
    return Visit(
        ref=uri,
        time=when,
        venue=Venue(
            key=venue_key,
            name=name,
            latitude=point[0] if point else None,
            longitude=point[1] if point else None,
            cache_key=cache_key,
        ),
        text=plain_text(value.get("text")),
    )


def _needs_addresses(records: list[dict[str, Any]]) -> bool:
    return any(
        not _dict(_dict(r.get("value")).get("address"))
        and _dict(_dict(r.get("value")).get("addressRef"))
        for r in records
    )


class AnchorImporter(CheckinImportMixin, BaseImporter):
    """Import the check-ins that remain in the repository of the linked
    ATProto account (see the module)."""

    class Meta:
        app_label = "journal"  # workaround bug in TypedModel

    def read_visits(self) -> list[Visit]:
        account = self.user.bluesky
        did = self.metadata.get("did")
        if not account or not did or account.uid != did:
            raise CheckinSourceError(
                _("The ATProto account of this import is no longer linked.")
            )
        pds = resolve_pds(did, account.base_url)
        budget = ReadBudget()
        try:
            records = list_records(pds, did, CHECKIN_COLLECTION, budget)
            addresses: dict[str, dict[str, Any]] = {}
            if _needs_addresses(records):
                for r in list_records(
                    pds, did, ADDRESS_COLLECTION, budget, slim_address
                ):
                    if isinstance(r.get("uri"), str):
                        addresses[r["uri"]] = r["value"]
        except CheckinSourceError:
            raise
        except Exception as e:
            logger.warning(f"unable to read a repository to import: {type(e).__name__}")
            raise CheckinSourceError(
                _("Unable to read your ATProto repository. Try again later.")
            )
        visits: list[Visit] = []
        bad = 0
        for record in records:
            try:
                visits.append(parse_record(record, did, addresses))
            except ValueError:
                bad += 1
        self.metadata["failed"] += bad
        self.metadata["processed"] += bad
        if bad:
            self.metadata["failed_items"].append(
                ngettext(
                    "{count} record of Anchor could not be read.",
                    "{count} records of Anchor could not be read.",
                    bad,
                ).format(count=bad)
            )
        if not records:
            self.metadata["notes"].append(
                _("No check-ins of Anchor were found in your ATProto repository.")
            )
        return visits
