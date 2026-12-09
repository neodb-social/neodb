"""Builders for NeoDB-owned ATProto records published to a user's PDS.

These records live under the project-controlled ``net.neodb.*`` lexicon
namespace so other ATProto applications can read a user's NeoDB marks and
reviews (with ratings embedded) directly from their repository. The lexicon
definitions are documented under ``docs/lexicons/net/neodb/``.

Long-form pieces (reviews and articles) are additionally published as
``site.standard.document`` records (https://standard.site/) so generic
ATProto publishing apps can read them; see :func:`build_document`. Together
with the owner's ``site.standard.publication`` record (built by
``BlueskyAccount``), these back the enhanced publication card bsky.app
renders for crossposted long-form pieces via the skeet embed's
``associatedRefs``.

NeoDB catalog items are not themselves ATProto records, so a work is
referenced inline via :func:`build_subject` (NeoDB permalink, source URLs
and standardized identifiers) rather than a ``com.atproto.repo.strongRef``.

Events and the answers to them use the calendar lexicons of Lexicon
Community (https://lexicon.community), which event apps of the Atmosphere
read from every repository; see :func:`build_event_record` and
:func:`build_answer_record`.
"""

import hashlib
from datetime import datetime, time, timedelta
from datetime import timezone as dt_timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from django.conf import settings
from django.utils.text import Truncator

from catalog.models import IdealIdTypes
from catalog.models.place import normalize_country_code
from common.models import SiteConfig

if TYPE_CHECKING:
    from catalog.models import Item

    from .common import Piece
    from .event import Event

NAMESPACE = "net.neodb"
REVIEW_NSID = f"{NAMESPACE}.review"
MARK_NSID = f"{NAMESPACE}.mark"

# standard.site lexicon (https://standard.site/docs/lexicons/document) for
# long-form documents, plus the at.markpub.markdown convention carried in
# the document's open ``content`` union (https://markpub.at/)
DOCUMENT_NSID = "site.standard.document"
MARKPUB_MARKDOWN_NSID = "at.markpub.markdown"
MARKPUB_TEXT_NSID = "at.markpub.text"

EVENT_NSID = "community.lexicon.calendar.event"
RSVP_NSID = "community.lexicon.calendar.rsvp"
ADDRESS_NSID = "community.lexicon.location.address"
GEO_NSID = "community.lexicon.location.geo"
EVENT_URI_NSID = f"{EVENT_NSID}#uri"
EVENT_STATUS = {
    "confirmed": f"{EVENT_NSID}#scheduled",
    "tentative": f"{EVENT_NSID}#planned",
    "cancelled": f"{EVENT_NSID}#cancelled",
}
RSVP_STATUS = {
    "going": f"{RSVP_NSID}#going",
    "maybe": f"{RSVP_NSID}#interested",
    "declined": f"{RSVP_NSID}#notgoing",
}
# as much of the text as the .ics of the event carries
EVENT_DESCRIPTION_MAX_CHARS = 2000
# the event page of atmo.rsvp, as its own links give it
ATMO_RSVP_EVENT_URL = "https://atmo.rsvp/p/{did}/e/{rkey}"

RATING_MAX = 10

# the lexicon caps these fields in graphemes; enforcing the caps on
# code-point length is strictly conservative (a grapheme is one or more
# code points), so records stay within spec without a grapheme library --
# at worst a pathological description is cut inside an emoji cluster
DOCUMENT_DESCRIPTION_MAX_GRAPHEMES = 3000
DOCUMENT_TAG_MAX_GRAPHEMES = 128
DOCUMENT_CONTRIBUTOR_NAME_MAX_GRAPHEMES = 100

_TID_ALPHABET = "234567abcdefghijklmnopqrstuvwxyz"  # base32-sortable
_TID_CLOCKID_BITS = 10
_TID_TIMESTAMP_BITS = 53
_TID_LENGTH = 13
_EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)

# (collection NSID, record body) for records that should currently exist.
# The record key is derived centrally from Piece.atproto_rkey() (the piece's
# own uuid) rather than carried here.
AtprotoRecord = tuple[str, dict[str, Any]]


def _as_utc(dt: datetime) -> datetime:
    """Normalize to timezone-aware UTC; naive values are assumed UTC.

    Pieces travel through the RQ queue as pickled in-memory instances, so a
    federated timestamp parsed without an offset can leave one datetime field
    naive next to an aware one; normalize before comparing or rendering.
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=dt_timezone.utc)
    return dt.astimezone(dt_timezone.utc)


def format_datetime(dt: datetime) -> str:
    """Render a datetime as an RFC3339 / ATProto timestamp (UTC, ``Z``)."""
    return _as_utc(dt).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_updated_at(piece: "Piece") -> str | None:
    """``updatedAt`` timestamp when the piece was really edited, else None.

    created_time is set at instantiation but edited_time at a later DB
    write, so they always differ by a sliver; only a real gap is an edit.
    """
    if not piece.edited_time:
        return None
    edited = _as_utc(piece.edited_time)
    if (edited - _as_utc(piece.created_time)).total_seconds() > 1:
        return format_datetime(edited)
    return None


def build_subject(item: "Item") -> dict[str, Any]:
    """Inline reference to a catalog item used as a record's subject.

    The work and its external sources are referenced by URL -- the NeoDB
    permalink (``uri``) and each source site's resource URL (``sources``) --
    never by site-specific raw ids; standardized identifiers (IdealIdTypes,
    e.g. ISBN / IMDB / WikiData) are additionally listed in ``identifiers``.
    Field names mirror NeoDB's API schema: ``category`` is the broad media
    category while ``type`` is the specific NeoDB class, so TV show / season
    / episode (and podcast / episode, performance / production) remain
    distinguishable.
    """
    subject: dict[str, Any] = {
        "uri": item.absolute_url,
        "category": str(item.category) if item.category else "",
        "type": item.ap_object_type,
        "title": item.display_title,
    }
    if item.has_cover():
        subject["cover"] = item.cover_image_url
    sources: list[str] = []
    identifiers: dict[str, str] = {}
    for res in item.external_resources.order_by("id_type", "id_value"):
        if res.url:
            sources.append(res.url)
        lookup_ids = dict(res.other_lookup_ids or {})
        lookup_ids[res.id_type] = res.id_value
        for t, v in lookup_ids.items():
            if v and t in IdealIdTypes:
                identifiers[t] = v
    if item.primary_lookup_id_type in IdealIdTypes and item.primary_lookup_id_value:
        identifiers[item.primary_lookup_id_type] = item.primary_lookup_id_value
    if sources:
        subject["sources"] = sources
    if identifiers:
        subject["identifiers"] = [
            {"type": t, "value": identifiers[t]} for t in sorted(identifiers)
        ]
    return subject


def build_rating(grade: int | None) -> dict[str, Any] | None:
    """Render a 1-10 grade as a rating object, or ``None`` when unset."""
    if not grade:
        return None
    return {"value": grade, "max": RATING_MAX}


def build_fediverse_uri(piece: "Piece") -> str | None:
    """ActivityPub object URI of the post this record mirrors, or ``None``.

    Lets consumers of a ``net.neodb.*`` record follow it back to the original
    fediverse post. The value is the linked timeline Note's ``object_uri``;
    it is absent when the piece has no linked post (e.g. never crossposted).
    """
    post = piece.latest_post
    return post.object_uri if post else None


def build_tid(dt: datetime, pk: int) -> str:
    """Deterministic TID record key derived from a timestamp and integer id.

    Standard.site lexicons require ``tid`` record keys, so a NeoDB uuid
    (used for ``net.neodb.*`` records) is not acceptable. Deriving the TID
    from the row itself needs no stored state and stays idempotent across
    sync retries.
    """
    micros = (_as_utc(dt) - _EPOCH) // timedelta(microseconds=1)
    # mix the pk's high bits into the (sub-millisecond) timestamp and its low
    # bits into the clock id, so rows sharing one timestamp (date-only
    # backdated imports land on the exact same microsecond) can never derive
    # the same key; clamp pre-1970 times to zero instead of mask-wrapping
    micros = max(0, micros) + (pk >> _TID_CLOCKID_BITS)
    micros &= (1 << _TID_TIMESTAMP_BITS) - 1
    clockid = pk % (1 << _TID_CLOCKID_BITS)
    n = (micros << _TID_CLOCKID_BITS) | clockid
    chars = []
    for _ in range(_TID_LENGTH):
        chars.append(_TID_ALPHABET[n & 0x1F])
        n >>= 5
    return "".join(reversed(chars))


def build_document_rkey(piece: "Piece") -> str:
    """Deterministic TID record key for a piece's ``site.standard.document``.

    Derived from the piece itself -- creation time as the timestamp bits,
    primary key as the clock-id bits. ``created_time`` is user-editable, so
    the first successful sync freezes the key in
    ``metadata["atproto_document_rkey"]`` (see ``Piece.atproto_document_rkey``)
    to keep later backdating from orphaning the PDS record.
    """
    return build_tid(piece.created_time, piece.pk or 0)


def build_document_contributor(piece: "Piece") -> dict[str, str] | None:
    """``site.standard.document#contributor`` naming the piece's owner as
    author, or ``None`` when they have no linked ATProto account.

    The DID is the repo the document is written to, so naming it discloses
    nothing new; it is what lets an appview attribute the document --
    bsky.app renders it as ``associatedProfiles`` on the card.

    ``displayName`` is identity data rather than a pointer, so it follows
    the same gate as the other identity-describing records: it is written
    only while the identity is **publicly discoverable**, since a
    non-discoverable owner has their ``net.neodb.profile`` and
    ``site.standard.publication`` (which both carry the name) deleted from
    the same world-readable repo.
    """
    account = piece.owner.user.bluesky if piece.owner.user_id else None
    did = getattr(account, "uid", None)
    if not did:
        return None
    contributor = {"did": did, "role": "author"}
    name = (piece.owner.display_name or "").strip()
    if name and piece.owner.discoverable:
        contributor["displayName"] = name[:DOCUMENT_CONTRIBUTOR_NAME_MAX_GRAPHEMES]
    return contributor


def build_document(
    piece: "Piece",
    *,
    title: str,
    body: str,
    text: str,
    description: str = "",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """``site.standard.document`` record for a long-form piece.

    ``site`` points at the owner's ``site.standard.publication`` record, so
    consumers can resolve the publication behind the document -- bsky.app
    needs that edge to hydrate ``embed.external.source`` and render the
    enhanced card instead of a plain link card. ``path`` joins onto the
    publication's ``url`` (the owner's profile) to form the piece's
    user-scoped URL, e.g. ``user_article_retrieve``. Owners with no
    publication record (not publicly discoverable) fall back to a "loose"
    document rooted at the instance URL, where the same ``path`` joins to
    the canonical ``/<type>/<uuid>``.

    The full markdown ``body`` travels in the open ``content`` union
    (``at.markpub.markdown``) next to the plaintext ``textContent``, and
    the crossposted skeet (when one exists) is linked via ``bskyPostRef``
    so off-platform comments stay discoverable.
    """
    record: dict[str, Any] = {
        "$type": DOCUMENT_NSID,
        "site": piece.atproto_publication_uri
        or settings.SITE_INFO["site_url"].rstrip("/"),
        "path": piece.url,
        "title": title,
        "publishedAt": format_datetime(piece.created_time),
        "textContent": text,
        "content": {
            "$type": MARKPUB_MARKDOWN_NSID,
            "text": {"$type": MARKPUB_TEXT_NSID, "markdown": body},
        },
    }
    updated_at = build_updated_at(piece)
    if updated_at:
        record["updatedAt"] = updated_at
    if description:
        record["description"] = description[:DOCUMENT_DESCRIPTION_MAX_GRAPHEMES]
    if tags:
        record["tags"] = [t for t in tags if len(t) <= DOCUMENT_TAG_MAX_GRAPHEMES]
    contributor = build_document_contributor(piece)
    if contributor:
        record["contributors"] = [contributor]
    metadata = getattr(piece, "metadata", None) or {}
    post_uri = metadata.get("bluesky_id")
    post_cid = metadata.get("bluesky_cid")
    if post_uri and post_cid:
        record["bskyPostRef"] = {"uri": post_uri, "cid": post_cid}
    return record


def _coordinate(value: float) -> str:
    # community.lexicon.location.geo holds coordinates as strings
    return f"{value:.7f}".rstrip("0").rstrip(".")


def build_event_locations(event: "Event") -> list[dict[str, Any]]:
    """``locations`` of a ``community.lexicon.calendar.event``: the catalog
    place as an address, only with a known country code, and as coordinates
    when it has them; the online link as a ``#uri``. A venue given as text
    has no country, so it gives none."""
    locations: list[dict[str, Any]] = []
    place = event.shown_place
    if place is not None:
        name = place.display_title
        address = place.address if isinstance(place.address, dict) else {}
        country = normalize_country_code(address.get("country"))
        if country:
            entry: dict[str, Any] = {"$type": ADDRESS_NSID, "country": country}
            for key, prop in (
                ("street", "street"),
                ("locality", "locality"),
                ("region", "region"),
                ("postal_code", "postalCode"),
            ):
                value = address.get(key)
                if isinstance(value, str) and value.strip():
                    entry[prop] = value.strip()
            if name:
                entry["name"] = name
            locations.append(entry)
        if place.latitude is not None and place.longitude is not None:
            geo: dict[str, Any] = {
                "$type": GEO_NSID,
                "latitude": _coordinate(place.latitude),
                "longitude": _coordinate(place.longitude),
            }
            if name:
                geo["name"] = name
            locations.append(geo)
    if event.online_url:
        locations.append(
            {
                "$type": EVENT_URI_NSID,
                "uri": event.online_url,
                "name": urlparse(event.online_url).hostname or event.online_url,
            }
        )
    return locations


def build_event_record(event: "Event") -> dict[str, Any]:
    """``community.lexicon.calendar.event`` record of a local event.

    Times are in UTC; an all-day event runs from midnight of its first day
    to midnight after its last day in its zone. The lexicon has no zone, so
    the IANA name travels in the off-lexicon ``timezone``, as atmo.rsvp
    writes it. The sync adds the cover as ``media``, as only it can upload
    the blob (see ``Event.atproto_document_with_cover``).
    """
    record: dict[str, Any] = {
        "$type": EVENT_NSID,
        "name": event.title,
        "createdAt": format_datetime(event.created_time),
    }
    description = Truncator(event.plain_content).chars(EVENT_DESCRIPTION_MAX_CHARS)
    if description:
        record["description"] = description
    if event.all_day:
        zone = event.zone
        start = datetime.combine(event.first_date, time(0), zone)
        end = datetime.combine(event.last_date + timedelta(days=1), time(0), zone)
        record["startsAt"] = format_datetime(start)
        record["endsAt"] = format_datetime(end)
    else:
        record["startsAt"] = format_datetime(event.start_time)
        if event.end_time:
            record["endsAt"] = format_datetime(event.end_time)
    record["timezone"] = event.timezone
    record["status"] = EVENT_STATUS.get(event.status, EVENT_STATUS["confirmed"])
    venue = event.shown_place is not None or bool(event.location_name or event.address)
    if event.online_url:
        mode = "hybrid" if venue else "virtual"
    else:
        mode = "inperson"
    record["mode"] = f"{EVENT_NSID}#{mode}"
    locations = build_event_locations(event)
    if locations:
        record["locations"] = locations
    page: dict[str, str] = {"uri": event.absolute_url}
    if SiteConfig.system.site_name:
        page["name"] = SiteConfig.system.site_name
    record["uris"] = [page]
    record["rsvpExpected"] = event.rsvp_enabled
    return record


def build_answer_rkey(event: "Event", identity_pk: int) -> str:
    """TID record key of a member's answer to an event: one per member and
    event, the same each time, so that a repeated write updates the record
    in place. A 32-bit hash seeds the clock-id bits, as
    ``BlueskyAccount.publication_rkey`` does: a takahe row id is too large
    for :func:`build_tid`."""
    digest = hashlib.sha256(f"{event.uuid}:{identity_pk}".encode()).digest()
    return build_tid(event.created_time, int.from_bytes(digest[:4], "big"))


def build_answer_record(
    subject: dict[str, str], answer: str, created: datetime
) -> dict[str, Any]:
    """``community.lexicon.calendar.rsvp`` record of an answer to the event
    record ``subject``, a strong ref (uri and cid)."""
    return {
        "$type": RSVP_NSID,
        "subject": {"uri": subject["uri"], "cid": subject["cid"]},
        "status": RSVP_STATUS[answer],
        "createdAt": format_datetime(created),
    }
