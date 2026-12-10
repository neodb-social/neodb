"""An event a member organizes: a time, a place or a link, and a text.

An event belongs to its organizer, unlike the shows and exhibitions of the
catalog, which are shared records. Its post is the event itself, as the post
of an article is the article.
"""

import hashlib
import io
import logging
import mimetypes
import re
from collections.abc import Callable
from html import unescape
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Self, TypeGuard
from urllib.parse import urlparse, urlsplit, urlunsplit
from zoneinfo import ZoneInfo, available_timezones

import django_rq
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.core.files.base import File
from django.db import models, transaction
from django.db.models import ExpressionWrapper, F
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone as dj_timezone
from django.utils.formats import date_format, time_format
from django.utils.html import escape, strip_tags
from django.utils.text import Truncator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from markdownify import markdownify as md
from PIL import Image

from catalog.models import Item, Place
from catalog.models.place import place_from_ref
from catalog.sites.fedi import FediverseInstance
from catalog.sites.osm import OpenStreetMap
from catalog.models.utils import piece_cover_path
from common.event_time import (
    event_changes,
    first_str,
    parse_time,
    read_event_times,
    rsvp_dialect,
    takes_attendees,
)
from common.models.misc import MISSING_COVER, is_missing_cover
from common.utils import (
    get_default_cover_image_url,
    get_file_absolute_url,
    json_ld_dumps,
)
from mastodon.models import BlueskyAccount
from takahe.models import Identity as TakaheIdentity
from takahe.models import PostInteraction, ap_event_status
from takahe.utils import Takahe
from users.models import APIdentity

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser

    from takahe.models import Post
    from users.models import User

from .article import _COVER_BLOB_MAX_SIZE, _normalize_tags
from .atproto import (
    ATMO_RSVP_EVENT_URL,
    EVENT_NSID,
    RSVP_NSID,
    RSVP_STATUS,
    build_answer_record,
    build_answer_rkey,
    build_event_record,
)
from .attachment import Attachment, link_attachments_to_piece
from .common import Piece, VisibilityType, q_piece_visible_to_user
from .renderers import cached_body_property, render_md, sanitize_md_images
from .tag import Tag as TagModel

logger = logging.getLogger(__name__)


# events of members read for a place page, upcoming and past each
PLACE_EVENTS_LIMIT = 200
# people shown for each answer on an event page
RSVP_LIST_LIMIT = 60
# people an organizer may invite to one event
INVITEE_LIMIT = 50
# answer records deleted at most when an event stops being public or goes
ANSWER_RECORD_CLEANUP_LIMIT = 500
# tries of such a delete in a repository that fails, the next after the
# delay, three times longer each time
ANSWER_DELETE_TRIES = 3
ANSWER_DELETE_RETRY_DELAY = timedelta(minutes=5)
# event and answer records deleted at most from a repository being unlinked
# (each of the two), as the unlink request waits for them
UNLINK_RECORD_LIMIT = 20
_NO_RSVP: dict[str, Any] = {"going": 0, "maybe": 0, "mine": None, "approval": None}
# the end of the local start day is at most this long after the start
_LONGEST_DAY = timedelta(hours=26)


def ends_bound() -> Coalesce:
    """A bound of Event.ends_at in SQL, never before it: the end, or
    _LONGEST_DAY after the start. The database does not read the zones, which
    Python and PostgreSQL may not share, so the exact split stays in Python
    (Event.is_over)."""
    return Coalesce(
        "end_time",
        ExpressionWrapper(
            F("start_time") + _LONGEST_DAY, output_field=models.DateTimeField()
        ),
    )


class EventStatus(models.TextChoices):
    CONFIRMED = "confirmed", gettext_lazy("Confirmed")
    TENTATIVE = "tentative", gettext_lazy("Tentative")
    CANCELLED = "cancelled", gettext_lazy("Cancelled")


@lru_cache(maxsize=1)
def time_zone_names() -> frozenset[str]:
    return frozenset(available_timezones())


def zone_of(name: str | None) -> ZoneInfo | None:
    """The IANA zone of a name, or None for an unknown one."""
    if not name or name not in time_zone_names():
        return None
    return ZoneInfo(name)


def local_times(
    start_date: date,
    start_clock: time | None,
    end_date: date | None,
    end_clock: time | None,
    zone: ZoneInfo,
    all_day: bool,
) -> tuple[datetime, datetime | None]:
    """The start and end of an event entered as dates and clock times in
    ``zone``, in UTC.

    An all-day event starts at midnight of its first day and ends at midnight
    after its last day, as DTEND of iCalendar. A clock time that does not
    exist in the zone, in the gap of a daylight saving change, is read with
    the offset before the change.
    """
    if all_day:
        start = datetime.combine(start_date, time(0), zone)
        last = end_date if end_date and end_date >= start_date else start_date
        end = datetime.combine(last + timedelta(days=1), time(0), zone)
        return start.astimezone(UTC), end.astimezone(UTC)
    if start_clock is None:
        raise ValidationError(gettext_lazy("An event needs a start time."))
    start = datetime.combine(start_date, start_clock, zone)
    if end_clock is None:
        if end_date is not None:
            raise ValidationError(gettext_lazy("An end date needs an end time."))
        return start.astimezone(UTC), None
    end = datetime.combine(end_date or start_date, end_clock, zone)
    return start.astimezone(UTC), end.astimezone(UTC)


AP_EVENT_STATUS = {
    EventStatus.CONFIRMED: "EventScheduled",
    EventStatus.TENTATIVE: "EventTentative",
    EventStatus.CANCELLED: "EventCancelled",
}
_POSTAL_KEYS = (
    ("street", "streetAddress"),
    ("locality", "addressLocality"),
    ("region", "addressRegion"),
    ("postal_code", "postalCode"),
    ("country", "addressCountry"),
)


def _postal_address(address: dict[str, str]) -> dict[str, str] | None:
    postal = {prop: address[key] for key, prop in _POSTAL_KEYS if address.get(key)}
    return {"type": "PostalAddress", **postal} if postal else None


# how much of the location of an event from a peer is read
_AP_LOCATIONS = 5
_AP_LOCATION_URLS = 2
# a URL that a peer's event names is fetched at most once in this time
_FETCH_KEY = "event_ref_fetch:"
_FETCH_TTL = 3600
_PEER_PLACE_PATH = re.compile(r"^/place/([A-Za-z0-9]{21,22})/?$")
_STATUS_FROM_AP = {
    "EventTentative": EventStatus.TENTATIVE,
    "EventCancelled": EventStatus.CANCELLED,
}


_URL_VALIDATOR = URLValidator(schemes=["http", "https"])


def online_url_ok(value: str) -> bool:
    """Whether a value can be the online link of an event: empty, or an http
    or https URL of at most 1000 characters."""
    if not value:
        return True
    if not isinstance(value, str) or len(value) > 1000:
        return False
    try:
        _URL_VALIDATOR(value)
    except ValidationError:
        return False
    return True


def kept_online_url(value: Any) -> str:
    """The online link from an archive, or "" when it is not an http or https
    URL, so that the rest of the event can still be imported."""
    return value if isinstance(value, str) and online_url_ok(value) else ""


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [] if value is None else [value]


def _is_http_url(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and value.startswith(("https://", "http://"))


def _ap_utc(value: datetime) -> str:
    """In milliseconds with a Z, as takahe writes the times of every post."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _live_place(item: Item | None) -> Place | None:
    final = item.final_item if item is not None else None
    return final if isinstance(final, Place) and not final.is_deleted else None


def _place_at(url: str, may_fetch: bool) -> Place | None:
    """The live place at a place page of this site or of a NeoDB peer, or at
    an OpenStreetMap element; a URL of any other site gives none and makes no
    request. A place not in the catalog yet is fetched only when
    ``may_fetch``, and a URL fetched lately is not fetched again."""
    # a query or a fragment does not name another place
    url = urlunsplit(urlsplit(url)._replace(query="", fragment=""))
    if FediverseInstance.is_local_item_url(url):
        return _live_place(Item.get_by_url(url, True))
    if osm_id := OpenStreetMap.url_to_id(url):
        key = f"osm:{osm_id}"
    else:
        host = urlparse(url).hostname
        m = _PEER_PLACE_PATH.match(urlparse(url).path)
        if not (m and host in Takahe.get_neodb_peers()):
            return None
        key = f"neodb:{host}/{m[1]}"
    if known := place_from_ref({"id": url}):
        return known
    if not may_fetch:
        return None
    return _live_place(
        _fetched_once(
            key,
            lambda: _live_place(Item.get_by_ap_object({"type": "Place", "href": url})),
        )
    )


def _ap_location_urls(location: Any) -> list[str]:
    """The URLs of an AS location that may name a place: the http ids and
    urls of its first locations that are not virtual, at most
    _AP_LOCATION_URLS of them."""
    locations = location if isinstance(location, list) else [location]
    urls: list[str] = []
    for loc in locations[:_AP_LOCATIONS]:
        if not isinstance(loc, dict) or loc.get("type") == "VirtualLocation":
            continue
        for url in (loc.get("id"), loc.get("url")):
            if _is_http_url(url) and url not in urls:
                urls.append(url)
    return urls[:_AP_LOCATION_URLS]


# what the location of a plain Note of a peer resolved to: a place id, or 0
_NOTE_PLACE_KEY = "note_place:"
_NOTE_PLACE_TTL = 3600


def resolve_note_places(posts: "list[Post]") -> None:
    """Sets ``note_place`` of each plain Note of a peer whose location names
    a place of the catalog by its id or url, as the location of a peer's
    event does; never fetched, and no row is made. What a location resolved
    to is kept for _NOTE_PLACE_TTL, so a page of posts costs one cache read
    and one query for its places."""
    keys: dict[int, str] = {}
    for post in posts:
        if post.__dict__.get("piece") is not None:
            continue
        # the key is what the resolver reads, so that two locations it reads
        # the same share it, and no others
        urls = _ap_location_urls(post.note_locations)
        if urls:
            digest = hashlib.sha256("\n".join(urls).encode()).hexdigest()
            keys[post.pk] = _NOTE_PLACE_KEY + digest
    if not keys:
        return
    known: dict[str, int] = cache.get_many(list(set(keys.values())))
    for post in posts:
        key = keys.get(post.pk)
        if key is None or key in known:
            continue
        place = Event.place_from_ap_location(post.note_locations, may_fetch=False)
        known[key] = place.pk if place else 0
        cache.set(key, known[key], _NOTE_PLACE_TTL)
    place_ids = {pk for pk in known.values() if pk}
    places = (
        {p.pk: p for p in Place.objects.filter(pk__in=place_ids)} if place_ids else {}
    )
    for post in posts:
        key = keys.get(post.pk)
        if key is not None:
            post.note_place = _live_place(places.get(known.get(key) or 0))


def _fetched_once(ref: str, fetch: Callable[[], Item | None]) -> Item | None:
    """The item that ``fetch`` gives for a place or an item that a peer's
    event names, by a ``ref`` that is the same for each URL of it; fetched at
    most once in _FETCH_TTL, whether it resolved or not."""
    key = _FETCH_KEY + hashlib.sha256(ref.encode()).hexdigest()
    fetched = cache.get(key)
    if fetched is not None:
        return Item.objects.filter(pk=fetched).first() if fetched else None
    try:
        item = fetch()
    except Exception as e:
        logger.warning(f"unable to resolve {ref}: {e}")
        item = None
    cache.set(key, item.pk if item else 0, _FETCH_TTL)
    return item


def related_item_at(url: Any, may_fetch: bool) -> Item | None:
    """The catalog item at the relatedItem of a peer's event, not a place;
    fetched only when ``may_fetch``."""
    if not _is_http_url(url):
        return None
    if FediverseInstance.is_local_item_url(url):
        item = Item.get_by_url(url, True)
    else:
        item = Item.get_by_remote_url(url)
        if item is None and may_fetch:
            # a fragment is not sent to the server; a query may name the item
            ref = urlunsplit(urlsplit(url)._replace(fragment=""))
            item = _fetched_once(ref, lambda: Item.get_by_ap_object({"href": url}))
    if item is None or item.is_deleted or isinstance(item, Place):
        return None
    return item


def _takes_answers_here(post: "Post", event: dict[str, Any]) -> bool:
    """Whether members here may answer an event post: a local event as its
    organizer set it, as the post of an event saved before the switch may
    still tell otherwise; a peer's event as it tells."""
    if post.local:
        piece = post.piece
        if isinstance(piece, Event):
            return piece.rsvp_enabled
    return rsvp_dialect(event) is not None


def rsvp_refusal(post: "Post", identity_pk: int, answer: str | None) -> str | None:
    """Why a member may not give ``answer`` to an event post, None when it
    may. Taking an answer back (None) is always allowed. The viewer must be
    able to see the post: the caller checks that."""
    if post.type != "Event" or post.state in ("deleted", "deleted_fanned_out"):
        return _("This is not an event.")
    if answer is None:
        return None
    if answer not in Takahe.RSVP_ANSWERS:
        return _("Invalid parameter")
    if post.author_id == identity_pk:
        return _("The organizer does not answer their own event.")
    event = Takahe.event_object(post)
    if not _takes_answers_here(post, event):
        return _("This event takes no answers here.")
    if answer != "declined" and not takes_attendees(event, dj_timezone.now()):
        return _("This event is over or cancelled.")
    return None


def rsvp_info(post: "Post", identity_pk: int | None) -> dict[str, Any] | None:
    """What the card of an event post tells about answers to ``identity_pk``,
    or anyone signed out; None for another post. The counts of a peer's
    event are those of members here only."""
    if post.type != "Event":
        return None
    event = Takahe.event_object(post)
    summary = post.rsvp_summary
    if summary is None:
        summary = Takahe.rsvp_summaries([post.pk], identity_pk)[post.pk]
    taken = _takes_answers_here(post, event)
    host = identity_pk is not None and identity_pk == post.author_id
    info = {
        **summary,
        "open": taken,
        "taking": takes_attendees(event, dj_timezone.now()),
        "host": host,
        "local": post.local,
        # one who answered before answers were turned off may take it back
        "can_answer": bool(identity_pk)
        and not host
        and (taken or summary["mine"] is not None),
    }
    if not taken and not post.local:
        url = first_str(event.get("externalParticipationUrl"))
        info["external_url"] = url if _is_http_url(url) else post.url
    return info


class Event(Piece):
    """A thing that happens at a time, at a place or online.

    ``start_time`` and ``end_time`` are instants; ``timezone`` is the zone in
    which the organizer entered them. ``end_time`` of an all-day event is
    midnight after its last day in that zone.
    """

    url_path = "event"
    post_when_save = True
    index_when_save = True
    webhook_event = "event"
    _rsvp_summary: dict[str, Any] | None = None
    # the invitees of an event being saved, for its post; None keeps them
    _invitees_when_save: list[APIdentity] | None = None
    # pixels of the cover read for the ATProto record
    _atproto_cover_size: tuple[int, int] | None = None

    owner = models.ForeignKey(APIdentity, on_delete=models.PROTECT)
    visibility = models.PositiveSmallIntegerField(
        choices=VisibilityType.choices, default=0, null=False
    )
    created_time = models.DateTimeField(default=dj_timezone.now)
    # not auto_now: as for an article, a mirror keeps the time of its peer
    edited_time = models.DateTimeField(default=dj_timezone.now)
    metadata = models.JSONField(default=dict)
    remote_id = models.CharField(max_length=200, null=True, default=None)

    title = models.CharField(max_length=500)
    body = models.TextField(blank=True, default="")
    start_time = models.DateTimeField()
    end_time = models.DateTimeField(null=True, blank=True)
    timezone = models.CharField(max_length=64, default="UTC")
    all_day = models.BooleanField(default=False)
    status = models.CharField(
        max_length=16, choices=EventStatus.choices, default=EventStatus.CONFIRMED
    )
    place = models.ForeignKey(
        Place,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="journal_events",
    )
    # a venue with no place item
    location_name = models.CharField(max_length=500, blank=True, default="")
    address = models.CharField(max_length=1000, blank=True, default="")
    online_url = models.URLField(max_length=1000, blank=True, default="")
    # what the event is about, such as the book of a book club meeting
    related_item = models.ForeignKey(
        Item,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="related_events",
    )
    cover = models.ImageField(
        upload_to=piece_cover_path, default=MISSING_COVER, blank=True
    )
    language = models.CharField(max_length=8, blank=True, default="")
    tags = models.JSONField(default=list)
    # SEQUENCE of iCalendar: one more at each change of the organizer
    sequence = models.PositiveIntegerField(default=0)
    # whether people answer here, going, maybe or not going; of a peer's
    # event, whether it takes answers from here
    rsvp_enabled = models.BooleanField(default=True)
    # people the organizer invited: mentioned on the post, so that it reaches
    # them, while the event is not private; at most INVITEE_LIMIT
    invitees = models.ManyToManyField(
        APIdentity, blank=True, related_name="event_invitations"
    )

    class Meta:
        indexes = [
            models.Index(fields=["owner", "start_time"]),
            models.Index(fields=["place", "start_time"], name="event_place_start_idx"),
            models.Index(fields=["remote_id"], name="event_remote_id_idx"),
            models.Index(fields=["edited_time"], name="event_edited_time_idx"),
            # the events that start soon, for reminders
            models.Index(fields=["start_time"], name="event_start_time_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_time__isnull=True)
                | models.Q(end_time__gt=models.F("start_time")),
                name="event_ends_after_start",
            ),
        ]

    def __str__(self) -> str:
        return f"Event:{self.uuid}"

    @property
    def display_title(self) -> str:
        return self.title

    @property
    def default_cover_image_url(self) -> str:
        return get_default_cover_image_url()

    @property
    def cover_image_url(self) -> str | None:
        url = get_file_absolute_url(self.cover)
        if url:
            return url
        return (self.metadata or {}).get("cover_url") or None

    @property
    def display_cover_image_url(self) -> str:
        return self.cover_image_url or self.default_cover_image_url

    @cached_body_property
    def html_content(self) -> str:
        return render_md(self.body)

    @cached_body_property
    def plain_content(self) -> str:
        # strip_tags keeps character references; decode them once, as
        # Article.plain_content does, so a template does not escape them again
        return unescape(strip_tags(self.html_content.replace("\n", " "))).strip()

    @property
    def brief_description(self) -> str:
        when = self.when_text()
        text = self.plain_content
        return f"{when} {text}"[:155] if text else when

    @property
    def normalized_tags(self) -> list[str]:
        return _normalize_tags(self.tags)

    @property
    def edit_url(self) -> str:
        return reverse("journal:event_edit", args=[self.uuid])

    @property
    def delete_url(self) -> str:
        return reverse("journal:event_delete", args=[self.uuid])

    @property
    def cancel_url(self) -> str:
        return reverse("journal:event_cancel", args=[self.uuid])

    @property
    def is_cancelled(self) -> bool:
        return self.status == EventStatus.CANCELLED

    @property
    def status_label(self) -> str:
        return str(EventStatus(self.status).label)

    @property
    def zone(self) -> ZoneInfo:
        return zone_of(self.timezone) or ZoneInfo("UTC")

    @property
    def local_start(self) -> datetime:
        return self.start_time.astimezone(self.zone)

    @property
    def local_end(self) -> datetime | None:
        return self.end_time.astimezone(self.zone) if self.end_time else None

    @property
    def first_date(self) -> date:
        return self.local_start.date()

    @property
    def last_date(self) -> date:
        """The last day of an all-day event; its end is the next midnight."""
        end = self.local_end
        if end is None:
            return self.first_date
        if self.all_day:
            return max(self.first_date, (end - timedelta(days=1)).date())
        return end.date()

    @property
    def ends_at(self) -> datetime:
        """When the event is over: at its end, or without one at the end of
        its start day in its zone, as its endTime tells peers and as takahe
        reads a peer's event (common.event_time)."""
        if self.end_time is not None:
            return self.end_time
        day = self.local_start.date()
        return datetime.combine(day, time(23, 59, 59), self.zone)

    def is_over(self, now: datetime | None = None) -> bool:
        return self.ends_at <= (now or dj_timezone.now())

    def rsvp_summary(self, identity_pk: int | None) -> dict[str, Any]:
        """Going and maybe counts of the post, and the answer of
        ``identity_pk``; EventPageNumberPagination sets them for a page."""
        summary = getattr(self, "_rsvp_summary", None)
        if summary is None:
            post_id = self.latest_post_id
            summary = (
                Takahe.rsvp_summaries([post_id], identity_pk)[post_id]
                if post_id
                else dict(_NO_RSVP)
            )
            self._rsvp_summary = summary
        return summary

    def sync_to_timeline(self, update_mode: int = 0) -> "Post | None":
        """A change of visibility replaces the post. The answers of members
        here who still see the event move to the new post; the others are
        dropped. Those of peers stay with the old post, whose Delete reaches
        them."""
        old = self.latest_post if update_mode == 1 else None
        answers = Takahe.local_rsvps(old.pk) if old else []
        notices = Takahe.rsvp_notices(old.pk) if old and answers else {}
        post = super().sync_to_timeline(update_mode)
        if old and post and post.pk != old.pk and answers:
            viewers = {
                identity.pk
                for identity in APIdentity.objects.filter(
                    pk__in=[a.identity_id for a in answers]
                )
                if self.is_visible_to_identity(identity)
            }
            Takahe.carry_rsvps(
                post.pk, [a for a in answers if a.identity_id in viewers], notices
            )
        if update_mode == 1 and self.visibility != VisibilityType.Public:
            self.drop_answer_records()
        return post

    def attendees(
        self, viewer: APIdentity | None, limit: int = RSVP_LIST_LIMIT
    ) -> list[dict[str, Any]]:
        """Who is going and who said maybe, for a signed-in viewer; who is
        not going, for the organizer only. Without those the viewer blocks
        or mutes, or who block the viewer; ``total`` is the count the card
        shows, ``more`` those beyond ``limit``. Empty for a peer's event,
        whose answers are kept by the peer."""
        post_id = self.latest_post_id
        if viewer is None or not self.local or not post_id:
            return []
        hidden = {
            *Takahe.get_rejecting_ids(viewer.pk),
            *Takahe.get_muting_ids(viewer.pk),
        }
        answers = [("going", _("Going")), ("maybe", _("Maybe"))]
        if viewer.pk == self.owner_id:
            answers.append(("declined", _("Not going")))
        groups = []
        for answer, label in answers:
            identities, total, more = Takahe.rsvp_attendees(
                post_id, answer, hidden, limit
            )
            if total:
                groups.append(
                    {
                        "answer": answer,
                        "label": label,
                        "identities": identities,
                        "total": total,
                        "more": more,
                    }
                )
        return groups

    @property
    def shown_place(self) -> Place | None:
        """The place, unless it was deleted or merged away from the catalog."""
        place = self.place
        if place is None or place.is_deleted or place.merged_to_item_id:
            return None
        return place

    @property
    def shown_related_item(self) -> Item | None:
        item = self.related_item
        return None if item is None or item.is_deleted else item

    @property
    def venue_name(self) -> str:
        place = self.shown_place
        return place.display_title if place else self.location_name

    @property
    def venue_address(self) -> str:
        place = self.shown_place
        return (place.display_address if place else self.address) or ""

    def when_text(self, zone: tzinfo | None = None) -> str:
        """The date and time in ``zone``, the event zone by default, with the
        zone abbreviation; the dates of the event zone for an all-day event."""
        if self.all_day:
            first, last = self.first_date, self.last_date
            text = f"{date_format(first, 'D')}, {date_format(first, 'DATE_FORMAT')}"
            if last != first:
                text += (
                    f" – {date_format(last, 'D')}, {date_format(last, 'DATE_FORMAT')}"
                )
            return text
        start = self.start_time.astimezone(zone or self.zone)
        text = f"{date_format(start, 'D')}, {date_format(start, 'DATE_FORMAT')} {time_format(start, 'TIME_FORMAT')}"
        if self.end_time:
            end = self.end_time.astimezone(zone or self.zone)
            if end.date() == start.date():
                text += f" – {time_format(end, 'TIME_FORMAT')}"
            else:
                text += f" – {date_format(end, 'D')}, {date_format(end, 'DATE_FORMAT')} {time_format(end, 'TIME_FORMAT')}"
        return f"{text} ({start.tzname()})"

    def shows_other_zone(self, zone: tzinfo) -> bool:
        """Whether ``zone`` tells another clock time than the event zone."""
        if self.all_day:
            return False
        return (
            self.start_time.astimezone(zone).utcoffset() != self.local_start.utcoffset()
        )

    @classmethod
    def check_fields(
        cls,
        title: str,
        start_time: datetime | None,
        end_time: datetime | None,
        timezone: str,
        related_item: Item | None,
        online_url: str = "",
    ) -> None:
        if not title or not title.strip():
            raise ValidationError(gettext_lazy("An event needs a title."))
        if start_time is None:
            raise ValidationError(gettext_lazy("An event needs a start time."))
        if end_time is not None and end_time <= start_time:
            raise ValidationError(gettext_lazy("The end must be after the start."))
        if zone_of(timezone) is None:
            raise ValidationError(gettext_lazy("Unknown time zone."))
        if isinstance(related_item, Place):
            raise ValidationError(
                gettext_lazy("Give a place as the place of the event.")
            )
        if not online_url_ok(online_url):
            raise ValidationError(
                gettext_lazy("The online link must be an http or https URL.")
            )

    @classmethod
    def update_local_event(
        cls,
        owner: APIdentity,
        *,
        title: str,
        start_time: datetime,
        timezone: str,
        body: str = "",
        end_time: datetime | None = None,
        all_day: bool = False,
        status: str = EventStatus.CONFIRMED,
        place: Place | None = None,
        location_name: str = "",
        address: str = "",
        online_url: str = "",
        related_item: Item | None = None,
        visibility: int = 0,
        language: str = "",
        tags: list[str] | None = None,
        cover: File | None = None,
        remove_cover: bool = False,
        event: "Event | None" = None,
        share_to_mastodon: bool = False,
        application_id: int | None = None,
        rsvp_enabled: bool | None = None,
        invitees: list[APIdentity] | None = None,
    ) -> "Event":
        """Create or change an event of a local organizer, and its post.
        ``rsvp_enabled`` None keeps what the event has, on for a new one;
        ``invitees`` None keeps those invited. An invitee who blocks the
        organizer, or whom the organizer blocks, is left out without a word;
        only the first INVITEE_LIMIT are kept.

        Raises ValidationError for a missing title or start, an end not after
        the start, an unknown zone, a place given as the related item, or an
        online link that is not an http or https URL.
        """
        cls.check_fields(
            title, start_time, end_time, timezone, related_item, online_url or ""
        )
        if status not in EventStatus.values:
            raise ValidationError(gettext_lazy("Unknown status."))
        before: dict[str, Any] | None = None
        invited_before: set[int] = set()
        if event is None:
            event = cls(owner=owner)
        else:
            event.sequence += 1
            before = event.ap_object
            invited_before = set(event.invitees.values_list("pk", flat=True))
        if invitees is not None:
            event._invitees_when_save = event._invitable(owner, invitees)
        event.title = title.strip()[:500]
        event.body = sanitize_md_images(body or "")
        event.start_time = start_time.astimezone(UTC)
        event.end_time = end_time.astimezone(UTC) if end_time else None
        event.timezone = timezone
        event.all_day = all_day
        event.status = status
        event.place = place
        event.location_name = "" if place else (location_name or "").strip()[:500]
        event.address = "" if place else (address or "").strip()[:1000]
        event.online_url = online_url or ""
        event.related_item = related_item
        event.visibility = int(visibility)
        event.language = language or ""
        event.tags = _normalize_tags(tags or [])
        if rsvp_enabled is not None:
            event.rsvp_enabled = rsvp_enabled
        old_cover = event._replace_cover(cover) if cover or remove_cover else None
        event.edited_time = dj_timezone.now()
        event.crosspost_when_save = share_to_mastodon
        event.application_id_when_save = application_id
        event.save()
        if event._invitees_when_save is not None:
            event.invitees.set(event._invitees_when_save)
            event._invitees_when_save = None
        event._delete_cover_file(old_cover)
        link_attachments_to_piece(event, event.body)
        event._after_change(before, invited_before)
        return event

    @staticmethod
    def _invitable(owner: APIdentity, invitees: list[APIdentity]) -> list[APIdentity]:
        rejecting = set(Takahe.get_rejecting_ids(owner.pk))
        kept: list[APIdentity] = []
        for identity in invitees:
            if (
                identity.pk == owner.pk
                or identity.pk in rejecting
                or identity.deleted
                or any(i.pk == identity.pk for i in kept)
            ):
                continue
            kept.append(identity)
        return kept[:INVITEE_LIMIT]

    def _after_change(
        self, before: dict[str, Any] | None, invited_before: set[int]
    ) -> None:
        """Tell those going what changed, and take the invitation of one no
        longer invited off their notifications."""
        post_id = self.latest_post_id
        if not post_id or before is None:
            return
        removed = invited_before - set(self.invitees.values_list("pk", flat=True))
        if removed:
            Takahe.remove_mentioned_events(post_id, removed)
        changes = event_changes(before, self.ap_object)
        if changes:
            Takahe.notify_event_updated(post_id, changes)

    def _replace_cover(self, cover: File | None) -> str | None:
        """Set a new cover, or none; the name of the old file, to delete
        after the save."""
        old = None if is_missing_cover(self.cover) else self.cover.name
        self.cover = cover if cover is not None else MISSING_COVER
        if self.metadata:
            self.metadata.pop("cover_url", None)
        return old

    def _delete_cover_file(self, name: str | None) -> None:
        if not name or name == self.cover.name:
            return
        # a stored path can be named by more than one row
        if (
            Event.objects.filter(cover=name).exists()
            or Attachment.objects.filter(file=name).exists()
        ):
            return
        try:
            self.cover.storage.delete(name)
        except Exception as e:
            logger.warning(f"{self} old cover delete error {e}")

    def set_cover(self, cover: File | None, application_id: int | None = None) -> None:
        """Replace or remove the cover; peers get an Update."""
        old = self._replace_cover(cover)
        self.sequence += 1
        self.edited_time = dj_timezone.now()
        self.application_id_when_save = application_id
        self.save()
        self._delete_cover_file(old)

    def cancel(self, share_to_mastodon: bool = False) -> None:
        """Cancel the event: it keeps its data, and peers get an Update."""
        if self.is_cancelled:
            return
        before = self.ap_object
        self.status = EventStatus.CANCELLED
        self.sequence += 1
        self.edited_time = dj_timezone.now()
        self.crosspost_when_save = share_to_mastodon
        self.save()
        self._after_change(before, set())

    def where_text(self) -> str:
        parts = [p for p in (self.venue_name, self.venue_address) if p]
        if self.online_url:
            parts.append(_("Online"))
        return ", ".join(parts)

    def when_and_where_text(self) -> str:
        """One plain line for a post or a crosspost: the status unless
        confirmed, the time in the event zone, and the venue."""
        parts = [self.when_text()]
        where = self.where_text()
        if where:
            parts.append(where)
        line = " · ".join(parts)
        if self.status != EventStatus.CONFIRMED:
            line = f"{self.status_label}: {line}"
        return line

    def _ap_image_object(self) -> dict[str, Any] | None:
        url = self.cover_image_url
        if not url:
            return None
        image: dict[str, Any] = {"type": "Image", "url": url, "name": self.title}
        media_type = mimetypes.guess_type(url)[0]
        if media_type:
            image["mediaType"] = media_type
        return image

    @property
    def ap_location(self) -> list[dict[str, Any]]:
        """The places of the event as FEP-8a8e locations: a Place, or a
        VirtualLocation for an event that is only online. Each has a name,
        which Gancio requires."""
        locations: list[dict[str, Any]] = []
        place = self.shown_place
        if place is not None:
            d: dict[str, Any] = {
                "id": place.absolute_url,
                "type": "Place",
                "name": place.display_title,
                "url": place.absolute_url,
            }
            if place.has_coordinates:
                d["latitude"] = place.latitude
                d["longitude"] = place.longitude
            postal = _postal_address(place.address or {})
            if postal:
                d["address"] = postal
            if place.osm_url:
                d["alsoKnownAs"] = [place.osm_url]
            locations.append(d)
        elif self.location_name or self.address:
            d = {"type": "Place", "name": self.location_name or self.address}
            if self.address:
                d["address"] = self.address
            locations.append(d)
        if self.online_url and not locations:
            locations.append(
                {
                    "type": "VirtualLocation",
                    "name": urlparse(self.online_url).hostname or self.online_url,
                    "url": self.online_url,
                }
            )
        return locations

    def to_schema_org(self) -> dict[str, Any]:
        """Schema.org data of the event page."""
        data: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "Event",
            "name": self.title,
            "url": self.absolute_url,
        }
        if self.all_day:
            data["startDate"] = self.first_date.isoformat()
            data["endDate"] = self.last_date.isoformat()
        else:
            data["startDate"] = self.local_start.isoformat()
            if end := self.local_end:
                data["endDate"] = end.isoformat()
        # schema.org has no tentative status
        if self.status != EventStatus.TENTATIVE:
            status = AP_EVENT_STATUS[EventStatus(self.status)]
            data["eventStatus"] = "https://schema.org/" + status
        locations: list[dict[str, Any]] = []
        if place := self.shown_place:
            locations.append(place.to_schema_org())
        elif self.venue_name or self.venue_address:
            venue: dict[str, Any] = {"@type": "Place"}
            if self.venue_name:
                venue["name"] = self.venue_name
            if self.venue_address:
                venue["address"] = self.venue_address
            locations.append(venue)
        if self.online_url:
            locations.append({"@type": "VirtualLocation", "url": self.online_url})
        if locations:
            data["location"] = locations[0] if len(locations) == 1 else locations
        data["eventAttendanceMode"] = "https://schema.org/" + (
            "OfflineEventAttendanceMode"
            if not self.online_url
            else "MixedEventAttendanceMode"
            if len(locations) > 1
            else "OnlineEventAttendanceMode"
        )
        if self.plain_content:
            data["description"] = Truncator(self.plain_content).chars(500)
        if image := self.cover_image_url:
            data["image"] = image
        if item := self.shown_related_item:
            data["about"] = item.to_schema_org()
        data["organizer"] = {
            "@type": "Person",
            "name": self.owner.display_name,
            "url": self.owner.profile_uri,
        }
        return data

    def to_schema_org_json(self) -> str:
        return json_ld_dumps(self.to_schema_org())

    @property
    def ap_end_time(self) -> tuple[datetime, bool]:
        """The endTime that FEP-8a8e asks for, and whether to show it: the
        last second of the last day of an all-day event, and the last second
        of the first day for an event with no end, which Mobilizon reads as no
        end."""
        if self.all_day:
            end = self.local_end or self.local_start + timedelta(days=1)
            return end - timedelta(seconds=1), True
        if self.local_end is not None:
            return self.local_end, True
        start = self.local_start
        end = datetime.combine(start.date(), time(23, 59, 59), self.zone)
        return end, False

    @property
    def ap_object(self) -> dict[str, Any]:
        """The Event of FEP-8a8e, also read back by an import.

        No id: this is merged into the object of the post, as for an article.
        joinMode free lets peers answer with Join (Mobilizon, Bonfire) or
        Accept (Friendica); with answers off, joinMode external and the
        event page tell them to look there instead. The tags here are
        Hashtags; takahe adds a Mention for each person the post mentions,
        invitees among them. The tags are Mentions and Hashtags only, which
        is what Gancio accepts. The item it is about is in relatedItem.
        """
        end, display_end = self.ap_end_time
        tags: list[dict[str, Any]] = [
            {"type": "Hashtag", "name": f"#{t}"} for t in self.normalized_tags
        ]
        d: dict[str, Any] = {
            "type": "Event",
            "name": self.title,
            "content": self.html_content,
            "source": {"content": self.body, "mediaType": "text/markdown"},
            "startTime": self.local_start.isoformat(),
            "endTime": end.isoformat(),
            "timezone": self.timezone,
            "eventStatus": AP_EVENT_STATUS[EventStatus(self.status)],
            "ical:status": self.status.upper(),
            "joinMode": "free" if self.rsvp_enabled else "external",
            # Gancio reads these with a Z only
            "published": _ap_utc(self.created_time),
            "updated": _ap_utc(self.edited_time),
            "attributedTo": self.owner.actor_uri,
            "href": self.absolute_url,
            "tag": tags,
        }
        if not self.rsvp_enabled:
            d["externalParticipationUrl"] = self.absolute_url
        item = self.shown_related_item
        if item is not None:
            d["relatedItem"] = item.absolute_url
        if self.all_day:
            d["isAllDayEvent"] = True
        if not display_end:
            d["displayEndTime"] = False
        locations = self.ap_location
        if locations:
            # Mobilizon reads a VirtualLocation from a list only
            only_online = locations[0]["type"] == "VirtualLocation"
            d["location"] = locations if only_online else locations[0]
        attachments: list[dict[str, Any]] = []
        image = self._ap_image_object()
        if image:
            d["image"] = image
            attachments.append(dict(image))
        if self.online_url:
            # Mobilizon reads the online address of an event at a place from
            # this Link, and Gancio reads any Link as one
            attachments.append(
                {
                    "type": "Link",
                    "href": self.online_url,
                    "mediaType": "text/html",
                    "name": "Website",
                }
            )
            if not self.shown_place and not self.location_name and not self.address:
                d["isOnline"] = True
        if attachments:
            d["attachment"] = attachments
        return d

    def get_ap_data(self) -> dict[str, Any]:
        obj = dict(self.ap_object)
        # Mastodon shows the name, the summary and the link of an Event
        obj["summary"] = escape(self.when_and_where_text())
        if self.language:
            # the post builds contentMap from its own content, which also
            # tells the time and the link
            obj["contentMap"] = {self.language: obj["content"]}
        return {"object": obj}

    def to_post_params(self) -> dict[str, Any]:
        line = escape(self.when_and_where_text())
        link = escape(self.absolute_url)
        content = (
            f"<p>{escape(self.title)}</p><p>{line}</p>{self.html_content}"
            f'<p><a href="{link}">{link}</a></p>'
        )
        return {
            "post_type": "Event",
            "content": content,
            "content_is_html": True,
            "summary": None,
            "sensitive": False,
            "language": self.language or "",
            "extra_mentions": self.mentioned_invitees(),
        }

    def mentioned_invitees(self) -> list["TakaheIdentity"]:
        """The invitees that the post mentions, so that it reaches them: none
        while the event is private, as mentions would make its post a direct
        message; not those who block the organizer or whom it blocks."""
        if self.visibility not in (0, 1):
            return []
        if self._invitees_when_save is not None:
            pks = [i.pk for i in self._invitees_when_save]
        elif self.pk:
            pks = list(self.invitees.values_list("pk", flat=True))
        else:
            pks = []
        if not pks:
            return []
        rejecting = Takahe.get_rejecting_ids(self.owner_id)
        return list(
            TakaheIdentity.objects.filter(pk__in=pks, deleted__isnull=True).exclude(
                pk__in=rejecting
            )
        )

    def is_visible_to_identity(self, viewer: APIdentity | None) -> bool:
        """As for any piece; and a followers-only event of a member here is
        seen by those it invites, as its post reaches them."""
        if super().is_visible_to_identity(viewer):
            return True
        owner = self.owner
        return bool(
            viewer is not None
            and self.pk
            and self.local
            and self.visibility == 1
            and owner.is_active
            and not owner.restricted
            and self.invitees.filter(pk=viewer.pk).exists()
            and not viewer.is_rejecting(owner)
        )

    def invited(self, viewer: APIdentity | None) -> dict[str, Any] | None:
        """How many are invited, for a signed-in viewer, and who, for the
        organizer only; None when no one is."""
        if viewer is None or not self.local or not self.pk:
            return None
        if viewer.pk != self.owner_id:
            count = self.invitees.count()
            return {"count": count, "identities": []} if count else None
        identities = list(self.invitees.order_by("username", "domain_name"))
        if not identities:
            return None
        Takahe.prefetch_takahe_identities(identities)
        return {"count": len(identities), "identities": identities}

    def to_crosspost_params(self) -> dict[str, Any]:
        # ##obj## is the title, a link on Bluesky; the URL follows it on
        # Mastodon and Threads
        content = f"##obj##\n{self.when_and_where_text()}\n##obj_link_if_plain##"
        return {"content": content, "obj": self}

    def atproto_document_collections(self) -> set[str]:
        """A local event has a ``community.lexicon.calendar.event`` record,
        kept on the path of ``site.standard.document``: a TID key frozen in
        the metadata with the DID and the cid of the last write."""
        return {EVENT_NSID} if self.local else set()

    def to_atproto_document(self) -> dict[str, Any] | None:
        if not self.local or self.visibility != VisibilityType.Public:
            return None
        return build_event_record(self)

    def atproto_document_cover_image(self) -> bytes | None:
        """The cover for the ``media`` of the record, unless it is larger
        than the blobs of the other records; its size in pixels is kept for
        ``aspect_ratio``."""
        self._atproto_cover_size = None
        if is_missing_cover(self.cover) or not self.cover.name:
            return None
        try:
            f = self.cover.storage.open(self.cover.name, "rb")
            try:
                data = f.read()
            finally:
                f.close()
        except Exception as e:
            logger.warning(f"{self} cover read error {e}")
            return None
        if not data or len(data) > _COVER_BLOB_MAX_SIZE:
            return None
        try:
            with Image.open(io.BytesIO(data)) as image:
                self._atproto_cover_size = image.size
        except Exception:
            pass
        return data

    def atproto_document_with_cover(
        self, document: dict[str, Any], blob: dict[str, Any]
    ) -> dict[str, Any]:
        media: dict[str, Any] = {"content": blob, "role": "header"}
        size = getattr(self, "_atproto_cover_size", None)
        if size and size[0] > 0 and size[1] > 0:
            media["aspect_ratio"] = {"width": size[0], "height": size[1]}
        return {**document, "media": [media]}

    @property
    def atproto_record_ref(self) -> dict[str, str] | None:
        """Strong ref (uri and cid) of the event record in the organizer's
        repository, which answers point at; None while the event has none:
        not local, not public, never written, or written to an account that
        is no longer linked."""
        uri = self.atproto_document_uri
        cid = (self.metadata or {}).get("atproto_document_cid")
        return {"uri": uri, "cid": cid} if uri and cid else None

    def atproto_keeps_records(self) -> bool:
        """An event record that exists is kept up to date, so that other
        apps do not show an old time, or a cancelled event as scheduled."""
        metadata = self.metadata or {}
        did = metadata.get("atproto_document_did")
        if not self.local or not metadata.get("atproto_document_rkey") or not did:
            return False
        account = self.owner.user.bluesky if self.owner.user_id else None
        return account is not None and account.uid == did

    def delete_crossposts(self) -> None:
        super().delete_crossposts()
        self.drop_answer_records()

    def make_private(
        self, withdraw_crossposts: bool = False, batch: bool = False
    ) -> tuple[bool, list[int]]:
        changed, narrowed = super().make_private(withdraw_crossposts, batch)
        # a withdrawal drops them already, through delete_crossposts
        if changed and not withdraw_crossposts:
            self.drop_answer_records()
        return changed, narrowed

    def drop_answer_records(self) -> None:
        """Have the answer records that members here published to this event
        deleted from their repositories; a failure is logged, as the change
        of the event stands without it."""
        if not self.local or not self.pk:
            return
        try:
            drop_answer_records(self.pk, self.all_post_ids)
        except Exception as e:
            logger.warning(f"{self} answer records cleanup error {e}")

    @staticmethod
    def atmo_rsvp_url(ref: dict[str, str] | None) -> str | None:
        """The page of atmo.rsvp, an event app of the Atmosphere, that shows
        the event record ``ref`` (from atproto_record_ref) and its answers."""
        parts = ref["uri"].removeprefix("at://").split("/") if ref else []
        if len(parts) != 3:
            return None
        return ATMO_RSVP_EVENT_URL.format(did=parts[0], rkey=parts[2])

    @classmethod
    def visible_at(
        cls,
        place_ids: list[int],
        now: datetime,
        viewer: "User | AnonymousUser | None",
        limit: int = PLACE_EVENTS_LIMIT,
    ) -> list[Self]:
        """Events at the places that ``viewer`` may see: those that may not
        be over yet, the soonest first, then those over, the latest first;
        ``limit`` of each, in three queries and those of the visibility rule.
        Event.is_over tells which of the first are over."""
        visible = (
            cls.objects.filter(place_id__in=place_ids)
            .filter(q_piece_visible_to_user(viewer))  # pyrefly: ignore[bad-argument-type]
            .annotate(ends=ends_bound())
            .select_related("owner")
        )
        events = [
            *visible.filter(ends__gt=now).order_by("start_time", "pk")[:limit],
            *visible.filter(ends__lte=now).order_by("-start_time", "-pk")[:limit],
        ]
        Takahe.prefetch_takahe_identities([e.owner for e in events])
        return events

    @classmethod
    def place_from_ap_location(
        cls, location: Any, may_fetch: bool = False
    ) -> Place | None:
        """The live place here that the location of an event from a peer
        names by its id or url: a place page of this site or of a NeoDB peer,
        or an OpenStreetMap element (openstreetmap.org or places.pub). Never
        by name or coordinates, so the places of Mobilizon and Gancio, whose
        ids are their own pages, match none."""
        for url in _ap_location_urls(location):
            if place := _place_at(url, may_fetch):
                return place
        return None

    @classmethod
    def fields_from_ap_event(
        cls, post: "Post", obj: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The fields of an event from its AS object; None with no start.
        Times are read as takahe reads them for the prune."""
        times = read_event_times(obj)
        if times is None:
            return None
        start, end, all_day = times.start, times.end, times.all_day
        if all_day:
            # the dates as written, in the zone of the event when it names one
            start, end = local_times(
                start.date(),
                None,
                end.date() if end else None,
                None,
                times.zone or ZoneInfo("UTC"),
                True,
            )
        elif not times.end_shown:
            end = None
        source = obj.get("source")
        if (
            isinstance(source, dict)
            and source.get("mediaType") == "text/markdown"
            and isinstance(source.get("content"), str)
        ):
            body = source["content"]
        else:
            content = obj.get("content")
            body = md(content) if isinstance(content, str) else ""
        tags = [
            t["name"].lstrip("#")
            for t in _as_list(obj.get("tag"))
            if isinstance(t, dict)
            and t.get("type") == "Hashtag"
            and isinstance(t.get("name"), str)
        ]
        online = ""
        # a VirtualLocation, else the Link that Mobilizon names Website
        links = [
            loc.get("url")
            for loc in _as_list(obj.get("location"))
            if isinstance(loc, dict) and loc.get("type") == "VirtualLocation"
        ] + [
            a.get("href") or a.get("url")
            for a in _as_list(obj.get("attachment"))
            if isinstance(a, dict)
            and a.get("type") == "Link"
            and a.get("name") == "Website"
        ]
        for url in links:
            # a link that is not http or https is dropped
            if _is_http_url(url) and online_url_ok(url):
                online = url
                break
        return {
            "title": (first_str(obj.get("name")) or "")[:500],
            "body": body,
            "start_time": start.astimezone(UTC),
            "end_time": end.astimezone(UTC) if end else None,
            "timezone": times.zone.key if times.zone else "UTC",
            "all_day": all_day,
            "status": _STATUS_FROM_AP.get(ap_event_status(obj), EventStatus.CONFIRMED),
            "location_name": "",
            "address": "",
            "online_url": online,
            "language": (post.language or "")[:8],
            "tags": _normalize_tags(tags),
            "rsvp_enabled": rsvp_dialect(obj) is not None,
        }

    @staticmethod
    def _fields_differ(event: "Event", fields: dict[str, Any]) -> bool:
        for k, v in fields.items():
            if k in ("place", "related_item"):
                if getattr(event, f"{k}_id") != (v.pk if v else None):
                    return True
            elif getattr(event, k) != v:
                return True
        return False

    @classmethod
    def update_by_ap_object(
        cls,
        owner: APIdentity,
        item: Item | None,
        obj: dict[str, Any],
        post: "Post",
        crosspost: bool | None = None,
        place: Place | None = None,
    ) -> "Event | None":
        """Keep the event of a peer at ``place``, a place of this catalog,
        so that the place page lists it; ``item`` is what it is about. The
        post stays the record: this piece is made again from it."""
        if post.local or place is None:
            return None
        existing = cls.get_by_post_id(post.pk)
        if existing is None and isinstance(obj.get("id"), str):
            # a pruned and fetched again post has a new pk
            existing = cls.objects.filter(owner=owner, remote_id=obj["id"]).first()
        if existing is not None and existing.owner_id != owner.pk:
            logger.warning(f"event owner mismatch: {existing.owner_id} {owner.pk}")
            return None
        d = cls.fields_from_ap_event(post, obj)
        if d is None:
            logger.warning(f"event {obj.get('id')} has no start time")
            return None
        published = parse_time(obj.get("published")) or post.published
        updated = parse_time(obj.get("updated"))
        d["place"] = place
        d["related_item"] = None if isinstance(item, Place) else item
        d["visibility"] = Takahe.visibility_t2n(post.visibility)
        if existing is not None:
            # without updated, as from a peer that does not send it, the
            # update is applied
            if (
                updated is not None and existing.edited_time >= updated
            ) or not cls._fields_differ(existing, d):
                # stale, or a redelivery that changes nothing kept here
                existing.relink_post_id(post.pk)
                return existing
            for k, v in d.items():
                setattr(existing, k, v)
            existing.edited_time = updated or existing.edited_time
            # calendar clients take a change only with a higher SEQUENCE
            existing.sequence += 1
            existing.save(
                update_fields=[*d, "edited_time", "sequence"],
                post_when_save=False,
                link_post_id=post.pk,
            )
            return existing
        edited = updated or published
        event = cls(
            **d,
            owner=owner,
            local=False,
            remote_id=obj.get("id"),
            created_time=published,
            edited_time=edited,
        )
        event.previous_visibility = d["visibility"]
        event.save(post_when_save=False, link_post_id=post.pk)
        return event

    def to_indexable_doc(self) -> dict[str, Any]:
        items = [i for i in (self.place, self.related_item) if i is not None]
        doc: dict[str, Any] = {
            "content": [t for t in (self.title, self.body, self.location_name) if t],
            "tag": [
                t
                for t in (TagModel.deep_cleanup_title(s) for s in self.normalized_tags)
                if t and t != "_"
            ],
        }
        if items:
            doc["item_id"] = [i.pk for i in items]
            doc["item_class"] = [i.__class__.__name__ for i in items]
            doc["item_title"] = [t for i in items for t in i.to_indexable_titles()]
        return doc


_UNSET: Any = object()


def _answer_ref(row: PostInteraction) -> dict[str, str] | None:
    ref = (row.metadata or {}).get(Takahe.ANSWER_RECORD_KEY)
    return ref if isinstance(ref, dict) and ref.get("rkey") else None


def _set_answer_ref(
    row_pk: int,
    ref: dict[str, str] | None,
    answer: tuple[str | None, bool] | None = None,
    if_ref: Any = _UNSET,
) -> bool:
    """Set or, with None, clear the record key of an answer, in a short lock
    of its row: only while it still gives ``answer`` (value, standing) and
    still has the key ``if_ref``, when given. False when it changed."""
    with transaction.atomic(using="takahe"):
        row = PostInteraction.objects.select_for_update().filter(pk=row_pk).first()
        if row is None:
            return True
        standing = row.state in Takahe._LIVE_INTERACTION
        if answer is not None and (row.value, standing) != answer:
            return False
        if if_ref is not _UNSET and _answer_ref(row) != if_ref:
            return False
        metadata = dict(row.metadata or {})
        if ref is None:
            if metadata.pop(Takahe.ANSWER_RECORD_KEY, None) is None:
                return True
        elif metadata.get(Takahe.ANSWER_RECORD_KEY) == ref:
            return True
        else:
            metadata[Takahe.ANSWER_RECORD_KEY] = ref
        row.metadata = metadata or None
        row.save(update_fields=["metadata"])
        return True


def _record_ref_of(event_pk: int) -> dict[str, str] | None:
    event = Event.objects.filter(pk=event_pk).select_related("owner").first()
    return event.atproto_record_ref if event else None


def drop_answer_records(event_pk: int, post_ids: list[int]) -> None:
    """Have the answer records of members here to the posts ``post_ids`` of
    an event deleted from their repositories by a job, at most
    ANSWER_RECORD_CLEANUP_LIMIT, the newest first. The answers stay."""
    if not post_ids:
        return
    refs: list[tuple[int, int, str, str, int]] = []
    for row in PostInteraction.objects.filter(
        post_id__in=post_ids,
        type="rsvp",
        metadata__has_key=Takahe.ANSWER_RECORD_KEY,
    ).order_by("-pk")[:ANSWER_RECORD_CLEANUP_LIMIT]:
        ref = _answer_ref(row)
        if ref:
            refs.append(
                (row.pk, row.identity_id, ref["rkey"], ref.get("did", ""), event_pk)
            )
    if refs:
        django_rq.get_queue("mastodon").enqueue(delete_answer_records, refs)


def delete_answer_records(
    refs: list[tuple[int, int, str, str, int]], attempt: int = 0
) -> None:
    """Delete answer records, each given as (row, identity, rkey, DID,
    event), from the repositories of their members, and forget their keys.
    The refs come with the job, so that it works also after the rows are
    gone. A record is kept while an answer standing on the post of an event
    that has a record again claims it, as an answer given anew writes its
    record under the same key. After the first failure in a repository its
    other records wait too; the job tries those again later, at most
    ANSWER_DELETE_TRIES times, keeping their keys meanwhile. One in a
    repository that its member no longer links is forgotten, as no
    credentials for it remain."""
    users = dict(
        APIdentity.objects.filter(
            pk__in={ref[1] for ref in refs}, user__isnull=False
        ).values_list("pk", "user_id")
    )
    accounts = {
        a.user.pk: a
        for a in BlueskyAccount.objects.filter(
            user_id__in=users.values()
        ).select_related("user")
        if a.user
    }
    # the post of each event that has a record again: the records that the
    # answers standing on it claim are theirs now
    current_posts: set[int] = set()
    for event in Event.objects.filter(pk__in={ref[4] for ref in refs}).select_related(
        "owner"
    ):
        if event.atproto_record_ref is not None and event.latest_post_id:
            current_posts.add(event.latest_post_id)
    claimed: set[tuple[str, str]] = set()
    for row in PostInteraction.objects.filter(
        post_id__in=current_posts,
        type="rsvp",
        state__in=Takahe._LIVE_INTERACTION,
        metadata__has_key=Takahe.ANSWER_RECORD_KEY,
    ):
        ref = _answer_ref(row)
        if ref:
            claimed.add((ref["rkey"], ref.get("did", "")))
    failed: set[str] = set()
    left: list[tuple[int, int, str, str, int]] = []
    for ref in refs:
        row_pk, identity_pk, rkey, did, _event_pk = ref
        if (rkey, did) in claimed:
            continue
        if did in failed:
            left.append(ref)
            continue
        account = accounts.get(users.get(identity_pk))
        try:
            if account is not None and account.uid == did:
                account.delete_record(RSVP_NSID, rkey)
            _set_answer_ref(row_pk, None, if_ref={"rkey": rkey, "did": did})
        except Exception as e:
            failed.add(did)
            left.append(ref)
            logger.warning(f"answer {row_pk} record delete error {e}")
    if not left:
        return
    if attempt + 1 >= ANSWER_DELETE_TRIES:
        logger.warning(f"{len(left)} answer records left after {attempt + 1} tries")
        return
    django_rq.get_queue("mastodon").enqueue_in(
        ANSWER_DELETE_RETRY_DELAY * 3**attempt,
        delete_answer_records,
        left,
        attempt + 1,
    )


def sync_answer_record(post_pk: int, identity_pk: int) -> None:
    """Write, change or delete the ``community.lexicon.calendar.rsvp``
    record of a member's answer to a local event, in the member's
    repository; queued by Takahe.set_rsvp. It is written while the event is
    public and has a record, and the member links an account and publishes
    records; else a record written before is deleted. A failure is logged:
    the answer stands without its record."""
    try:
        _sync_answer_record(post_pk, identity_pk)
    except Exception as e:
        logger.warning(f"answer record of {identity_pk} on post {post_pk} error {e}")


# rounds of a sync while the answer keeps changing under it; each change
# queues a sync of its own anyway
_ANSWER_SYNC_ROUNDS = 3


def _sync_answer_record(post_pk: int, identity_pk: int) -> None:
    """The repository is written with no lock held, as a PDS may take
    seconds; the key of the record is stored before a write, so that a drop
    or a take-back finds it, and the answer is checked again after it."""
    event = Event.get_by_post_id(post_pk)
    if event is None or not event.local:
        return
    identity = APIdentity.objects.filter(pk=identity_pk, local=True).first()
    user = identity.user if identity else None
    account = user.bluesky if user else None
    publish = bool(user and account and user.preference.bluesky_publish_records)
    # the record this job wrote: a take-back that ran during the write may
    # have cleared its key before the record was there to delete
    written: dict[str, str] | None = None
    for _round in range(_ANSWER_SYNC_ROUNDS):
        row = (
            PostInteraction.objects.filter(
                type="rsvp", identity_id=identity_pk, post_id=post_pk
            )
            .order_by("-pk")
            .first()
        )
        if row is None:
            return
        ref = _answer_ref(row)
        standing = row.state in Takahe._LIVE_INTERACTION
        answer = (row.value, standing)
        subject = _record_ref_of(event.pk)
        if standing and row.value in RSVP_STATUS and subject and publish and account:
            rkey = (
                ref["rkey"]
                if ref and ref.get("did") == account.uid
                else build_answer_rkey(event, identity_pk)
            )
            new_ref: dict[str, str] | None = {"rkey": rkey, "did": account.uid}
            if not _set_answer_ref(row.pk, new_ref, answer):
                continue
            record = build_answer_record(subject, row.value or "", row.published)
            account.put_record(RSVP_NSID, rkey, record)
            written = new_ref
            if _record_ref_of(event.pk) is None:
                # the event stopped being public meanwhile
                account.delete_record(RSVP_NSID, rkey)
                _set_answer_ref(row.pk, None, if_ref=new_ref)
                return
        else:
            target = ref or written
            if not target:
                return
            if account and account.uid == target.get("did"):
                account.delete_record(RSVP_NSID, target["rkey"])
            written = None
            new_ref = None
        if _set_answer_ref(row.pk, new_ref, answer):
            return
    logger.warning(f"answer of {identity_pk} on post {post_pk} kept changing")


def drop_records_of_account(account: BlueskyAccount) -> None:
    """Delete from the repository of an account being unlinked the event
    records and the answer records written to it, at most
    UNLINK_RECORD_LIMIT of each, the newest first, and have the answers of
    others to those events deleted too: none of them could be changed or
    deleted later. Best effort: it runs in the unlink request, so it stops
    at the first failure of the repository."""
    user_pk = account.user.pk if account.user else None
    did = account.uid
    if not user_pk or not did:
        return
    if BlueskyAccount.objects.filter(user_id=user_pk, uid=did).exists():
        # the same repository is still linked
        return
    identity = APIdentity.objects.filter(user_id=user_pk).first()
    if identity is None:
        return
    events = Event.objects.filter(
        owner=identity, local=True, metadata__atproto_document_did=did
    ).order_by("-start_time")[:UNLINK_RECORD_LIMIT]
    for event in events:
        try:
            account.delete_record(EVENT_NSID, event.atproto_document_rkey())
        except Exception as e:
            logger.warning(f"{event} unlink record delete error {e}")
            return
        with transaction.atomic():
            locked = Event.objects.select_for_update().filter(pk=event.pk).first()
            if locked is not None:
                for key in (
                    "atproto_document_rkey",
                    "atproto_document_did",
                    "atproto_document_cid",
                ):
                    locked.metadata.pop(key, None)
                locked.save(
                    update_fields=["metadata"],
                    post_when_save=False,
                    index_when_save=False,
                )
        event.drop_answer_records()
    rows = PostInteraction.objects.filter(
        type="rsvp",
        identity_id=identity.pk,
        **{f"metadata__{Takahe.ANSWER_RECORD_KEY}__did": did},
    ).order_by("-pk")[:UNLINK_RECORD_LIMIT]
    for row in rows:
        ref = _answer_ref(row)
        if not ref:
            continue
        try:
            account.delete_record(RSVP_NSID, ref["rkey"])
        except Exception as e:
            logger.warning(f"answer {row.pk} unlink record delete error {e}")
            return
        _set_answer_ref(row.pk, None, if_ref=ref)
