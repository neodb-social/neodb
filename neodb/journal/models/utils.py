import logging
from auditlog.context import set_actor
from django.db import transaction
from django.db.models import Q
from django.db.utils import IntegrityError

from catalog.models import Item, Place, VerifiedCreator
from common.models.misc import MISSING_COVER, is_missing_cover
from journal.search import JournalIndex
from takahe.models import Post
from users.models import APIdentity, User

from .article import Article
from .attachment import Attachment
from .checkin import Checkin
from .collection import Collection, CollectionMember, FeaturedCollection
from .comment import Comment
from .common import Content, Debris, Piece, narrow_posts
from .event import Event
from .itemlist import ListMember
from .note import Note
from .rating import Rating
from .review import Review
from .like import Like
from .shelf import Shelf, ShelfLogEntry, ShelfMember
from .tag import Tag, TagMember
from .wrapped import WrappedDeck

logger = logging.getLogger(__name__)


def cleanup_deleted_post(post_pk: int) -> None:
    """Clean up journal pieces and index docs after a post is deleted.

    Both deletion paths must call this: the web UI post_delete view
    directly, and takahe's PostService.delete() via the
    takahe.ap_handlers.post_deleted queue callback.
    """
    for piece in Piece.objects.filter(posts__id=post_pk):
        if piece.local and (
            piece.__class__ not in (Note, Article, Checkin, Event)
            or (isinstance(piece, Checkin) and piece.source_id)
        ):
            # Marks/Reviews/Comments, and the visits of marks and reviews,
            # are NeoDB-managed; keep the piece even if the user nukes the
            # timeline post (legacy behavior), but refresh its index doc,
            # which may reference the deleted post
            piece.update_index()
            continue
        # delete piece if the deleted post is the most recent one for the piece
        if piece.latest_post_id == post_pk:
            logger.debug(f"Deleting piece {piece}")
            piece.delete_index()
            piece.delete()
        else:
            logger.debug(f"Matched piece {piece} has newer posts, not deleting")
    # Docs keyed by this post that nothing above rewrites (piece-less
    # posts, or posts orphaned by a shelf change that still link a
    # Comment/Rating indexing within its mark) must go now, or only
    # idx-sync can collect them. Piece docs rewritten above are safe:
    # the post is dead by this point, so those docs carry no post_id
    # field and this filter cannot match them.
    JournalIndex.instance().delete_by_post([post_pk])


def make_post_private(post: Post, withdraw_crossposts: bool = False) -> list[int]:
    """Make a post private. A local piece it stands for goes too, with all of
    that piece's posts; a post with no local piece goes alone. Returns the
    ids of the posts narrowed."""
    roots = {p.private_root() for p in Piece.objects.filter(posts=post.pk) if p.local}
    if not roots:
        return narrow_posts(post.author_id, [post.pk])
    narrowed: list[int] = []
    for root in roots:
        narrowed += root.make_private(withdraw_crossposts)[1]
    return narrowed


def reset_journal_visibility_for_user(owner: APIdentity, visibility: int):
    ShelfMember.objects.filter(owner=owner).update(visibility=visibility)
    Comment.objects.filter(owner=owner).update(visibility=visibility)
    Rating.objects.filter(owner=owner).update(visibility=visibility)
    Review.objects.filter(owner=owner).update(visibility=visibility)
    # a visit of a mark or review is never wider than it
    Checkin.objects.filter(
        owner=owner, source__isnull=False, visibility__lt=visibility
    ).update(visibility=visibility)
    # and the mark of a place is never wider than the check-in that made it
    for checkin in Checkin.objects.filter(owner=owner, visibility__gt=visibility):
        checkin.narrow_made_mark()


def remove_uploaded_files_by_identity(owner: APIdentity) -> int:
    """Delete an identity's uploaded blobs, not just the rows pointing at them.

    Cascading the DB rows away would leave every image the user ever uploaded
    sitting in storage forever. Covers are handled alongside the attachment
    registry because they are uploads too, just held in an ImageField instead
    of a registry row.

    Best-effort per file: one unreadable object must not abort the rest of the
    account deletion.
    """
    count = 0
    for attachment in Attachment.objects.filter(owner=owner):
        attachment.delete_files()
        count += 1
    for model in (Article, Collection, Event):
        for piece in model.objects.filter(owner=owner).exclude(cover=""):
            if is_missing_cover(piece.cover):
                continue
            try:
                _release_catalog_mirror(piece)
                piece.cover.delete(save=False)
                count += 1
            except Exception as e:
                logger.warning(f"{piece} cover delete error {e}")
    return count


def _release_catalog_mirror(piece) -> None:
    """Drop a catalog mirror's reference to a cover we are about to delete.

    ``Collection.save`` copies title, brief and cover into a
    ``CatalogCollection``, which is a catalog entity: it is not owned by the
    identity and survives ``remove_data_by_identity`` (the FK is
    ``on_delete=PROTECT`` and points the other way). Reclaiming the file
    without clearing the mirror would leave a public catalog row rendering a
    missing image.

    Only the reference is reset -- the catalog row itself is left alone,
    since deleting shared catalog data is a bigger decision than reclaiming
    one user's bytes. The mirrored ``brief`` may still embed URLs of
    attachments deleted alongside it; blanking someone's catalog description
    is not something to do silently, so it is left as-is.
    """
    catalog_item = getattr(piece, "catalog_item", None)
    if catalog_item is None or not catalog_item.cover:
        return
    if str(catalog_item.cover) != str(piece.cover):
        return
    catalog_item.cover = MISSING_COVER
    catalog_item.save(update_fields=["cover"])


def remove_data_by_identity(owner: APIdentity):
    # Blobs first: the rows that point at them are about to be deleted, and
    # Attachment cascades off the identity.
    removed = remove_uploaded_files_by_identity(owner)
    Attachment.objects.filter(owner=owner).delete()
    ShelfMember.objects.filter(owner=owner).delete()
    ShelfLogEntry.objects.filter(owner=owner).delete()
    Comment.objects.filter(owner=owner).delete()
    Rating.objects.filter(owner=owner).delete()
    Review.objects.filter(owner=owner).delete()
    TagMember.objects.filter(owner=owner).delete()
    Tag.objects.filter(owner=owner).delete()
    Note.objects.filter(owner=owner).delete()
    Checkin.objects.filter(owner=owner).delete()
    CollectionMember.objects.filter(owner=owner).delete()
    Collection.objects.filter(owner=owner).delete()
    FeaturedCollection.objects.filter(owner=owner).delete()
    Article.objects.filter(owner=owner).delete()
    Event.objects.filter(owner=owner).delete()
    # the invitations to events of others
    Event.invitees.through.objects.filter(apidentity=owner).delete()
    Like.objects.filter(owner=owner).delete()
    # Debris holds the ap_object of pieces this identity already deleted, so
    # it outlives every row above and must go with them.
    Debris.objects.filter(owner=owner).delete()
    # Shelves last: their members are gone by now, and PROTECT would refuse
    # while any remained.
    Shelf.objects.filter(owner=owner).delete()
    VerifiedCreator.objects.filter(owner=owner).delete()
    # the annual summaries: clearing keeps the identity row, so its cascade never reaches them
    WrappedDeck.objects.filter(owner=owner).delete()
    index = JournalIndex.instance()
    index.delete_by_owner(owner.pk)
    logger.info(f"removed journal data by {owner}, {removed} uploaded files")


def update_journal_for_merged_item_task(editing_user_id: int, legacy_item_uuid: str):
    with set_actor(User.objects.get(pk=editing_user_id)):
        update_journal_for_merged_item(legacy_item_uuid)


def update_journal_for_merged_item(
    legacy_item_uuid: str, delete_duplicated: bool = False
):
    legacy_item = Item.get_by_url(legacy_item_uuid)
    if not legacy_item:
        logger.error("update_journal_for_merged_item: unable to find item")
        return
    new_item = legacy_item.merged_to_item
    if not new_item:
        logger.error("update_journal_for_merged_item: unable to find merged_to_item")
        return
    delete_q = []
    for cls in (
        list(Content.__subclasses__())
        + list(ListMember.__subclasses__())
        + [ShelfLogEntry]
    ):
        for p in cls.objects.filter(item=legacy_item):
            with transaction.atomic():
                try:
                    p.item = new_item
                    p.save(update_fields=["item_id"])
                    if isinstance(p, (Content, ListMember)):
                        p.update_index()
                except IntegrityError:
                    if delete_duplicated:
                        logger.warning(
                            f"deleted piece {p.pk} when merging {cls.__name__}: {legacy_item_uuid} -> {new_item.uuid}"
                        )
                        delete_q.append(p)
                    else:
                        logger.warning(
                            f"skip piece {p.pk} when merging {cls.__name__}: {legacy_item_uuid} -> {new_item.uuid}"
                        )
    for p in delete_q:
        if isinstance(p, (Content, ListMember)):
            Debris.create_from_piece(p)
        p.delete()
    for c in Checkin.objects.filter(related_item=legacy_item):
        c.related_item = new_item
        c.save(update_fields=["related_item"])
    for e in Event.objects.filter(
        Q(place_id=legacy_item.pk) | Q(related_item_id=legacy_item.pk)
    ):
        if e.place_id == legacy_item.pk:
            if isinstance(new_item, Place):
                e.place = new_item
            elif isinstance(legacy_item, Place):
                # keep the venue as text, as a recast to another type does
                e.place = None
                e.location_name = e.location_name or legacy_item.display_title[:500]
                e.address = e.address or legacy_item.display_address[:1000]
        if e.related_item_id == legacy_item.pk:
            e.related_item = None if isinstance(new_item, Place) else new_item
        # the post keeps the old link until the organizer edits the event
        e.save(
            update_fields=["place", "related_item", "location_name", "address"],
            post_when_save=False,
        )


def journal_exists_for_item(item: Item) -> bool:
    for cls in list(Content.__subclasses__()) + list(ListMember.__subclasses__()):
        if cls.objects.filter(item=item).exists():
            return True
    # the place of an event; what an event is about is a soft link, as the
    # item seen at a check-in
    return Event.objects.filter(place_id=item.pk).exists()
