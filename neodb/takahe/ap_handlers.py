import logging
import re
from datetime import UTC, datetime
from time import sleep
from typing import Any
from urllib.parse import urlparse


from catalog.bookwyrm import resolve_book
from catalog.common.downloaders import DownloadError
from catalog.models import Item
from catalog.sites.bookwyrm import BookWyrm
from common.sentry import count as sentry_count
from common.sentry import url_domain
from common.utils import discord_send
from journal.models import (
    Article,
    Checkin,
    Collection,
    Comment,
    Event,
    Note,
    Piece,
    PieceInteraction,
    Rating,
    Review,
    Shelf,
    ShelfMember,
    cleanup_deleted_post,
)
from journal.models.event import related_item_at
from journal.search import JournalIndex
from users.middlewares import activate_language_for_user
from users.models.apidentity import APIdentity

from .models import Follow, Identity, Post, Report, TimelineEvent
from .utils import Takahe

logger = logging.getLogger(__name__)

_supported_ap_catalog_item_types = [
    "Edition",
    "Movie",
    "TVShow",
    "TVSeason",
    "TVEpisode",
    "Album",
    "Game",
    "Podcast",
    "PodcastEpisode",
    "Performance",
    "PerformanceProduction",
    "Exhibition",
    "Place",
]


class _ShelfDispatcher:
    """Inbound dispatcher for the shared ``"Shelf"`` AP wire type.

    Both NeoDB Collection and NeoDB Shelf serialize as ``type: "Shelf"``.
    Receiver routes by envelope shape: ``shelfType`` present → NeoDB
    Shelf; absent → NeoDB Collection.
    """

    @classmethod
    def update_by_ap_object(cls, owner, item, obj, post, crosspost=None):
        if obj.get("shelfType"):
            return Shelf.update_by_ap_object(owner, item, obj, post, crosspost)
        return Collection.update_by_ap_object(owner, item, obj, post, crosspost)


_supported_ap_journal_types = {
    "Status": ShelfMember,
    "Rating": Rating,
    "Comment": Comment,
    "Review": Review,
    "Note": Note,
    "Checkin": Checkin,
    "Shelf": _ShelfDispatcher,
}


def _parse_items(objects) -> list[dict[str, Any]]:
    logger.debug(f"Parsing item links from {objects}")
    if not objects:
        return []
    objs = objects if isinstance(objects, list) else [objects]
    items = [obj for obj in objs if obj["type"] in _supported_ap_catalog_item_types]
    return items


def _parse_piece_objects(objects) -> list[dict[str, Any]]:
    logger.debug(f"Parsing pieces from {objects}")
    if not objects:
        return []
    objs = objects if isinstance(objects, list) else [objects]
    pieces = []
    for obj in objs:
        if obj["type"] in _supported_ap_journal_types.keys():
            pieces.append(obj)
        else:
            logger.warning(f"Unknown link type {obj['type']}")
    return pieces


# BookWyrm sends reviews to other software as an Article named, in the
# author's language, 'Review of "<book>" (<n> stars): <headline>', or without
# the rating part when unrated; a missing headline renders as "None".
_BOOKWYRM_RATED_NAME = re.compile(r"^.*?\(\s*\d+(?:[.,]\d+)?[^()]*\)\s*:\s*(.*)$", re.S)
_BOOKWYRM_UNRATED_NAME = re.compile(r"^.*?[\"\u201d\u00bb]\s*:\s*(.*)$", re.S)


def bookwyrm_review_title(name: str, rated: bool) -> str:
    name = name.strip()
    m = (_BOOKWYRM_RATED_NAME if rated else _BOOKWYRM_UNRATED_NAME).match(name)
    headline = m[1].strip() if m else ""
    if headline and headline != "None":
        return headline[:500]
    return re.sub(r"\s*:\s*None$", "", name)[:500]


def is_bookwyrm_review(post: Any, obj: dict[str, Any]) -> bool:
    return post.type == "Article" and isinstance(obj.get("inReplyToBook"), str)


# Rating and Review save edited_time as the local save time, so the remote
# version a piece holds is kept in its metadata to order later versions.
_REMOTE_UPDATED = "remote_updated"


def _remote_updated(p: Rating | Review) -> datetime | None:
    v = (p.metadata or {}).get(_REMOTE_UPDATED)
    try:
        return datetime.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None


def _note_remote_updated(
    p: Rating | Review | None, remote_id: str, updated: datetime
) -> None:
    if p is None or p.remote_id != remote_id:
        return
    known = _remote_updated(p)
    if known is None or updated > known:
        p.metadata = {**(p.metadata or {}), _REMOTE_UPDATED: updated.isoformat()}
        type(p).objects.filter(pk=p.pk).update(metadata=p.metadata)


def _delete_older(
    cls: type[Rating] | type[Review],
    owner: APIdentity,
    item: Item,
    remote_id: str,
    updated: datetime,
) -> None:
    for p in cls.objects.filter(owner=owner, item=item, remote_id=remote_id):
        known = _remote_updated(p)
        if known is None or updated > known:
            p.delete()


def _review_times(obj: dict[str, Any]) -> tuple[str, str, datetime] | None:
    """published, updated and the parsed updated time; None if malformed."""
    published = obj.get("published")
    updated = obj.get("updated") or published
    if not isinstance(published, str) or not isinstance(updated, str):
        return None
    try:
        datetime.fromisoformat(published)
        updated_time = datetime.fromisoformat(updated)
    except ValueError:
        return None
    if updated_time.tzinfo is None:
        updated_time = updated_time.replace(tzinfo=UTC)
    return published, updated, updated_time


def _refetch_review(obj: dict[str, Any], host: str | None) -> dict[str, Any] | None:
    """The review as its server serves it now, if that names another book.

    An instance that merges an edition into another moves its reviews to the
    surviving book, and the old book URL 404s; the copy federated before the
    merge still names the old one.
    """
    review_id = obj["id"]
    if not host or urlparse(review_id).hostname != host or BookWyrm.host_refused(host):
        return None
    try:
        fresh = BookWyrm.fetch_json(review_id)
    except (DownloadError, ValueError) as e:
        logger.info(f"BookWyrm review {review_id}: not refetched: {e}")
        return None
    if (
        isinstance(fresh, dict)
        and fresh.get("id") == review_id
        and isinstance(fresh.get("inReplyToBook"), str)
        and fresh["inReplyToBook"] != obj["inReplyToBook"]
    ):
        return fresh
    return None


def link_bookwyrm_review(owner: APIdentity, post: Any, obj: dict[str, Any]) -> str:
    """Map a remote BookWyrm review onto a Review and Rating of its book.

    Returns "linked", or why nothing was linked: "no_book" when the book
    cannot be fetched or matched, "spoiler" for an unrated review with a
    content warning, "invalid" for a malformed review.
    """
    review_id = obj.get("id")
    times = _review_times(obj)
    if not isinstance(review_id, str) or times is None:
        return "invalid"
    host = urlparse(post.object_uri).hostname
    item = resolve_book(obj["inReplyToBook"], host)
    if not item:
        fresh = _refetch_review(obj, host)
        fresh_times = _review_times(fresh) if fresh else None
        if fresh and fresh_times:
            item = resolve_book(fresh["inReplyToBook"], host)
            if item:
                obj, times = fresh, fresh_times
    if not item:
        logger.info(f"BookWyrm review {review_id}: book not resolved")
        return "no_book"
    published, updated, updated_time = times
    rating = obj.get("rating")
    rated = isinstance(rating, (int, float)) and 0 < rating <= 5
    rating_id = review_id + "#rating"
    if rated:
        rating_piece = Rating.update_by_ap_object(
            owner,
            item,
            {
                "id": rating_id,
                "value": rating,
                "best": 5,
                "worst": 0.5,
                "published": published,
                "updated": updated,
            },
            post,
        )
        _note_remote_updated(rating_piece, rating_id, updated_time)
    else:
        # an edit removed the rating; another review's rating stays, and so
        # does one newer than this version, which arrived out of order
        _delete_older(Rating, owner, item, rating_id, updated_time)
    if obj.get("sensitive"):
        # Review has no content warning, so a spoiler stays on the post, and
        # an edit that added the warning drops the copy made before it
        _delete_older(Review, owner, item, review_id, updated_time)
        return "linked" if rated else "spoiler"
    name = obj.get("name")
    content = obj.get("content")
    review = Review.update_by_ap_object(
        owner,
        item,
        {
            "id": review_id,
            "name": bookwyrm_review_title(name if isinstance(name, str) else "", rated)
            or item.display_title,
            "content": content if isinstance(content, str) else "",
            "published": published,
            "updated": updated,
        },
        post,
    )
    _note_remote_updated(review, review_id, updated_time)
    return "linked"


def post_created(pk, post_data):
    return _post_fetched(pk, True, post_data)


def post_edited(pk, post_data):
    return _post_fetched(pk, True, post_data, False)


def post_fetched(pk, post_data):
    return _post_fetched(pk, False, post_data, True)


def _remote_post_domain(post: Any) -> str:
    author = getattr(post, "author", None)
    if not author:
        return "unknown"
    try:
        domain = getattr(author, "uri_domain", None)
    except Exception:
        domain = None
    return domain or url_domain(getattr(author, "actor_uri", None))


def _record_remote_post_fetched(post: Any) -> None:
    sentry_count(
        "post.fetched",
        attributes={"domain": _remote_post_domain(post)},
    )


def _post_fetched(pk, local, post_data, create: bool | None = None):
    retry = 1
    while True:
        try:
            post: Post = Post.objects.get(pk=pk)
            break
        except Post.DoesNotExist:
            if retry > 5:
                logger.error(f"Fetched post {pk} not found")
                return
            sleep(retry)
            retry += 1
    if not local:
        remote_obj = post_data or (post.type_data or {}).get("object") or {}
        if post.type == "Event" and "relatedWith" not in remote_obj:
            _mirror_event(post, remote_obj)
            return
        if "relatedWith" not in remote_obj and not is_bookwyrm_review(post, remote_obj):
            # takahe hands over every remote Article; leave the others alone
            return
    owner = Takahe.get_or_create_remote_apidentity(post.author)
    if local:
        if post_data and post_data.get("backdated"):
            # An imported post: making a piece from it would save and so
            # republish the post, which is meant to reach no one
            JournalIndex.instance().replace_posts([post])
            return
        activate_language_for_user(owner.user)
        reply_to = post.in_reply_to_post()
        items = []
        pieces = []
        if post_data and "raw_content" in post_data:
            # Local post, extract info for Note if possible
            if (
                reply_to
                and reply_to.author_id == post.author_id
                and reply_to.type_data
                and "object" in reply_to.type_data
                and "relatedWith" in reply_to.type_data["object"]
                # gate on the post author's preference; APIdentity.preference
                # falls back to defaults (enabled) for identities with no
                # local user, e.g. service actors
                and owner.preference.auto_note_on_reply
            ):
                items = _parse_items(reply_to.type_data["object"].get("tag", []))
            elif (
                not create
                and post.type_data
                and "object" in post.type_data
                and "relatedWith" in post.type_data["object"]
            ):
                items = _parse_items(post.type_data["object"].get("tag", []))
            pieces = [{"type": "Note", "content": post_data["raw_content"]}]
        if not items or not pieces:
            # Local post has no related items or usable pieces, update index and move on
            JournalIndex.instance().replace_posts([post])
            return
    else:
        _record_remote_post_fetched(post)
        if not post.type_data and not post_data:
            logger.warning(f"Remote post {post} has no type_data")
            return
        if post_data:
            ap_objects = post_data
        else:
            assert post.type_data is not None
            ap_objects = post.type_data.get("object", {})
        items = _parse_items(ap_objects.get("tag"))
        pieces = _parse_piece_objects(ap_objects.get("relatedWith"))
        # Shelf posts (used for both NeoDB Collection and NeoDB Shelf
        # mirroring) carry only their lightweight envelope here — the
        # ordered member list is fetched separately via the items
        # endpoint. They are mutually exclusive with the single-item
        # pieces (Mark/Review/Note/...) so dispatch them before the
        # single-item enforcement below.
        if is_bookwyrm_review(post, ap_objects) and not pieces:
            link_bookwyrm_review(owner, post, ap_objects)
            return
        shelf_pieces = [p for p in pieces if p["type"] == "Shelf"]
        if shelf_pieces:
            for sp in shelf_pieces:
                _ShelfDispatcher.update_by_ap_object(owner, None, sp, post)
            return
        # Standalone Article: post object itself is the AS Article (no
        # ``relatedWith`` envelope). Reviews-as-Article continue to flow
        # through the items+pieces path below because they always carry
        # ``relatedWith=[Review]``.
        if not pieces and post.type == "Article":
            Article.update_by_ap_object(owner, None, ap_objects, post)
            return
    if len(items) == 0:
        logger.warning(f"Post {post} has no items")
        return
    elif len(items) > 1:
        logger.warning(f"Post {post} has more than one item")
        return
    logger.info(f"Post {post} has items {items} and pieces {pieces}")
    item = Item.get_by_ap_object(items[0])
    if not item:
        logger.warning(f"Post {post} has no local item matched or created")
        return
    remote_marks = []
    for p in pieces:
        cls = _supported_ap_journal_types.get(p["type"])
        if not cls:
            logger.warning(f"Unknown link type {p['type']}")
            continue
        pc = cls.update_by_ap_object(owner, item, p, post)
        if pc and cls in [ShelfMember] and not local:
            remote_marks.append(pc)
    if not local and not any(p["type"] == "Checkin" for p in pieces):
        Checkin.forget_untold(post)
    for mark in remote_marks:
        mark.update_index()


def _mirror_event(post: Post, obj: dict[str, Any]) -> None:
    """Keep a piece of an event from a peer only at a place of this catalog,
    which its location names by URL; an update that moves it elsewhere
    removes the piece."""
    # the times first: an event that cannot be read makes no request
    place = None
    may_fetch = False
    if Event.fields_from_ap_event(post, obj) is not None:
        # a place or an item new to the catalog is fetched only for an author
        # whom someone here follows, not for any unsolicited post
        may_fetch = Follow.objects.filter(
            target_id=post.author_id, source__local=True, state="accepted"
        ).exists()
        place = Event.place_from_ap_location(obj.get("location"), may_fetch)
    if place is None:
        mirror = Event.get_by_post_id(post.pk)
        if mirror is not None and not mirror.local:
            mirror.delete()
        return
    _record_remote_post_fetched(post)
    owner = Takahe.get_or_create_remote_apidentity(post.author)
    related = related_item_at(obj.get("relatedItem"), may_fetch)
    Event.update_by_ap_object(owner, related, obj, post, place=place)


def post_deleted(pk, local, post_data):
    cleanup_deleted_post(pk)


def post_interacted(interaction_pk, interaction, post_pk, identity_pk):
    if interaction not in ["like", "boost", "pin"]:
        return
    p = Piece.objects.filter(posts__id=post_pk).first()
    if not p:
        return
    apid = APIdentity.objects.filter(pk=identity_pk).first()
    if not apid:
        logger.warning(f"Identity {identity_pk} not found for interaction")
        return
    if (
        interaction == "boost"
        and p.local
        and p.owner.user.mastodon
        and p.owner.user.mastodon.handle == apid.full_handle
    ):
        # ignore boost by oneself
        TimelineEvent.objects.filter(
            identity_id=p.owner_id,
            type="boosted",
            subject_post_id=post_pk,
            subject_identity_id=identity_pk,
        ).delete()
        return
    PieceInteraction.objects.get_or_create(
        target=p,
        identity_id=identity_pk,
        interaction_type=interaction,
        defaults={"target_type": p.__class__.__name__},
    )


def post_uninteracted(interaction_pk, interaction, post_pk, identity_pk):
    if interaction not in ["like", "boost", "pin"]:
        return
    p = Piece.objects.filter(posts__id=post_pk).first()
    if not p:
        return
    if not APIdentity.objects.filter(pk=identity_pk).exists():
        logger.warning(f"Identity {identity_pk} not found for interaction")
        return
    PieceInteraction.objects.filter(
        target=p,
        identity_id=identity_pk,
        interaction_type=interaction,
    ).delete()


def identity_deleted(pk):
    apid = APIdentity.objects.filter(pk=pk).first()
    if not apid:
        logger.warning(f"APIdentity {apid} not found")
        return

    logger.warning(f"handle deleting identity {apid}")
    if apid.user:
        # Unconditional: the identity is going, so the user must go with it,
        # whatever state the account was in. clear() is safe to repeat, and
        # the old is_active test skipped a suspended account, leaving its
        # tasks, webhooks and social accounts behind.
        apid.user.clear()  # for local identity, clear their user as well
    apid.clear()


def identity_fetched(pk):
    retry = 1
    while True:
        try:
            identity = Identity.objects.get(pk=pk)
            break
        except Identity.DoesNotExist:
            if retry > 5:
                logger.error(f"Fetched identity {pk} not found")
                return
            sleep(retry)
            retry += 1
    if identity.username and identity.domain:
        apid = Takahe.get_or_create_remote_apidentity(identity)
        if apid:
            logger.debug(f"Fetched identity {identity} synced")
        else:
            logger.error(f"Fetched identity {identity} not synced")
    else:
        logger.error(f"Fetched identity {identity} has no username or domain")


def report_received(pk):
    retry = 1
    while True:
        try:
            report = Report.objects.get(pk=pk)
            break
        except Report.DoesNotExist:
            if retry > 5:
                logger.error(f"Report {pk} not found")
                return
            sleep(retry)
            retry += 1
    # an account-only Flag, or a reported post deleted since, has no post
    post = report.subject_post
    about_post = (
        f"\n\nabout post:{post.absolute_object_uri()}\n\n{post.content}" if post else ""
    )
    assert report.subject_identity is not None
    discord_send(
        "report",
        f"{report.complaint}{about_post}",
        thread_name=f"[{report.type}] Report received about {report.subject_identity.username}",
        username=f"@{report.source_identity.handle if report.source_identity else '?@' + str(report.source_domain or '?')}",
    )
