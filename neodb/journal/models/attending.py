"""The events of a member: those it organizes and those it answered going or
maybe to, here and on other servers. The My events page, its API and the
private calendar feed read them from here."""

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from django.conf import settings
from django.utils import timezone

from common.event_time import read_event_times
from takahe.models import Post, PostInteraction
from takahe.utils import Takahe
from users.models import APIdentity

from .common import PiecePost
from .event import Event

logger = logging.getLogger(__name__)

# how many organized events, and how many answers, are read for a member;
# the newest of each
EVENTS_READ = 1000
_DELETED = ("deleted", "deleted_fanned_out")


def live_posts_of(piece_ids: list[int]) -> dict[int, int]:
    """The post of each event piece: its latest, when that is not deleted. A
    post replaced by a change of visibility is deleted, and purged later."""
    post_of: dict[int, int] = {}
    for piece_id, post_id in (
        PiecePost.objects.filter(piece_id__in=piece_ids)
        .order_by("pk")
        .values_list("piece_id", "post_id")
    ):
        post_of[piece_id] = post_id
    live = set(
        Post.objects.filter(pk__in=list(post_of.values()))
        .exclude(state__in=_DELETED)
        .values_list("pk", flat=True)
    )
    return {piece: post for piece, post in post_of.items() if post in live}


@dataclass(frozen=True)
class EventEntry:
    post_id: int
    start: datetime
    over_at: datetime
    # going or maybe; None for an event the member organizes
    answer: str | None


def event_entries(
    identity: APIdentity, now: datetime | None = None
) -> tuple[list[EventEntry], list[EventEntry]]:
    """The events that are not over, the soonest first, and those over, the
    latest first. Of an event organized here, every visibility; of one
    answered, only while the member still sees it and the organizer did not
    decline the answer."""
    now = now or timezone.now()
    entries: dict[int, EventEntry] = {}
    organized = list(
        Event.objects.filter(owner=identity, local=True).order_by("-start_time")[
            :EVENTS_READ
        ]
    )
    post_of = live_posts_of([e.pk for e in organized])
    for event in organized:
        post_id = post_of.get(event.pk)
        if post_id is not None:
            entries[post_id] = EventEntry(
                post_id, event.start_time, event.ends_at, None
            )
    answers: dict[int, str] = {}
    for post_id, value, metadata in (
        PostInteraction.objects.filter(
            identity_id=identity.pk,
            type="rsvp",
            state__in=["new", "fanned_out"],
            value__in=["going", "maybe"],
        )
        .order_by("-pk")
        .values_list("post_id", "value", "metadata")[:EVENTS_READ]
    ):
        if isinstance(metadata, dict) and metadata.get("approval") == "rejected":
            continue
        answers.setdefault(post_id, value)
    posts = Takahe.filter_posts_visible_to(
        Post.objects.filter(pk__in=list(answers), type="Event").exclude(
            state__in=_DELETED
        ),
        identity.pk,
    ).values_list("pk", "type_data")
    for post_id, type_data in posts:
        obj = type_data.get("object") if isinstance(type_data, dict) else None
        times = read_event_times(obj) if isinstance(obj, dict) else None
        if times is None or post_id in entries:
            continue
        entries[post_id] = EventEntry(
            post_id, times.start, times.over_at, answers[post_id]
        )
    upcoming = sorted(
        (e for e in entries.values() if e.over_at > now),
        key=lambda e: (e.start.astimezone(UTC), e.post_id),
    )
    past = sorted(
        (e for e in entries.values() if e.over_at <= now),
        key=lambda e: (e.start.astimezone(UTC), e.post_id),
        reverse=True,
    )
    return upcoming, past


def entry_events(
    entries: list[EventEntry],
) -> list[tuple[EventEntry, Post, Event, bool]]:
    """Each entry with its post and its event: the piece kept here, else
    one made from the post of a peer's event and not saved (False)."""
    post_ids = [e.post_id for e in entries]
    posts = {
        p.pk: p
        for p in Post.objects.filter(pk__in=post_ids).select_related(
            "author", "author__domain", "preview_card"
        )
    }
    links: dict[int, int] = {}
    for post_id, piece_id in (
        PiecePost.objects.filter(post_id__in=post_ids)
        .order_by("pk")
        .values_list("post_id", "piece_id")
    ):
        links.setdefault(post_id, piece_id)
    pieces = {
        e.pk: e
        for e in Event.objects.filter(pk__in=list(links.values())).select_related(
            "place", "owner"
        )
    }
    result: list[tuple[EventEntry, Post, Event, bool]] = []
    for entry in entries:
        post = posts.get(entry.post_id)
        if post is None:
            continue
        piece = pieces.get(links.get(post.pk, 0))
        if piece is not None:
            result.append((entry, post, piece, True))
            continue
        try:
            event = None if post.local else _event_of_post(post)
        except Exception:
            # one event a peer sent in a form not foreseen leaves out only it
            logger.exception(f"unable to read the event of post {post.pk}")
            continue
        if event is not None:
            result.append((entry, post, event, False))
    return result


def calendar_entries(
    entries: list[EventEntry],
) -> list[tuple[Event, str | None, str | None]]:
    """What the iCalendar writer needs of each event: its event, and the UID
    and URL of a peer's event, which stay the same whether a piece of it is
    kept here or not."""
    result: list[tuple[Event, str | None, str | None]] = []
    for _, post, event, _ in entry_events(entries):
        if post.local:
            result.append((event, None, None))
            continue
        uid = hashlib.sha256((post.object_uri or "").encode()).hexdigest()[:32]
        result.append((event, f"{uid}@{settings.SITE_DOMAIN}", post.url))
    return result


def _event_of_post(post: Post) -> Event | None:
    """An event that is not saved, of the post of a peer's event."""
    obj = Takahe.event_object(post)
    fields = Event.fields_from_ap_event(post, obj) if obj else None
    if fields is None:
        return None
    details = post.converted_details or {}
    fields["location_name"] = (details.get("venue") or "")[:500]
    fields["address"] = (details.get("address") or "")[:1000]
    fields.pop("rsvp_enabled", None)
    published = post.published or timezone.now()
    edited = post.edited or published
    return Event(
        **fields,
        created_time=published,
        edited_time=edited,
        # no SEQUENCE comes with a peer's event: one more for each minute
        # between the first and the last version
        sequence=max(int((edited - published).total_seconds()) // 60, 0),
    )
