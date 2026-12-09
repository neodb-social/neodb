from enum import IntEnum
from typing import cast

from django.contrib.auth.decorators import login_required
from django.db.models import Q, QuerySet
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from catalog.models import Item, ItemCategory, PodcastEpisode
from common.models import SiteConfig
from common.models.misc import int_
from common.validators import get_safe_referer_url
from journal.models import (
    CrosspostRetry,
    Piece,
    Rating,
    ShelfType,
    attach_reading_progress,
)
from journal.models.common import (
    pieces_by_post_id,
    prefetch_pieces_for_posts,
    q_owned_piece_visible_to_user,
)
from journal.search import JournalIndex, JournalQueryParser
from social.feed_grouping import FeedEvent, FeedEventGroup, group_feed_events
from takahe.models import Post, PostInteraction, TimelineEvent
from takahe.utils import Takahe

from .templatetags.social_posts import PUBLIC_VISIBILITIES
from users.models import APIdentity
from users.notices import notice_closed

PAGE_SIZE = 10
# notifications about an event that one must still see to be shown it
_SEEN_EVENT_TYPES = ("event_updated", "event_reminder")
MAX_UNREAD_DISPLAY = 99
_all_notification_types = [
    "liked",
    "boosted",
    "mentioned",
    "followed",
    "follow_requested",
    *Takahe.EVENT_NOTIFICATION_TYPES,
]
# what event_updated tells, by the keys of common.event_time.event_changes
_EVENT_CHANGE_TEXT = {
    "cancelled": _("It is cancelled."),
    "uncancelled": _("It is no longer cancelled."),
    "time": _("The time changed."),
    "place": _("The place changed."),
    "online": _("The online link changed."),
}
_urgent_notification_types = [
    "mentioned",
    "follow_requested",
]


class FeedType(IntEnum):
    """Which timeline the home feed shows. Values are part of the ``?typ=``
    query string of ``social:data``, so they must stay stable."""

    following = 0
    focus = 1  # marks and reviews from those you follow
    local = 2
    world = 3


# Public timelines are opt-in per site; the switch lives in Manage > Feed.
_PUBLIC_FEED_OPTIONS = {
    FeedType.local: "feed_show_local",
    FeedType.world: "feed_show_world",
}

_FEED_TITLES = {
    FeedType.following: _("Activities from those you follow"),
    FeedType.focus: _("Activities from those you follow"),
    FeedType.local: _("Activities on this site"),
    FeedType.world: _("Activities from the fediverse"),
}


def _feed_enabled(typ: int) -> bool:
    option = _PUBLIC_FEED_OPTIONS.get(cast(FeedType, typ))
    return getattr(SiteConfig.system, option) if option else True


def _public_posts(typ: int, identity: APIdentity) -> QuerySet[Post]:
    """Public posts for the local or world timeline, newest first.

    Ordered by id rather than published time, because the HTMX cursor pages
    with ``id__lt``; the two must agree or rows are skipped or repeated.
    """
    posts = (
        Post.objects.not_hidden()
        .public()
        .not_restricted()
        .exclude(author__discoverable=False)
        .not_blocked_by(identity.takahe_identity)
    )
    if typ == FeedType.local:
        posts = posts.filter(local=True)
    return posts.order_by("-id")


# unread notifications about events checked at once for whether the member
# still sees the event
_HIDDEN_CHECKED = 200


def _see_hidden_event_notifications(identity_pk: int) -> int:
    """Marks as seen the newest unread notifications about events that the
    member can no longer see, which the list leaves out, so that the count
    and the dot leave them out too; how many it marked."""
    rows = dict(
        TimelineEvent.objects.filter(
            Q(type__in=_SEEN_EVENT_TYPES)
            | Q(type="mentioned", subject_post__in_reply_to__isnull=True),
            identity_id=identity_pk,
            seen=False,
            subject_post__type="Event",
        )
        .order_by("-created")
        .values_list("pk", "subject_post_id")[:_HIDDEN_CHECKED]
    )
    if not rows:
        return 0
    visible = set(
        Takahe.filter_posts_visible_to(
            Post.objects.filter(pk__in=set(rows.values())), identity_pk
        ).values_list("pk", flat=True)
    )
    hidden = [pk for pk, post_id in rows.items() if post_id not in visible]
    if hidden:
        TimelineEvent.objects.filter(pk__in=hidden).update(seen=True)
    return len(hidden)


def _unread(identity_pk: int, limit: int, undismissed: bool) -> list[bool]:
    """Of the newest unread notifications, whether each is about an event,
    which the member may no longer see."""
    events = Takahe.get_events(identity_pk, _all_notification_types).filter(seen=False)
    if undismissed:
        events = events.filter(dismissed=False)
    return [
        post_type == "Event" and (kind in _SEEN_EVENT_TYPES or kind == "mentioned")
        for kind, post_type in events.values_list("type", "subject_post__type")[:limit]
    ]


def _unread_count(user) -> str | int:
    """Unread notifications for the bell in the page header, capped for display."""
    identity_pk = user.identity.pk
    unread = _unread(identity_pk, MAX_UNREAD_DISPLAY + 1, True)
    if any(unread) and _see_hidden_event_notifications(identity_pk):
        unread = _unread(identity_pk, MAX_UNREAD_DISPLAY + 1, True)
    if len(unread) > MAX_UNREAD_DISPLAY:
        return f"{MAX_UNREAD_DISPLAY}+"
    return len(unread)


def _add_interaction_to_events(events, identity_id):
    interactions = PostInteraction.objects.filter(
        identity_id=identity_id,
        post_id__in=[event.subject_post_id for event in events],
        type__in=["like", "boost"],
        state__in=["new", "fanned_out"],
    ).values_list("post_id", "type")
    for event in events:
        if event.subject_post_id:
            event.subject_post.liked_by_current_user = (
                event.subject_post_id,
                "like",
            ) in interactions
            event.subject_post.boosted_by_current_user = (
                event.subject_post_id,
                "boost",
            ) in interactions
    Takahe.prefetch_rsvp(
        [event.subject_post for event in events if event.subject_post_id], identity_id
    )


def in_progress_context(identity: APIdentity) -> dict:
    """What the viewer is in the middle of. Pages showing it load the player."""
    podcast_ids = [
        member.item_id
        for member in identity.shelf_manager.get_latest_members(
            ShelfType.PROGRESS, ItemCategory.Podcast
        )
    ]
    recent_podcast_episodes = list(
        PodcastEpisode.objects.filter(program_id__in=podcast_ids)
        .select_related("program")
        .order_by("-pub_date")[:10]
    )
    book_members = list(
        identity.shelf_manager.get_latest_members(ShelfType.PROGRESS, ItemCategory.Book)
        .select_related("current_progress")
        # Cards skip the metadata JSON.
        .prefetch_related(
            "item",
            Item.external_resources_prefetch(lookup="item__external_resources"),
        )[:10]
    )
    attach_reading_progress(book_members)
    return {
        "recent_podcast_episodes": recent_podcast_episodes,
        "books_in_progress": [member.item for member in book_members],
    }


@require_http_methods(["GET"])
@login_required
def feed(request, typ=FeedType.following):
    if not _feed_enabled(typ):
        raise Http404
    user = request.user
    data: dict[str, object] = {"unread": _unread_count(user)}
    data["feed_type"] = typ
    data["feed_title"] = _FEED_TITLES.get(typ, _FEED_TITLES[FeedType.following])
    data["show_local_feed"] = SiteConfig.system.feed_show_local
    data["show_world_feed"] = SiteConfig.system.feed_show_world
    data.update(in_progress_context(user.identity))
    return render(request, "feed.html", data)


def focus(request):
    return feed(request, typ=FeedType.focus)


def local(request):
    return feed(request, typ=FeedType.local)


def world(request):
    return feed(request, typ=FeedType.world)


@require_http_methods(["GET"])
@login_required
def search(request):
    user = request.user
    data = {
        "unread": _unread_count(user),
        "search_scope": "post",
        "scope_counts": JournalIndex.instance().count_by_scope(
            request.GET.get("q", default=""), user.identity
        ),
    }
    return render(request, "search_feed.html", data)


@login_required
@require_http_methods(["GET"])
def search_data(request):
    identity_id = request.user.identity.pk
    page = int_(request.GET.get("lastpage")) + 1
    q = JournalQueryParser(request.GET.get("q", default=""), page, page_size=PAGE_SIZE)
    q.filter_by_owner(request.user.identity)
    q.filter_by_scope("post")
    q.sort(["created:desc"])
    index = JournalIndex.instance()
    if q:
        r = index.search(q)
        events = [
            PostEvent(p)
            for p in r.posts.select_related("author", "preview_card")
            .prefetch_related("attachments", "mentions")
            .order_by("-id")
        ]
        _add_interaction_to_events(events, identity_id)
    else:
        events = []
    return render(
        request,
        "feed_events.html",
        {"events": events, "page": page},
    )


def _attach_group_ratings(grouped: list, viewing_user) -> None:
    """Give each mark group the author's own rating for its cover cards.

    A collapsed group shows the author's stars, like a profile shelf does, in
    place of the public average a single item card shows. All the ratings of a
    page are read in one query, filtered by what the viewer may see of each
    author's pieces: the local and world timelines show posts of users the
    viewer does not follow, so a followers-only rating on a public mark must
    stay hidden.
    """
    groups_by_owner: dict[int, list[FeedEventGroup]] = {}
    for event in grouped:
        if isinstance(event, FeedEventGroup) and event.owner_id:
            groups_by_owner.setdefault(event.owner_id, []).append(event)
    if not groups_by_owner:
        return
    query = None
    for owner in APIdentity.objects.filter(pk__in=groups_by_owner):
        item_ids = {
            item.pk for group in groups_by_owner[owner.pk] for item in group.items
        }
        if not item_ids:
            continue
        q = q_owned_piece_visible_to_user(viewing_user, owner) & Q(item_id__in=item_ids)
        query = q if query is None else query | q
    if query is None:
        return
    grades = {
        (owner_id, item_id): grade
        for owner_id, item_id, grade in Rating.objects.filter(query).values_list(
            "owner_id", "item_id", "grade"
        )
        if grade
    }
    for owner_id, groups in groups_by_owner.items():
        for group in groups:
            group.owner_rating_grades = {
                item.pk: grades[(owner_id, item.pk)]
                for item in group.items
                if (owner_id, item.pk) in grades
            }


def _public_data(request, typ: int, since_id: int, identity_id: int):
    posts = _public_posts(typ, request.user.identity)
    if since_id:
        posts = posts.filter(id__lt=since_id)
    post_list = list(
        posts.select_related(
            "author",
            "author__domain",
            "preview_card",
        ).prefetch_related("attachments", "mentions", "emojis")[:PAGE_SIZE]
    )
    events = [PostEvent(p) for p in post_list]
    _add_interaction_to_events(events, identity_id)
    prefetch_pieces_for_posts(post_list, request.user.identity)
    grouped = group_feed_events(cast(list[FeedEvent], events))
    _attach_group_ratings(grouped, request.user)
    return render(
        request,
        "feed_events.html",
        {"feed_type": typ, "events": grouped},
    )


@login_required
@require_http_methods(["GET"])
def data(request):
    since_id = int_(request.GET.get("last", 0))
    typ = int_(request.GET.get("typ", 0))
    if not _feed_enabled(typ):
        raise Http404
    identity_id = request.user.identity.pk
    if typ in _PUBLIC_FEED_OPTIONS:
        return _public_data(request, typ, since_id, identity_id)
    events = TimelineEvent.objects.filter(
        identity_id=identity_id,
        type__in=[TimelineEvent.Types.post, TimelineEvent.Types.boost],
        dismissed=False,
    )
    match typ:
        case 1:
            events = events.filter(
                subject_post__type_data__object__has_key="relatedWith"
            )
        case _:  # default: no replies
            events = events.filter(subject_post__in_reply_to__isnull=True)
    if since_id:
        events = events.filter(id__lt=since_id)
    events = list(
        events.select_related(
            "subject_post",
            "subject_post__author",
            "subject_post__author__domain",
            "subject_post__preview_card",
            "subject_identity",
            "subject_identity__domain",
            "subject_post_interaction",
            "subject_post_interaction__identity",
            "subject_post_interaction__identity__domain",
        )
        .prefetch_related(
            "subject_post__attachments",
            "subject_post__mentions",
            "subject_post__emojis",
        )
        .order_by("-id")[:PAGE_SIZE]
    )
    _add_interaction_to_events(events, identity_id)
    prefetch_pieces_for_posts(
        [e.subject_post for e in events if e.subject_post is not None],
        request.user.identity,
    )
    # events are TimelineEvent rows; the type checker can't see Django's implicit
    # id/_id attributes that FeedEvent declares, so assert the shape at this boundary.
    grouped = group_feed_events(cast(list[FeedEvent], events))
    _attach_group_ratings(grouped, request.user)
    return render(
        request,
        "feed_events.html",
        {"feed_type": typ, "events": grouped},
    )


@require_http_methods(["GET"])
@login_required
def notification(request):
    data = {"unread": _unread_count(request.user)}
    data.update(in_progress_context(request.user.identity))
    return render(request, "notification.html", data)


@require_http_methods(["POST"])
@login_required
def dismiss_notification(request):
    Takahe.get_events(request.user.identity.pk, _all_notification_types).update(
        seen=True
    )
    referer = get_safe_referer_url(request, reverse("social:notification"))
    return redirect(referer)


class NotificationEvent:
    def __init__(
        self,
        tle: TimelineEvent,
        identities: dict[int, APIdentity] | None = None,
        defer_piece: bool = False,
    ) -> None:
        """``identities`` are those of a page, by pk, loaded at once. With
        ``defer_piece``, the piece of the post shown (for a reply, its
        parent) is left to set_piece, so a page loads them at once; else it
        is read here."""
        self.event = tle
        self.type = tle.type
        self.template = tle.type
        self.created = tle.created
        known = (identities or {}).get(tle.subject_identity_id or 0)
        self.identity = known or APIdentity.from_takahe(tle.subject_identity)
        self.post = tle.subject_post
        self.seen = tle.seen
        self.conversation_id = None
        self.changes: list[str] = []
        if (
            self.type == "mentioned"
            and self.post
            and self.post.type == "Event"
            and not self.post.in_reply_to
        ):
            # an event that mentions one is an invitation to it
            self.template = "invited"
            self._set_piece_later(defer_piece)
            return
        if self.type in Takahe.EVENT_NOTIFICATION_TYPES:
            meta = tle.metadata if isinstance(tle.metadata, dict) else {}
            changes = meta.get("changes")
            self.changes = [
                str(_EVENT_CHANGE_TEXT[c])
                for c in (changes if isinstance(changes, list) else [])
                if c in _EVENT_CHANGE_TEXT
            ]
            interaction = tle.subject_post_interaction
            self.answer = interaction.value if interaction else None
            self._set_piece_later(defer_piece)
            return
        if self.type == "mentioned":
            # for reply, self.post is the original post
            self.reply = self.post
            self.replies = [self.post]
            if self.reply and self.reply.visibility == Post.Visibilities.mentioned:
                self.conversation_id = self.reply.conversation_id
            self.post = self.post.in_reply_to_post() if self.post else None
            # a remote reply names any inReplyTo it likes, so a non-public
            # parent is shown only when the notified identity may see it
            if (
                self.post
                and self.post.visibility not in PUBLIC_VISIBILITIES
                and not (
                    Post.objects.not_hidden()
                    .visible_to(tle.identity, include_replies=True)
                    .filter(pk=self.post.pk)
                    .exists()
                )
            ):
                self.post = None
        self._set_piece_later(defer_piece)

    def _set_piece_later(self, defer: bool) -> None:
        self.piece: Piece | None = None
        self.item = None
        if not defer:
            self.set_piece(Piece.get_by_post_id(self.post.pk) if self.post else None)

    def set_piece(self, piece: Piece | None) -> None:
        """The piece of the post shown, and the template that names it."""
        self.piece = piece
        if self.template == "invited" or self.type in Takahe.EVENT_NOTIFICATION_TYPES:
            return
        self.item = piece.item if hasattr(piece, "item") else None
        if piece and self.template in ["liked", "boosted", "mentioned"]:
            self.template += "_" + piece.__class__.__name__.lower()


class PostEvent:
    """A bare post dressed up as a timeline event.

    Search results and the public timelines read posts directly, with no
    ``TimelineEvent`` row behind them. Duck-types the attributes that
    ``feed_events.html`` and ``social.feed_grouping`` expect, so both render
    through the same template as the home feed. ``pk`` is the post id, which
    is what the HTMX cursor pages on.
    """

    is_group = False

    def __init__(self, post: Post):
        self.type = "post"
        self.subject_post = post
        self.subject_post_id = post.id
        self.id = post.id
        self.pk = post.id
        self.created = post.created
        self.published = post.published
        self.identity = post.author
        self.subject_identity = post.author
        self.subject_identity_id = post.author_id


@login_required
@require_http_methods(["GET"])
def events(request):
    match request.GET.get("type"):
        case "follow":
            types = ["followed", "follow_requested"]
        case "mention":
            types = ["mentioned"]
        case _:
            types = _all_notification_types
    es = Takahe.get_events(request.user.identity.pk, types)
    last = request.GET.get("last")
    if last:
        # ignore malformed cursor values rather than 500 on the ORM cast;
        # parse_datetime raises on a well-formed impossible date
        try:
            last_dt = parse_datetime(last)
        except ValueError:
            last_dt = None
        if last_dt:
            es = es.filter(created__lt=last_dt)
    viewer_pk = request.user.identity.pk
    tles = list(es[:PAGE_SIZE])
    # the next page starts after the last row read, also one left out below
    next_cursor = tles[-1].created if len(tles) == PAGE_SIZE else None
    identities = {
        i.pk: i
        for i in APIdentity.objects.filter(
            pk__in={t.subject_identity_id for t in tles if t.subject_identity_id}
        )
    }
    nes = [
        e
        for e in (NotificationEvent(t, identities, defer_piece=True) for t in tles)
        # an answer is told only while it is going or maybe
        if not (e.type == "rsvp" and e.answer not in ("going", "maybe"))
    ]
    # of a reply, the piece is that of its parent
    pieces = pieces_by_post_id([e.post.pk for e in nes if e.post])
    for e in nes:
        e.set_piece(pieces.get(e.post.pk) if e.post else None)
    # an event that one can no longer see is not shown
    events_shown = {
        e.post.pk
        for e in nes
        if e.post and (e.template == "invited" or e.type in _SEEN_EVENT_TYPES)
    }
    if events_shown:
        visible = set(
            Takahe.filter_posts_visible_to(
                Post.objects.filter(pk__in=events_shown), viewer_pk
            ).values_list("pk", flat=True)
        )
        nes = [
            e
            for e in nes
            if not (e.post and e.post.pk in events_shown and e.post.pk not in visible)
        ]
    posts = [p for e in nes for p in (e.post, getattr(e, "reply", None)) if p]
    prefetch_pieces_for_posts(posts, request.user.identity)
    Takahe.prefetch_interaction_flags(posts, viewer_pk)
    return render(
        request,
        "events.html",
        {"events": nes, "next_cursor": next_cursor},
    )


@login_required
@require_http_methods(["GET"])
def unread_notifications_status(request):
    if not request.user.is_authenticated:
        has_unread = False
        has_unread_messages = False
        has_crosspost_failure = False
        passkey_closed = True
    else:
        identity_pk = request.user.identity.pk
        unread = _unread(identity_pk, 1, False)
        if unread and unread[0] and _see_hidden_event_notifications(identity_pk):
            unread = _unread(identity_pk, 1, False)
        has_unread = bool(unread)
        has_unread_messages = Takahe.has_unread_conversations(request.user.identity.pk)
        has_crosspost_failure = CrosspostRetry.objects.filter(
            user=request.user
        ).exists()
        passkey_closed = notice_closed(request.user, "passkey")
    return render(
        request,
        "notification_status.html",
        {
            "has_unread": has_unread,
            "has_unread_messages": has_unread_messages,
            "has_crosspost_failure": has_crosspost_failure,
            "passkey_closed": passkey_closed,
        },
    )
