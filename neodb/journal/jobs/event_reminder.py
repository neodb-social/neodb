"""Reminders of the events that members here are going to."""

import logging
from datetime import UTC, datetime, time, timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from common.event_time import (
    LONGEST_EVENT,
    NO_START_KEPT,
    ap_event_status,
    read_event_times,
)
from common.models import BaseJob, JobManager
from journal.models import Event, EventStatus
from journal.models.attending import live_posts_of
from takahe.models import Post, PostInteraction, TimelineEvent
from takahe.utils import Takahe

logger = logging.getLogger(__name__)

# how long before its start a member is reminded of an event
REMIND_BEFORE = timedelta(hours=24)
_DELETED = ("deleted", "deleted_fanned_out")


def _peer_start(type_data: object) -> datetime | None:
    """The start of a peer's event that is not cancelled; an all-day event
    starts at midnight of its first day in its zone, or in UTC."""
    obj = type_data.get("object") if isinstance(type_data, dict) else None
    if not isinstance(obj, dict) or ap_event_status(obj) == "EventCancelled":
        return None
    times = read_event_times(obj)
    if times is None:
        return None
    if times.all_day:
        return datetime.combine(times.start.date(), time(0), times.zone or UTC)
    return times.start


def due_events(now: datetime) -> dict[int, datetime]:
    """The event posts that start after ``now`` and within REMIND_BEFORE,
    not cancelled, each with its start.

    A local event is found by the start of its piece. A peer's event is read
    from its post, with the shared parser, among the posts that the prune
    still keeps as maybe not over (made within NO_START_KEPT and
    LONGEST_EVENT) and that a member here is going to: so the work grows with
    the answers of members here to events of the last year, never with all
    answers or all events.
    """
    due: dict[int, datetime] = {}
    starts = dict(
        Event.objects.filter(
            local=True, start_time__gt=now, start_time__lte=now + REMIND_BEFORE
        )
        .exclude(status=EventStatus.CANCELLED)
        .values_list("pk", "start_time")
    )
    for piece_id, post_id in live_posts_of(list(starts)).items():
        due[post_id] = starts[piece_id]
    going = PostInteraction.objects.filter(
        post_id=OuterRef("pk"),
        type="rsvp",
        state__in=["new", "fanned_out"],
        value__in=["going", "maybe"],
        identity__local=True,
    )
    peers = (
        Post.objects.filter(
            local=False,
            type=Post.Types.event,
            created__gt=now - NO_START_KEPT - LONGEST_EVENT,
        )
        .exclude(state__in=_DELETED)
        .filter(Exists(going))
        .values_list("pk", "type_data")
    )
    for pk, type_data in peers.iterator():
        start = _peer_start(type_data)
        if start is not None and now < start <= now + REMIND_BEFORE:
            due[pk] = start
    return due


def remind(post_id: int, identity_id: int, start: datetime) -> bool:
    """Reminds a member of an event that starts at ``start``, once for that
    start: the start is kept in the metadata of the answer, so an event moved
    to another time reminds again and a second run does not. False when the
    answer was taken back or is not going or maybe, or the event is gone."""
    stamp = start.astimezone(UTC).isoformat()
    with transaction.atomic(using="takahe"):
        # the post first, then the answer, as everywhere answers change
        post = (
            Post.objects.select_for_update(no_key=True)
            .filter(pk=post_id)
            .exclude(state__in=_DELETED)
            .first()
        )
        if post is None:
            return False
        row = (
            PostInteraction.objects.select_for_update()
            .filter(type="rsvp", identity_id=identity_id, post=post)
            .order_by("-pk")
            .first()
        )
        if (
            row is None
            or row.state not in ["new", "fanned_out"]
            or row.value not in ["going", "maybe"]
        ):
            return False
        meta = dict(row.metadata) if isinstance(row.metadata, dict) else {}
        if meta.get("reminded") == stamp:
            return False
        meta["reminded"] = stamp
        row.metadata = meta
        row.save(update_fields=["metadata"])
        TimelineEvent.objects.create(
            identity_id=identity_id,
            type=TimelineEvent.Types.event_reminder,
            subject_post=post,
            subject_identity_id=post.author_id,
        )
    return True


def remind_events(now: datetime | None = None) -> int:
    """Reminds the members here going or maybe to events that start soon.
    One that fails is logged and the others go on. Returns how many were
    reminded."""
    now = now or timezone.now()
    sent = 0
    for post_id, start in due_events(now).items():
        post = Post.objects.filter(pk=post_id).exclude(state__in=_DELETED).first()
        if post is None:
            continue
        try:
            members = Takahe.attendees_here(post)
        except Exception:
            logger.exception(f"unable to read the attendees of event post {post_id}")
            continue
        for identity_id in members:
            try:
                sent += remind(post_id, identity_id, start)
            except Exception:
                logger.exception(f"unable to remind {identity_id} of {post_id}")
    return sent


@JobManager.register
class EventReminder(BaseJob):
    @classmethod
    def get_interval(cls) -> timedelta:
        return timedelta(minutes=15)

    def run(self) -> None:
        sent = remind_events()
        logger.info(f"Event reminders sent: {sent}")
