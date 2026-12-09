"""Import check-ins from Anchor (dropanchor.app), an app on ATProto.

Anchor keeps each check-in as an ``app.dropanchor.checkin`` record, keyed by
a TID, in the repository of its member. The published lexicon has ``text``
(at most 3000 characters), ``createdAt``, ``address`` (``name``, ``street``,
``locality``, ``region``, ``postalCode``, ``country``), ``geo``
(``latitude`` and ``longitude`` as strings) and, optionally, ``fsq``
(``fsqPlaceId``), ``image`` and ``category``. Older records have
``coordinates`` in place of ``geo``, at times with numbers, and an
``addressRef``, a strong ref to a ``community.lexicon.location.address``
record in the same repository, in place of ``address``.

Only the repository of the ATProto account linked to the member is read, by
its DID, never one named by a handle that a member types, so nobody imports
the visits of another person. It is read with an unauthenticated
``com.atproto.repo.listRecords`` on its PDS, page by page.
"""

import datetime
import logging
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
    MAX_VISITS,
    CheckinImportMixin,
    CheckinSourceError,
    Venue,
    Visit,
    plain_text,
)

logger = logging.getLogger(__name__)

CHECKIN_COLLECTION = "app.dropanchor.checkin"
ADDRESS_COLLECTION = "community.lexicon.location.address"
PAGE_SIZE = 100
# pages of one collection; with PAGE_SIZE this holds MAX_VISITS records
MAX_PAGES = MAX_VISITS // PAGE_SIZE
REQUEST_TIMEOUT = 30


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


def get_json(url: str, params: dict[str, Any]) -> dict[str, Any]:
    response = httpx.get(
        url,
        params=params,
        headers={
            "User-Agent": settings.NEODB_USER_AGENT,
            "Accept": "application/json",
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("unexpected answer")
    return data


def list_records(pds: str, did: str, collection: str) -> list[dict[str, Any]]:
    """The records of a collection in a repository, at most MAX_VISITS.

    A repository without the collection has none. Raises CheckinSourceError
    for more records than that, and the error of the request for a failed
    one.
    """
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
        data = get_json(f"{pds}/xrpc/com.atproto.repo.listRecords", params)
        page = data.get("records")
        if not isinstance(page, list):
            raise ValueError("unexpected answer")
        records += [r for r in page if isinstance(r, dict)]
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


def _text(value: Any, limit: int = 500) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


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


def parse_record(
    record: dict[str, Any], did: str, addresses: dict[str, dict[str, Any]]
) -> Visit:
    """A visit from an ``app.dropanchor.checkin`` record of ``did``.

    Raises ValueError for a record that is not one, or has no time.
    """
    uri = record.get("uri")
    value = record.get("value")
    if (
        not isinstance(uri, str)
        or not uri.startswith(f"at://{did}/{CHECKIN_COLLECTION}/")
        or not isinstance(value, dict)
    ):
        raise ValueError("not a check-in of this repository")
    when = parse_time(value.get("createdAt"))
    if when is None:
        raise ValueError("no time")
    geo = _dict(value.get("geo")) or _dict(value.get("coordinates"))
    point = coerce_coordinates(geo.get("latitude"), geo.get("longitude"))
    address = _dict(value.get("address"))
    if not address:
        ref = _dict(value.get("addressRef")).get("uri")
        if isinstance(ref, str) and ref.startswith(f"at://{did}/"):
            address = addresses.get(ref, {})
    fsq = _dict(value.get("fsq"))
    name = next(
        (n for n in (_text(d.get("name")) for d in (address, geo, fsq)) if n), ""
    )
    fsq_id = _text(fsq.get("fsqPlaceId"), 100)
    if fsq_id:
        key = f"fsq:{fsq_id}"
    elif name and point:
        key = f"anchor:{name}|{point[0]:.4f},{point[1]:.4f}"
    else:
        key = f"anchor-visit:{uri}"
    return Visit(
        ref=uri,
        time=when,
        venue=Venue(
            key=key,
            name=name,
            latitude=point[0] if point else None,
            longitude=point[1] if point else None,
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
    """Import the check-ins in the repository of the linked ATProto account
    (see the module)."""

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
        try:
            records = list_records(pds, did, CHECKIN_COLLECTION)
            addresses: dict[str, dict[str, Any]] = {}
            if _needs_addresses(records):
                for r in list_records(pds, did, ADDRESS_COLLECTION):
                    if isinstance(r.get("uri"), str) and isinstance(
                        r.get("value"), dict
                    ):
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
