import logging
import re
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING, Any, Self

import django_rq
from atproto_client.request import exceptions

# from deepmerge import always_merger
from django.conf import settings
from django.core.exceptions import PermissionDenied, RequestAborted
from django.core.signing import b62_decode, b62_encode
from django.db import models, transaction
from django.db.models import CharField, Q, prefetch_related_objects
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from ninja import Schema
from polymorphic.models import PolymorphicModel
from redis.exceptions import RedisError
from user_messages import api as messages

from catalog.models import (
    AvailableItemCategory,
    Item,
    ItemCategory,
    item_categories,
    item_content_types,
)
from common.sentry import count as sentry_count
from common.utils import dump_schema
from mastodon import withdrawals
from mastodon.models.bluesky_oauth import OAuthError, OAuthRejectedError
from takahe.utils import Takahe
from users.middlewares import activate_language_for_user
from users.models import APIdentity, User
from users.models.webhook import dispatch_webhook, has_active_webhook

from ..search import JournalIndex
from .atproto import DOCUMENT_NSID, build_document_rkey
from .crosspost import CrosspostRetry
from .mixins import UserOwnedObjectMixin

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from django.db.models.fields.related_descriptors import ManyRelatedManager

    from takahe.models import Post

    from .atproto import AtprotoRecord
    from .attachment import Attachment
    from .itemlist import ListMember
    from .like import Like


class VisibilityType(models.IntegerChoices):
    Public = 0, _("Public")
    Follower_Only = 1, _("Followers Only")
    Private = 2, _("Mentioned Only")


def q_owned_piece_visible_to_user(
    viewing_user: User | None, owner: APIdentity, check_blocking: bool = False
) -> Q:
    """return a Q object to filter pieces that are visible to the viewing user"""
    if check_blocking and owner.restricted:
        return Q(pk__in=[])
    if not viewing_user or not viewing_user.is_authenticated:
        if owner.anonymous_viewable:
            return Q(owner=owner, visibility=0)
        else:
            return Q(pk__in=[])
    viewer = viewing_user.identity
    if viewer == owner:
        return Q(owner=owner)
    elif check_blocking and viewer.is_blocked_by(owner):
        return Q(pk__in=[])
    elif viewer.is_following(owner):
        return Q(owner=owner, visibility__in=[0, 1])
    else:
        return Q(owner=owner, visibility=0)


def q_owned_parent_piece_visible_to_user(
    viewing_user: User | None, owner: APIdentity, check_blocking: bool = False
) -> Q:
    """return a Q object to filter pieces that are visible to the viewing user"""
    if check_blocking and owner.restricted:
        return Q(pk__in=[])
    if not viewing_user or not viewing_user.is_authenticated:
        if owner.anonymous_viewable:
            return Q(parent__owner=owner, visibility=0)
        else:
            return Q(pk__in=[])
    viewer = viewing_user.identity
    if viewer == owner:
        return Q(parent__owner=owner)
    elif check_blocking and viewer.is_blocked_by(owner):
        return Q(pk__in=[])
    elif viewer.is_following(owner):
        return Q(parent__owner=owner, visibility__in=[0, 1])
    else:
        return Q(parent__owner=owner, visibility=0)


def max_visiblity_to_user(viewing_user: User, owner: APIdentity):
    if not viewing_user or not viewing_user.is_authenticated:
        return 0
    viewer = viewing_user.identity
    if viewer == owner:
        return 2
    elif viewer.is_following(owner):
        return 1
    else:
        return 0


def q_piece_visible_to_user(viewing_user: User, following: list[int] | None = None):
    """``following``: the viewer's follow ids, when the caller already has them."""
    from takahe.models import Identity as TakaheIdentity

    restricted_ids = list(
        TakaheIdentity.objects.filter(restriction__gt=0).values_list("pk", flat=True)
    )
    if not viewing_user or not viewing_user.is_authenticated:
        if restricted_ids:
            return Q(visibility=0, owner__anonymous_viewable=True) & ~Q(
                owner_id__in=restricted_ids
            )
        return Q(visibility=0, owner__anonymous_viewable=True)
    viewer = viewing_user.identity
    if following is None:
        following = viewer.following
    base_q = (
        Q(visibility=0)
        | Q(owner_id__in=following, visibility=1)
        | Q(owner_id=viewer.pk)
    ) & ~Q(owner_id__in=viewer.ignoring)
    if not restricted_ids:
        return base_q
    non_followed_restricted = list(set(restricted_ids) - set(following) - {viewer.pk})
    if not non_followed_restricted:
        return base_q
    return base_q & ~Q(owner_id__in=non_followed_restricted)


def q_piece_in_home_feed_of_user(viewing_user: User):
    viewer = viewing_user.identity
    return Q(owner_id__in=viewer.following, visibility__lt=2) | Q(owner_id=viewer.pk)


def q_item_in_category(item_category: ItemCategory | AvailableItemCategory):
    classes = item_categories()[ItemCategory(item_category)]
    ct = item_content_types()
    contenttype_ids = [ct[cls] for cls in classes]
    return Q(item__polymorphic_ctype__in=contenttype_ids)


class Piece(PolymorphicModel, UserOwnedObjectMixin):
    if TYPE_CHECKING:
        attachment_records: "ManyRelatedManager[Attachment, Any]"
        likes: models.QuerySet["Like"]
        metadata: models.JSONField[Any, Any]
        post_relations: models.QuerySet["PiecePost"]
        created_time: models.DateTimeField[Any, Any]
        edited_time: models.DateTimeField[Any, Any]
    url_path = "p"  # subclass must specify this
    uid = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)
    local = models.BooleanField(default=True)
    posts = models.ManyToManyField(
        "takahe.Post", related_name="pieces", through="PiecePost"
    )
    previous_visibility: int | None = None
    post_when_save: bool = False
    crosspost_when_save: bool = False
    index_when_save: bool = False
    application_id_when_save: int | None = None
    # None keeps the language of the existing post; "" means unknown
    language_when_save: str | None = None
    # None finds the mentions in the text; a list names all that a new post
    # mentions, so [] mentions nobody, whatever the text has. An edit of the
    # post finds them in the text again.
    mentions_when_save: list | None = None
    # event type sent to user webhooks; None disables webhook dispatch
    webhook_event: str | None = None
    # API response schema per concrete class, used to serialize webhook
    # objects; filled by journal.apis at startup (models cannot import it)
    webhook_schemas: dict[type, type[Schema]] = {}

    @property
    def classname(self) -> str:
        return self.__class__.__name__.lower()

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs: Any):
        # **kwargs for compatibility with Django 6.0+ fetch_mode
        instance = super().from_db(db, field_names, values, **kwargs)
        if "visibility" in field_names:
            # avoid hasattr(instance, "visibility") which may cause RecursionError
            instance.previous_visibility = instance.visibility
        return instance

    def save(self, *args, **kwargs):
        # a piece first saved unposted is created by the save that posts it
        created = kwargs.pop("created", self._state.adding)
        link_post_id = kwargs.pop("link_post_id", -1)
        post_when_save = kwargs.pop(
            "post_when_save", self.local and self.post_when_save
        )
        index_when_save = kwargs.pop("index_when_save", self.index_when_save)
        super().save(*args, **kwargs)
        if link_post_id is None:
            self.clear_post_ids()
        elif link_post_id != -1:
            self.link_post_id(link_post_id)
        if post_when_save:
            visibility_changed = self.previous_visibility != self.visibility
            self.previous_visibility = self.visibility
            update_mode = 1 if visibility_changed else 0
            self.sync_to_timeline(update_mode)
            if self.crosspost_when_save:
                self.sync_to_social_accounts(update_mode)
            else:
                self.sync_bluesky_records()
            self.sync_to_webhooks("create" if created else "update")
        if index_when_save:
            self.update_index()

    @transaction.atomic
    def delete(self, *args, **kwargs):
        local = self.local
        if local:
            if self.pk and hasattr(self, "metadata"):
                # An edit may have replaced the remote note since the request
                # loaded this piece. Withdraw the last committed remote IDs.
                try:
                    self._lock_crosspost_metadata()
                except self.DoesNotExist:
                    return 0, {}
            self.delete_from_timeline()
            self.delete_crossposts()
        self.delete_index()
        result = super().delete(*args, **kwargs)
        # Deliver the webhook after the deletion commits.
        if local:
            self.sync_to_webhooks("delete")
        return result

    def to_webhook_change(self, action: str) -> dict[str, Any]:
        """One entry of the webhook `changes` list. `object` is the API
        response for the piece on create/update; on delete only what
        identifies it: the uuid, or the item uuid for a mark."""
        if action == "delete":
            item = getattr(self, "item", None)
            if self.webhook_event == "mark" and item:
                obj: dict[str, Any] = {"item": {"uuid": item.uuid}}
            else:
                obj = {"uuid": self.uuid}
        else:
            schema = self.webhook_schemas.get(type(self))
            # a fresh row: cached properties on `self` (e.g. a collection's
            # item counts) may predate the change being announced
            fresh = type(self).objects.filter(pk=self.pk).first() or self
            fresh.prepare_owner_view()
            obj = dump_schema(schema, fresh) if schema else {"uuid": self.uuid}
        return {"type": self.webhook_event, "action": action, "object": obj}

    def prepare_owner_view(self) -> None:
        """Load what the owner may see of this piece, for a webhook, which
        has no request to tell the viewer."""

    def sync_to_webhooks(self, action: str) -> None:
        if not self.local or not self.webhook_event:
            return
        user_id = self.owner.user_id
        # serialization is not free: only when some webhook will receive it
        if user_id and has_active_webhook(user_id):
            dispatch_webhook(
                user_id, self.owner.handle, [self.to_webhook_change(action)]
            )

    @property
    def uuid(self):
        return b62_encode(self.uid.int).zfill(22)

    @property
    def url(self):
        return f"/{self.url_path}/{self.uuid}"

    @property
    def absolute_url(self):
        return settings.SITE_INFO["site_url"] + self.url

    @property
    def api_url(self):
        # url is already rooted, so no separator here (it used to emit
        # "/api//review/x"); same form as Item.api_url
        return f"/api{self.url}" if self.url_path else None

    @property
    def like_count(self):
        return self.latest_post.stats_with_defaults["likes"] if self.latest_post else 0

    def is_liked_by(self, identity):
        return self.latest_post and Takahe.post_liked_by(
            self.latest_post.pk, identity.pk
        )

    @property
    def reply_count(self):
        return (
            self.latest_post.stats_with_defaults["replies"] if self.latest_post else 0
        )

    def get_replies(self, viewing_identity):
        return Takahe.get_replies_for_posts(
            self.all_post_ids, viewing_identity.pk if viewing_identity else None
        )

    @classmethod
    def get_by_url(cls, url_or_b62):
        b62 = url_or_b62.strip().split("/")[-1]
        if len(b62) not in [21, 22]:
            r = re.search(r"[A-Za-z0-9]{21,22}", url_or_b62)
            if r:
                b62 = r[0]
        try:
            obj = cls.objects.get(uid=uuid.UUID(int=b62_decode(b62)))
        except Exception:
            obj = None
        return obj

    @classmethod
    def get_by_url_and_owner(cls, url_or_b62, owner_id):
        b62 = url_or_b62.strip().split("/")[-1]
        if len(b62) not in [21, 22]:
            r = re.search(r"[A-Za-z0-9]{21,22}", url_or_b62)
            if r:
                b62 = r[0]
        try:
            obj = cls.objects.get(uid=uuid.UUID(int=b62_decode(b62)), owner_id=owner_id)
        except Exception:
            obj = None
        return obj

    @classmethod
    def get_by_post_id(cls, post_id: int):
        # scoped to cls: a mark post links ShelfMember, Comment and Rating
        # pieces, so an unscoped lookup could return a sibling of another
        # class; ordered by link row so the first linked piece wins
        return (
            cls.objects.filter(post_relations__post_id=post_id)
            .order_by("post_relations__pk")
            .first()
        )

    def _invalidate_post_caches(self) -> None:
        # ``latest_post_id`` / ``latest_post`` / ``all_post_ids`` are
        # ``cached_property``s over ``post_relations``; call this after
        # mutating PiecePost rows so the next access re-queries.
        for attr in ("latest_post_id", "latest_post", "all_post_ids"):
            self.__dict__.pop(attr, None)

    def link_post_id(self, post_id: int):
        PiecePost.objects.get_or_create(piece=self, post_id=post_id)
        self._invalidate_post_caches()

    def relink_post_id(self, post_id: int):
        """Link a post that arrived for an existing piece whose latest known
        post is gone.

        Takahe prunes old remote posts, so a refetch recreates the post
        under a new pk while the AP object itself may be unchanged; link
        the new post and refresh the index doc so both reference a live
        post (#1761). Skipped while the piece still has a live post: a
        stale object refetched later must not displace a newer post, as
        the last linked post counts as latest.
        """
        if post_id in self.all_post_ids:
            return
        if self.latest_post is not None:
            return
        self.link_post_id(post_id)
        # no-op for pieces indexed within another doc: their
        # to_indexable_doc() is empty and piece_to_doc() skips them
        self.update_index()

    def clear_post_ids(self):
        orphaned = self.all_post_ids
        PiecePost.objects.filter(piece=self).delete()
        self._invalidate_post_caches()
        if orphaned:
            # The unlinked posts stay on the timeline (e.g. the previous
            # mark post after a shelf change), but update_index() is about
            # to delete_by_piece() their docs; rewrite them as piece-less
            # post docs first so they stay searchable. Ordering matters:
            # with the link rows gone, the docs carry no piece_id, so the
            # later delete cannot reach them.
            JournalIndex.instance().replace_posts(
                Takahe.get_posts(orphaned).filter(local=True)
            )

    @cached_property
    def latest_post_id(self) -> int | None:
        return (
            self.post_relations.order_by("-pk")
            .values_list("post_id", flat=True)
            .first()
        )

    @cached_property
    def latest_post(self) -> "Post | None":
        pk = self.latest_post_id
        return Takahe.get_posts([pk]).first() if pk else None

    @cached_property
    def all_post_ids(self):
        post_ids = list(self.post_relations.values_list("post_id", flat=True))
        return post_ids

    @property
    def ap_object(self):
        raise NotImplementedError("subclass must implement this")

    @classmethod
    def params_from_ap_object(
        cls, post: "Post", obj: dict[str, Any], piece: Self | None
    ) -> dict[str, Any]:
        return {}

    def to_post_params(self) -> dict[str, Any]:
        """
        returns a dict of parameter to create a post
        """
        return {}

    def to_crosspost_params(self) -> dict[str, Any]:
        """
        returns a dict of parameter to create a post for each platform
        "content" - required, may contain ##obj## / ##obj_link_if_plain## / ##rating##
        ...
        """
        return {}

    def atproto_collections(self) -> set[str]:
        """ATProto collections (NSIDs) this piece manages on the owner's PDS.

        Every collection listed here is reconciled on sync: its record is
        written when present in :meth:`to_atproto_records`, or deleted
        otherwise. The default manages nothing.
        """
        return set()

    def atproto_rkey(self) -> str:
        """Record key for this piece's PDS records: the piece's own uuid.

        Derivable from the piece itself (no stored state), stable across
        edits and across item merges (unlike a subject-derived key), and
        distinct pieces -- e.g. future multiple reviews of one work -- map
        to distinct records.
        """
        return self.uuid

    def to_atproto_records(self) -> "list[AtprotoRecord]":
        """Structured ``net.neodb.*`` records that should currently exist on
        the owner's PDS, as ``(collection, record)`` pairs.

        The record key comes from :meth:`atproto_rkey`, so records are
        reconstructable and never need to be tracked in the database; updates
        overwrite in place. Subclasses with a portable representation (review,
        mark) override this; the default publishes nothing.
        """
        return []

    def atproto_document_collections(self) -> set[str]:
        """Long-form document collections this piece manages on the PDS.

        Long-form subclasses (review, article) return ``site.standard.document``
        so standard.site-aware ATProto apps can read them. Unlike
        :meth:`atproto_collections` these records are keyed by
        :meth:`atproto_document_rkey` (a TID, as the lexicon requires).
        An event returns ``community.lexicon.calendar.event``, also keyed by
        a TID; the publication, the skeet embed refs and ``coverImage``
        belong to ``site.standard.document`` only.
        The default manages nothing.
        """
        return set()

    def atproto_document_cover_image(self) -> "bytes | None":
        """Bytes for this piece's ``site.standard.document`` coverImage blob,
        or ``None``. Long-form subclasses with a featured image (article)
        override this; the default publishes no cover."""
        return None

    def atproto_document_rkey(self) -> str:
        """Record key for this piece's ``site.standard.document``.

        The TID frozen in ``metadata`` by the first successful sync, falling
        back to the deterministic derivation when never synced -- so the key
        survives a ``created_time`` edit once the record exists, yet needs no
        stored state before then.
        """
        metadata = getattr(self, "metadata", None) or {}
        return metadata.get("atproto_document_rkey") or build_document_rkey(self)

    def to_atproto_document(self) -> "dict[str, Any] | None":
        """``site.standard.document`` record that should currently exist on
        the owner's PDS, or ``None``.

        Long-form subclasses (review, article) override this; the default
        publishes nothing.
        """
        return None

    @property
    def atproto_document_uri(self) -> str | None:
        """``at://`` uri of this piece's synced ``site.standard.document``,
        for the page's verification link tag; ``None`` until a sync has
        written the record (which freezes the rkey and stamps the repo DID
        in metadata, so a piece last synced to a replaced account does not
        advertise a record the current repo does not hold)."""
        collections = self.atproto_document_collections()
        metadata = getattr(self, "metadata", None) or {}
        rkey = metadata.get("atproto_document_rkey")
        did = metadata.get("atproto_document_did")
        if (
            not collections
            or not rkey
            or not did
            or getattr(self, "visibility", None) != 0
        ):
            return None
        account = self.owner.user.bluesky if self.owner.user_id else None
        if not account or account.uid != did:
            return None
        return f"at://{did}/{next(iter(collections))}/{rkey}"

    @property
    def atproto_publication_uri(self) -> str | None:
        """``at://`` uri of the owner's ``site.standard.publication``, for
        the page's discovery link tag; ``None`` when no record should exist
        (not a long-form piece, no linked account, or not discoverable)."""
        if DOCUMENT_NSID not in self.atproto_document_collections():
            return None
        account = self.owner.user.bluesky if self.owner.user_id else None
        if not account or not self.owner.discoverable:
            return None
        return account.publication_uri

    @property
    def atproto_document_url(self) -> str | None:
        """Absolute user-scoped URL of this piece -- the standard.site
        canonical URL of its ``site.standard.document`` (the publication's
        ``url`` joined with the document ``path``).

        ``None`` when the piece publishes no publication-linked document,
        in which case that join already lands on :attr:`absolute_url` and
        there is nothing to prefer over it. The crossposted skeet's
        external embed points here so the embed uri, the document's
        canonical URL and the page carrying the ``site.standard.*`` link
        tags are one and the same, which is the shape bsky.app hydrates
        the enhanced publication card from.
        """
        if not self.atproto_publication_uri:
            return None
        account = self.owner.user.bluesky if self.owner.user_id else None
        if not account:
            return None
        return account.publication_url + self.url

    @classmethod
    def update_by_ap_object(
        cls,
        owner: APIdentity,
        item: Item,
        obj,
        post: "Post",
        crosspost: bool | None = False,
    ) -> Self | None:
        """
        Create or update a content piece with related AP message
        """
        p = cls.get_by_post_id(post.id)
        if not p and not post.local and obj.get("id"):
            # takahe prunes old remote posts, so a refetched post arrives
            # under a new pk; match the piece by its stable AP object id
            # to avoid creating a duplicate
            p = cls.objects.filter(owner=owner, remote_id=obj["id"]).first()
        if p and p.owner.pk != post.author_id:
            logger.warning(f"Owner mismatch: {p.owner.pk} != {post.author_id}")
            return
        local = post.local
        visibility = Takahe.visibility_t2n(post.visibility)
        d = cls.params_from_ap_object(post, obj, p)
        if p:
            # update existing piece
            edited = (
                post.edited
                if local
                else datetime.fromisoformat(obj.get("updated") or obj["published"])
            )
            assert edited is not None
            if p.edited_time >= edited:
                # incoming ap object is not newer than what we have; still
                # link the post in case it replaces a pruned one
                p.relink_post_id(post.id)
                return p
            d["edited_time"] = edited
            d["visibility"] = visibility
            for k, v in d.items():
                setattr(p, k, v)
            if crosspost is not None:
                p.crosspost_when_save = crosspost
            # link within save so the index doc references the post
            p.save(update_fields=d.keys(), link_post_id=post.id)
        else:
            # no previously linked piece, create a new one and link to post
            d.update(
                {
                    "item": item,
                    "owner": owner,
                    "local": post.local,
                    "visibility": visibility,
                    "remote_id": None if local else obj["id"],
                }
            )
            if local:
                d["created_time"] = post.published
                d["edited_time"] = post.edited or post.published
            else:
                d["created_time"] = datetime.fromisoformat(obj["published"])
                d["edited_time"] = datetime.fromisoformat(
                    obj.get("updated") or obj["published"]
                )
            p = cls(**d)
            if crosspost is not None:
                p.crosspost_when_save = crosspost
            p.previous_visibility = visibility
            p.save(link_post_id=post.id)
        if not local:
            # edited_time is auto_now; keep the remote version time
            cls.objects.filter(pk=p.pk).update(edited_time=d["edited_time"])
            p.edited_time = d["edited_time"]
        # subclass may have to add additional code to update type_data in local post
        return p

    @classmethod
    def _delete_crossposts(cls, user_pk, metadata: dict, record_refs=None):
        user = User.objects.get(pk=user_pk)
        toot_id = metadata.get("mastodon_id")
        if toot_id and user.mastodon and not user.mastodon.is_misskey:
            try:
                user.mastodon.delete_post(toot_id)
            except Exception as exc:
                logger.warning(
                    "Delete %s post %s error %s", user.mastodon, toot_id, exc
                )
        post_id = metadata.get("bluesky_id")
        if post_id and user.bluesky:
            try:
                user.bluesky.delete_post(post_id)
            except Exception as e:
                logger.warning(f"Delete {user.bluesky} post {post_id} error {e}")
        if record_refs and user.bluesky:
            for collection, rkey in record_refs:
                try:
                    user.bluesky.delete_record(collection, rkey)
                except Exception as e:
                    logger.warning(
                        f"Delete {user.bluesky} record {collection}/{rkey} error {e}"
                    )

    def delete_crossposts(self):
        metadata = (
            self.metadata.copy() if hasattr(self, "metadata") and self.metadata else {}
        )
        note_id = (
            metadata.get("mastodon_id")
            or (metadata.get("shared_link") or "").rsplit("/", 1)[-1]
        )
        if note_id and self.owner.user_id:
            if key := self._misskey_withdrawal_key(metadata):
                withdrawals.schedule(key, note_id, self.pk)
                metadata.pop("mastodon_id", None)
        # record keys are derived here while the piece still exists so the
        # async job can clean up the PDS without stored state.
        # not gated on metadata: records may exist even when no skeet was
        # ever posted (e.g. the feed post failed but put_record succeeded)
        record_refs = (
            [
                [collection, self.atproto_rkey()]
                for collection in self.atproto_collections()
            ]
            + [
                [collection, self.atproto_document_rkey()]
                for collection in self.atproto_document_collections()
            ]
            if self.owner.user_id and self.owner.user.bluesky
            else []
        )
        if metadata.get("mastodon_id") or metadata.get("bluesky_id") or record_refs:
            django_rq.get_queue("mastodon").enqueue(
                self._delete_crossposts,
                self.owner.user_id,
                metadata,
                record_refs,
            )

    def get_crosspost_params(self) -> dict[str, Any]:
        d = {
            "visibility": self.visibility,
            "update_ids": self.metadata.copy() if hasattr(self, "metadata") else {},
        }
        d.update(self.to_crosspost_params())
        return d

    def _record_crosspost_retry(
        self, platform: str, error_type: int, message: str
    ) -> None:
        CrosspostRetry.objects.update_or_create(
            piece=self,
            platform=platform,
            defaults={
                "user": self.owner.user,
                "error_type": error_type,
                "message": message[:500],
                "state": CrosspostRetry.State.failed,
            },
        )

    def _clear_crosspost_retry(self, platform: str) -> None:
        CrosspostRetry.objects.filter(piece=self, platform=platform).delete()

    def sync_to_social_accounts(
        self, update_mode: int = 0, platforms: list[str] | None = None
    ):
        """update_mode: 0 update if exists otherwise create; 1: delete if exists and create; 2: only create"""
        if (
            update_mode != 2
            and (platforms is None or "mastodon" in platforms)
            and self.owner.user_id
            and (
                self.visibility != VisibilityType.Public
                or self.owner.user.preference.post_public_mode == 4
            )
        ):
            self._queue_narrowed_misskey_copy()
        # keep the legacy payload shape when not filtering by platform, so
        # queued jobs stay compatible with workers across deploys
        args = (update_mode,) if platforms is None else (update_mode, platforms)
        django_rq.get_queue("mastodon").enqueue(self._sync_to_social_accounts, *args)

    def _sync_to_social_accounts(
        self, update_mode: int, platforms: list[str] | None = None
    ):
        activate_language_for_user(self.owner.user)
        for platform, sync in (
            ("mastodon", self.sync_to_mastodon),
            ("threads", self.sync_to_threads),
            ("bluesky", self.sync_to_bluesky),
        ):
            if platforms is None or platform in platforms:
                try:
                    self._sync_crosspost_platform(platform, sync, update_mode)
                except RedisError as exc:
                    logger.warning(
                        "Crosspost to %s for piece %s failed: %s",
                        platform,
                        self.pk,
                        exc,
                    )
                    self._record_crosspost_retry(
                        platform,
                        CrosspostRetry.ErrorType.other,
                        str(
                            _("Crossposting is temporarily unavailable. Please retry.")
                        ),
                    )

    def _lock_crosspost_metadata(self):
        # Lock before reading the ID. Concurrent workers (including records-only
        # sync) must see the last committed metadata before changing any of it.
        self.refresh_from_db(from_queryset=type(self)._base_manager.select_for_update())

    @transaction.atomic
    def _sync_crosspost_platform(self, platform, sync, update_mode):
        try:
            self._lock_crosspost_metadata()
        except self.DoesNotExist:
            return
        metadata = self.metadata.copy()

        # backward compatible with previous way of storing mastodon id
        legacy_mastodon_url = self.metadata.pop("shared_link", None)
        if legacy_mastodon_url and not self.metadata.get("mastodon_id"):
            self.metadata["mastodon_id"] = legacy_mastodon_url.split("/")[-1]
            self.metadata["mastodon_url"] = legacy_mastodon_url

        params = self.get_crosspost_params()
        for key in ("update_id", "reply_to_id"):
            ids = params.pop(key + "s", {})
            if remote_id := ids.get(platform + "_id"):
                params[key] = remote_id
        sync(params, update_mode)
        if self.metadata != metadata:
            # do not trigger sync or index again
            self.save(
                update_fields=["metadata"], post_when_save=False, index_when_save=False
            )

    def sync_bluesky_records(self):
        """Enqueue a records-only PDS sync when the owner opted to always
        publish records; the crosspost switch then only controls whether an
        explicit text post is sent (see :meth:`sync_to_bluesky`).

        Only public writes are gated on the preference: a piece that is no
        longer public always reconciles (drops) its records, since they may
        exist from an earlier crosspost or from before the owner opted out,
        and PDS records are world-readable.
        """
        if not (self.atproto_collections() or self.atproto_document_collections()):
            return
        if not self.owner.user_id:
            return
        user = self.owner.user
        if (
            self.visibility == 0
            and not user.preference.bluesky_publish_records
            and not self.atproto_keeps_records()
        ):
            return
        if not user.bluesky:
            return
        django_rq.get_queue("mastodon").enqueue(self._sync_bluesky_records)

    def atproto_keeps_records(self) -> bool:
        """Whether this public piece keeps the records it already has up to
        date also with "publish records" off; it writes no first one then.
        The default does not: its records stay as they were."""
        return False

    @transaction.atomic
    def _sync_bluesky_records(self):
        # reload like _sync_to_social_accounts: the piece was pickled at
        # enqueue time and may have changed (or been deleted) since
        try:
            self._lock_crosspost_metadata()
        except self.DoesNotExist:
            return
        bluesky = self.owner.user.bluesky
        if not bluesky:
            return
        drop = self.visibility != 0
        if (
            not drop
            and not self.owner.user.preference.bluesky_publish_records
            and not self.atproto_keeps_records()
        ):
            # owner opted out after this job was enqueued; never write
            # records for a public piece without the preference on
            return
        metadata = self.metadata.copy()
        self._sync_records_to_bluesky(bluesky, drop=drop)
        if self.metadata != metadata:
            self.save(
                update_fields=["metadata"], post_when_save=False, index_when_save=False
            )

    def sync_to_bluesky(self, params, update_mode):
        # skip non-public post as Bluesky does not support it
        # update_mode 0 will act like 1 as bsky.app does not support edit
        bluesky = self.owner.user.bluesky
        if not bluesky:
            return False
        if params["visibility"] != 0:
            # piece is no longer public: drop any records previously written
            # to the PDS, since PDS records are world-readable
            self._sync_records_to_bluesky(bluesky, drop=True)
            return False
        if update_mode in [0, 1]:
            post_id = self.metadata.get("bluesky_id")
            if post_id:
                try:
                    bluesky.delete_post(post_id)
                    # the skeet is gone; drop the ids now so a failed repost
                    # below cannot leave a stale bskyPostRef on the document
                    self.metadata.pop("bluesky_id", None)
                    self.metadata.pop("bluesky_cid", None)
                except Exception as e:
                    logger.warning(f"Delete {bluesky} post {post_id} error {e}")
        r = None
        error_type = CrosspostRetry.ErrorType.other
        error_message = ""
        attrs = {"platform": "bluesky", "mode": "post"}
        # back-reference the originating fediverse post on the skeet, mirroring
        # the fediverseUri carried by the net.neodb.* records (same source)
        fediverse_uri = self.latest_post.object_uri if self.latest_post else None
        if fediverse_uri:
            params["fediverse_uri"] = fediverse_uri
        # write the piece's standard.site records first so the skeet's
        # external embed can strong-ref them, which makes bsky.app render
        # the enhanced publication card instead of a plain link card
        refs = self._atproto_embed_refs(bluesky)
        if refs:
            params["associated_refs"] = refs
        try:
            r = bluesky.post(**params)
        except (
            exceptions.UnauthorizedError,
            exceptions.BadRequestError,
            OAuthError,
        ) as e:
            error_message = str(e)
            # an OAuthRejectedError means the stored session could not be
            # refreshed (rotated away, revoked or expired refresh token), so
            # only a new authorization can restore crossposting; a plain
            # OAuthError is a transport failure that a retry may fix
            if (
                isinstance(e, (exceptions.UnauthorizedError, OAuthRejectedError))
                or "ExpiredToken" in error_message
            ):
                # re-authorize if ATProto token is expired
                error_type = CrosspostRetry.ErrorType.auth
                messages.error(
                    bluesky.user,
                    _(
                        "A recent post was not posted to Bluesky, please login NeoDB using ATProto again to re-authorize."
                    ),
                    meta={"url": bluesky.get_reauthorize_url()},
                )
                logger.warning(f"{self} post to {bluesky} failed with auth issue: {e}")
            else:
                logger.warning(f"{self} post to {bluesky} failed: {e}")
        except Exception as e:
            error_message = str(e)
            logger.warning(f"Post to {bluesky} error {e}")
        if r:
            self.metadata.update({"bluesky_" + k: v for k, v in r.items()})
            sentry_count("crosspost.success", attributes=attrs)
            self._clear_crosspost_retry("bluesky")
        else:
            sentry_count("crosspost.failure", attributes=attrs)
            self._record_crosspost_retry("bluesky", error_type, error_message)
        self._sync_records_to_bluesky(bluesky)
        return True

    def _sync_records_to_bluesky(self, bluesky, drop: bool = False):
        """Reconcile this piece's ATProto records on the owner's PDS.

        For every collection the piece manages, the record is written (keyed
        by :meth:`atproto_rkey`, so put_record overwrites in place on edit)
        when present, or deleted otherwise -- including the case where the
        piece is no longer public (``drop``). No state is stored: records are
        reconstructable from the piece, and put/delete are both idempotent.

        Long-form pieces also manage a ``site.standard.document`` record,
        reconciled the same way but keyed by :meth:`atproto_document_rkey`
        (a TID); see :meth:`_sync_document_to_bluesky`.
        """
        collections = self.atproto_collections()
        if collections:
            rkey = self.atproto_rkey()
            try:
                present = (
                    {}
                    if drop
                    else {c: record for c, record in self.to_atproto_records()}
                )
            except Exception as e:
                logger.warning(f"{self} build atproto records error {e}")
                present = None
            if present is not None:
                for collection in collections:
                    try:
                        if collection in present:
                            bluesky.put_record(collection, rkey, present[collection])
                        else:
                            bluesky.delete_record(collection, rkey)
                    except Exception as e:
                        logger.warning(
                            f"{self} sync record {collection} to {bluesky} error {e}"
                        )
        self._sync_document_to_bluesky(bluesky, drop)

    def _sync_document_to_bluesky(self, bluesky, drop: bool = False):
        """Reconcile this piece's ``site.standard.document`` on the owner's PDS.

        Written when the piece is public and :meth:`to_atproto_document`
        yields a record, deleted otherwise. On first write the TID record
        key is frozen in ``metadata["atproto_document_rkey"]`` (persisted by
        the caller's metadata save) so a later ``created_time`` edit cannot
        orphan the record.
        """
        collections = self.atproto_document_collections()
        if not collections:
            return
        document = None
        if not drop:
            try:
                document = self.to_atproto_document()
            except Exception as e:
                logger.warning(f"{self} build atproto document error {e}")
                return
        if document:
            self._put_document_record(bluesky, document)
            return
        rkey = self.atproto_document_rkey()
        for collection in collections:
            try:
                bluesky.delete_record(collection, rkey)
                self.metadata.pop("atproto_document_rkey", None)
                self.metadata.pop("atproto_document_did", None)
                self.metadata.pop("atproto_document_cid", None)
            except Exception as e:
                logger.warning(
                    f"{self} sync document {collection} to {bluesky} error {e}"
                )

    def _with_document_cover(self, bluesky, document: dict) -> dict:
        """Return ``document`` with a ``coverImage`` blob attached when the
        piece exposes cover bytes, else unchanged.

        The blob is uploaded to the PDS here (not in the pure record builder)
        because a blob ref can only be minted with a live client. Failures are
        logged and swallowed so a cover problem never blocks the document
        write itself.
        """
        if "coverImage" in document:
            return document
        try:
            data = self.atproto_document_cover_image()
        except Exception as e:
            logger.warning(f"{self} document cover read error {e}")
            return document
        if not data:
            return document
        # A full crosspost writes the document twice (embed refs, then again
        # with bskyPostRef); cache the uploaded blob on the instance, keyed by
        # PDS, so the same cover is not re-uploaded on the second write.
        uid = getattr(bluesky, "uid", None)
        cache = getattr(self, "_atproto_cover_blob_cache", None)
        if cache and cache.get("uid") == uid:
            return self.atproto_document_with_cover(document, cache["blob"])
        try:
            blob = bluesky.upload_blob_dict(data)
        except Exception as e:
            logger.warning(f"{self} document cover upload error {e}")
            return document
        self._atproto_cover_blob_cache = {"uid": uid, "blob": blob}
        return self.atproto_document_with_cover(document, blob)

    def atproto_document_with_cover(
        self, document: dict[str, Any], blob: dict[str, Any]
    ) -> dict[str, Any]:
        """``document`` with the uploaded cover ``blob`` where its lexicon
        takes it: ``coverImage`` of a ``site.standard.document``."""
        return {**document, "coverImage": blob}

    def _put_document_record(self, bluesky, document=None) -> dict[str, str] | None:
        """Write this piece's ``site.standard.document`` and return the
        record's strong ref (uri + cid), or ``None`` when the piece publishes
        no document or the write failed. Freezes the TID record key in
        ``metadata`` on success; see :meth:`_sync_document_to_bluesky`.
        """
        collections = self.atproto_document_collections()
        if not collections:
            return None
        if document is None:
            try:
                document = self.to_atproto_document()
            except Exception as e:
                logger.warning(f"{self} build atproto document error {e}")
                return None
        if not document:
            return None
        document = self._with_document_cover(bluesky, document)
        rkey = self.atproto_document_rkey()
        ref = None
        for collection in collections:
            try:
                ref = bluesky.put_record(collection, rkey, document)
                self.metadata.setdefault("atproto_document_rkey", rkey)
                # the repo the record lives in, so the page's link tag stays
                # correct (or is suppressed) after an account replacement
                self.metadata["atproto_document_did"] = bluesky.uid
                # changes on each write; a strong ref to the record needs it
                if ref and ref.get("cid"):
                    self.metadata["atproto_document_cid"] = ref["cid"]
            except Exception as e:
                logger.warning(
                    f"{self} sync document {collection} to {bluesky} error {e}"
                )
        return ref

    def _atproto_embed_refs(self, bluesky) -> list[dict[str, str]] | None:
        """Strong refs for a skeet embed's ``associatedRefs``: the owner's
        ``site.standard.publication`` followed by this piece's
        ``site.standard.document``, each written to the PDS beforehand.

        The document is written here without ``bskyPostRef`` (the skeet does
        not exist yet) and rewritten with it by the post-crosspost record
        sync; Bluesky hydrates the refs by uri, so the cid going stale on
        that second write is expected (bsky.app deliberately keeps the
        snapshot instead of re-rendering edited records).
        """
        if DOCUMENT_NSID not in self.atproto_document_collections():
            return None
        refs = []
        try:
            publication_ref = bluesky.get_publication_ref()
        except Exception as e:
            logger.warning(f"{self} publication ref error {e}")
            publication_ref = None
        if publication_ref:
            refs.append(publication_ref)
        document_ref = self._put_document_record(bluesky)
        if document_ref:
            refs.append(document_ref)
        return refs or None

    def sync_to_threads(self, params, update_mode):
        # skip non-public post as Threads does not support it
        # update_mode will be ignored as update/delete are not supported either
        threads = self.owner.user.threads
        # return
        if params["visibility"] != 0 or not threads:
            return False
        attrs = {"platform": "threads", "mode": "post"}
        r = None
        error_message = ""
        try:
            r = threads.post(**params)
        except RequestAborted:
            logger.warning(f"{self} post to {threads} failed")
            messages.error(threads.user, _("A recent post was not posted to Threads."))
        except Exception as e:
            error_message = str(e)
            logger.warning(f"Post to {threads} error {e}")
        if r:
            self.metadata.update({"threads_" + k: v for k, v in r.items()})
            sentry_count("crosspost.success", attributes=attrs)
            self._clear_crosspost_retry("threads")
        else:
            sentry_count("crosspost.failure", attributes=attrs)
            self._record_crosspost_retry(
                "threads", CrosspostRetry.ErrorType.other, error_message
            )
        return True

    def _misskey_withdrawal_key(self, metadata):
        if origin := withdrawals.publisher(metadata):
            return [self.owner.user_id, *origin]
        account = self.owner.user.mastodon
        if account and account.is_misskey:
            url = metadata.get("mastodon_url") or metadata.get("shared_link")
            note_id = metadata.get("mastodon_id") or (url or "").rsplit("/", 1)[-1]
            if note_id and url == account._misskey.note_url(note_id):
                return account.withdrawal_key
        return None

    def _misskey_audience_may_have_narrowed(self):
        return (
            self.visibility > self.metadata.get("mastodon_visibility", 0)
            or self.visibility == VisibilityType.Private
            or (
                self.visibility == VisibilityType.Public
                and self.owner.user.preference.post_public_mode == 4
            )
        )

    @transaction.atomic
    def _queue_narrowed_misskey_copy(self):
        # Record the withdrawal before handing publication to RQ. If Redis
        # goes offline while the worker runs, cleanup is already durable.
        if not withdrawals.publisher(getattr(self, "metadata", {}) or {}):
            account = self.owner.user.mastodon
            if not account or not account.is_misskey:
                return
        try:
            self._lock_crosspost_metadata()
        except self.DoesNotExist:
            return
        metadata = self.metadata
        note_id = (
            metadata.get("mastodon_id")
            or (metadata.get("shared_link") or "").rsplit("/", 1)[-1]
        )
        if not note_id or not self._misskey_audience_may_have_narrowed():
            return
        account_key = self._misskey_withdrawal_key(metadata)
        if not account_key:
            return
        withdrawals.schedule(
            account_key, note_id, self.pk, narrowed_at=self.edited_time.isoformat()
        )
        self._forget_fediverse_copy()
        self.save(
            update_fields=["metadata"], post_when_save=False, index_when_save=False
        )

    def _forget_fediverse_copy(self):
        for key in (
            "shared_link",
            "mastodon_id",
            "mastodon_url",
            "mastodon_visibility",
            "mastodon_publisher",
        ):
            self.metadata.pop(key, None)

    def sync_to_mastodon(self, params, update_mode):
        mastodon = self.owner.user.mastodon
        publisher = withdrawals.publisher(self.metadata)
        if (
            not publisher
            and mastodon
            and mastodon.is_misskey
            and params.get("update_id")
            and not self._misskey_withdrawal_key(self.metadata)
        ):
            params.pop("update_id")
            self._forget_fediverse_copy()
        if publisher and (not mastodon or [mastodon.domain, mastodon.uid] != publisher):
            # Remote note IDs are local to their server. A replacement login
            # must never receive an edit or deletion for the previous account.
            if old_id := params.pop("update_id", None):
                origin = [self.owner.user_id, *publisher]
                if update_mode == 2:
                    withdrawals.retain(origin, old_id, self.pk)
                else:
                    withdrawals.schedule(origin, old_id, self.pk)
                self._forget_fediverse_copy()
        if not mastodon:
            return False
        # a non-public post cannot be boosted from another account, so post a
        # copy with the same visibility instead; a copy left from an earlier
        # non-public version is kept when the piece turns public, as it may
        # already have replies
        if self.owner.user.preference.mastodon_repost_mode == 1 or self.visibility != 0:
            if mastodon.is_misskey:
                params["piece_id"] = self.pk
            if update_mode == 1 and not mastodon.is_misskey:
                toot_id = self.metadata.pop("mastodon_id", None)
                if toot_id:
                    self.metadata.pop("mastodon_url", None)
                    mastodon.delete_post(toot_id)
            elif update_mode == 2:
                old_id = params.pop("update_id", None)
                if old_id and mastodon.is_misskey:
                    withdrawals.retain(mastodon.withdrawal_key, old_id, self.pk)
            published = self.crosspost_to_mastodon(params)
            if mastodon.is_misskey:
                if published:
                    self.metadata["mastodon_visibility"] = self.visibility
                    self.metadata["mastodon_publisher"] = [
                        mastodon.domain,
                        mastodon.uid,
                    ]
                elif (
                    params.get("update_id")
                    and self._misskey_audience_may_have_narrowed()
                ):
                    # A rejected edit must still withdraw a copy whose audience
                    # can now be too broad, including changed direct recipients.
                    self._forget_fediverse_copy()
            return published
        elif self.latest_post:
            assert self.latest_post.url is not None
            try:
                boosted, reason = mastodon.boost(self.latest_post.url)
            except PermissionDenied:
                self._record_crosspost_retry(
                    "mastodon", CrosspostRetry.ErrorType.auth, ""
                )
                messages.error(
                    mastodon.user,
                    _("Please re-authorize your Fediverse account to crosspost."),
                    meta={"url": mastodon.get_reauthorize_url()},
                )
                return False
            if boosted:
                self._clear_crosspost_retry("mastodon")
            else:
                messages.error(
                    mastodon.user,
                    _("Your Fediverse account could not boost a recent post."),
                )
                self._record_crosspost_retry(
                    "mastodon", CrosspostRetry.ErrorType.other, reason
                )
        else:
            logger.warning("No post found for piece")
            self._record_crosspost_retry(
                "mastodon",
                CrosspostRetry.ErrorType.other,
                str(_("Original post no longer exists.")),
            )
        return True

    def crosspost_to_mastodon(self, params):
        mastodon = self.owner.user.mastodon
        if not mastodon:
            return False
        attrs = {"platform": "mastodon", "mode": "post"}
        try:
            r = mastodon.post(**params)
        except PermissionDenied:
            messages.error(
                mastodon.user,
                _("Please re-authorize your Fediverse account to crosspost."),
                meta={"url": mastodon.get_reauthorize_url()},
            )
            sentry_count("crosspost.failure", attributes=attrs)
            self._record_crosspost_retry("mastodon", CrosspostRetry.ErrorType.auth, "")
            return False
        except RequestAborted as e:
            logger.warning(f"{self} post to {mastodon} failed: {e}")
            messages.error(
                mastodon.user,
                _("Your Fediverse account could not publish a recent post."),
            )
            sentry_count("crosspost.failure", attributes=attrs)
            self._record_crosspost_retry(
                "mastodon", CrosspostRetry.ErrorType.other, str(e)
            )
            return False
        self.metadata.update({"mastodon_" + k: v for k, v in r.items()})
        sentry_count("crosspost.success", attributes=attrs)
        self._clear_crosspost_retry("mastodon")
        return True

    def get_ap_data(self) -> dict[str, Any]:
        return {
            "object": {
                "tag": (
                    [self.item.ap_object_ref]  # type:ignore
                    if hasattr(self, "item")
                    else []
                ),
                "relatedWith": [self.ap_object],
            }
        }

    def delete_from_timeline(self):
        Takahe.delete_posts(self.all_post_ids)

    def private_root(self) -> "Piece":
        """The piece whose visibility this one follows."""
        return self

    def private_siblings(self) -> list["Piece"]:
        """Pieces that share this one's posts, so turn private with it."""
        return []

    def private_post_ids(self) -> set[int]:
        ids = set(self.all_post_ids)
        for sibling in self.private_siblings():
            ids.update(sibling.all_post_ids)
        return ids

    def make_private(
        self, withdraw_crossposts: bool = False, batch: bool = False
    ) -> tuple[bool, list[int]]:
        """Narrow this piece and every post it made to the owner, without
        posting again: takahe retracts the posts from other servers. Returns
        whether anything changed, and the ids of the posts narrowed; False
        while a latest post being sent keeps the pieces public. With batch,
        the caller updates the index and webhooks for many pieces."""
        if not self.local:
            raise ValueError(f"{self} is not local")
        post_ids = self.private_post_ids()
        # change nothing while a post is being sent, so that the member can
        # simply try again later
        if Takahe.posts_in_delivery(post_ids):
            return False, []
        pieces = [self, *self.private_siblings()]
        narrowed = narrow_posts(self.owner_id, post_ids, reindex=not batch)
        # an edit or a delivery that began after the check keeps its post
        # shared. An edit never widens a post, so a piece stays public while
        # the post its edits go to is shared; an older post left shared
        # does not hold it
        shared = Takahe.shared_posts(post_ids)
        if any(piece.latest_post_id in shared for piece in pieces):
            return False, narrowed
        changed = False
        for piece in pieces:
            if piece.visibility != VisibilityType.Private:
                piece.visibility = VisibilityType.Private  # pyrefly: ignore[read-only]
                piece.previous_visibility = VisibilityType.Private
                piece.save(
                    update_fields=["visibility"],
                    post_when_save=False,
                    index_when_save=False,
                )
                changed = True
        if withdraw_crossposts:
            self.withdraw_crossposts()
        if not changed and not narrowed:
            return False, narrowed
        if not withdraw_crossposts:
            for piece in pieces:
                piece.sync_bluesky_records()
        if not batch:
            self.update_index()
            self.sync_to_webhooks("update")
        return True, narrowed

    @transaction.atomic
    def withdraw_crossposts(self) -> None:
        """Delete the copies posted to linked accounts, and forget their ids so
        a later edit does not try to update them."""
        if not hasattr(self, "metadata"):
            return
        try:
            self._lock_crosspost_metadata()
        except self.DoesNotExist:
            return
        self.delete_crossposts()
        self._forget_fediverse_copy()
        self.metadata.pop("bluesky_id", None)
        self.metadata.pop("bluesky_cid", None)
        self.save(
            update_fields=["metadata"], post_when_save=False, index_when_save=False
        )

    def sync_to_timeline(self, update_mode: int = 0):
        """update_mode: 0 update if exists otherwise create; 1: delete if exists and create; 2: only create"""
        user = self.owner.user
        v = Takahe.visibility_n2t(self.visibility, user.preference.post_public_mode)
        existing_post = self.latest_post
        language = self.language_when_save
        if language is None:
            language = existing_post.language if existing_post else user.macrolanguage
        if existing_post:
            if (
                existing_post.state in ["deleted", "deleted_fanned_out"]
                or update_mode == 2
            ):
                existing_post = None
            elif update_mode == 1:
                Takahe.delete_posts([existing_post.pk])
                existing_post = None
        params = {
            "author_pk": self.owner.pk,
            "visibility": v,
            "post_pk": existing_post.pk if existing_post else None,
            "post_time": self.created_time,  # subclass must have this
            "edit_time": self.edited_time,  # subclass must have this
            "data": self.get_ap_data(),
            "language": language,
            "application_id": self.application_id_when_save,
        }
        params.update(self.to_post_params())
        if self.mentions_when_save is not None:
            params["mentions"] = self.mentions_when_save
        post = Takahe.post(**params)  # pyrefly: ignore[missing-argument]
        if post and post != existing_post:
            self.link_post_id(post.pk)
        return post

    def update_index(self):
        index = JournalIndex.instance()
        doc = index.piece_to_doc(self)
        if doc:
            try:
                index.delete_by_piece([self.pk])
                index.replace_docs([doc])
            except Exception as e:
                logger.error(f"Indexing {self} error {e}")

    def delete_index(self):
        index = JournalIndex.instance()
        index.delete_by_piece([self.pk])

    def to_indexable_doc(self) -> dict[str, Any]:
        raise NotImplementedError(
            f"{self.__class__} should override this to make itself searchable"
        )


class PiecePost(models.Model):
    post_id: int
    piece = models.ForeignKey(
        Piece, on_delete=models.CASCADE, related_name="post_relations"
    )
    post = models.ForeignKey(
        "takahe.Post", db_constraint=False, db_index=True, on_delete=models.DO_NOTHING
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["piece", "post"], name="unique_piece_post"),
        ]


def narrow_posts(
    owner_pk: int, post_ids: Iterable[int], reindex: bool = True
) -> list[int]:
    """Narrow an owner's posts to the owner (see Takahe.make_posts_private).
    Returns the ids narrowed."""
    narrowed = Takahe.make_posts_private(post_ids, owner_pk)
    if reindex:
        reindex_loose_posts(narrowed)
    return narrowed


def reindex_loose_posts(post_ids: list[int]) -> bool:
    """Refresh the search docs of posts that no piece indexes. Returns False
    when the index refused them."""
    if not post_ids:
        return True
    try:
        # A post that a piece indexes gives that piece's doc, which the piece
        # refreshes. An old mark post keeps its comment link after a shelf
        # change, yet has a doc of its own.
        docs = [
            doc
            for doc in JournalIndex.posts_to_docs(Takahe.get_posts(post_ids))
            if doc.get("piece_class") == ["Post"]
        ]
        return not docs or JournalIndex.instance().replace_docs(docs) == len(docs)
    except Exception as e:
        logger.error(f"Indexing posts {post_ids} error {e}")
        return False


def prefetch_latest_posts(pieces: Sequence["Piece"]) -> None:
    """Batch-prefetch latest_post_id and latest_post for a list of Piece objects.

    Avoids N+1 queries when templates access piece.latest_post, which would
    otherwise trigger one PiecePost query and one Post query per piece.

    Latest is picked by ``PiecePost.pk`` (monotonic per insertion),
    matching ``Piece.latest_post_id``'s logic.
    """
    if not pieces:
        return
    piece_ids = [p.pk for p in pieces]
    # For each piece pick the PiecePost row with the largest pk
    # (=most-recently inserted link), then grab its post_id.
    piece_to_latest: dict[int, int] = dict(
        PiecePost.objects.filter(piece_id__in=piece_ids)
        .order_by("piece_id", "-pk")
        .distinct("piece_id")
        .values_list("piece_id", "post_id")
    )
    all_post_ids = list(piece_to_latest.values())
    posts_by_id = (
        {p.pk: p for p in Takahe.get_posts(all_post_ids)} if all_post_ids else {}
    )
    for piece in pieces:
        post_id = piece_to_latest.get(piece.pk)
        piece.__dict__["latest_post_id"] = post_id
        piece.__dict__["latest_post"] = posts_by_id.get(post_id) if post_id else None


def pieces_by_post_id(post_ids: list[int]) -> dict[int, "Piece"]:
    """The piece of each post as Piece.get_by_post_id gives it, the first
    linked, for many posts in two queries."""
    first: dict[int, int] = {}
    for post_id, piece_id in (
        PiecePost.objects.filter(post_id__in=post_ids)
        .order_by("pk")
        .values_list("post_id", "piece_id")
    ):
        first.setdefault(post_id, piece_id)
    if not first:
        return {}
    pieces = {p.pk: p for p in Piece.objects.filter(pk__in=set(first.values()))}
    return {
        post_id: pieces[piece_id]
        for post_id, piece_id in first.items()
        if piece_id in pieces
    }


def pick_post_piece(pieces: list["Piece"]) -> "Piece | None":
    """The piece a post stands for when several are linked to it: a mark post
    also carries the mark's comment and rating, a BookWyrm review post its
    rating. An older mark post that a shelf change left with the comment and
    a visit stands for the visit, as it does with the visit alone."""
    from journal.models import Checkin, Review, ShelfMember

    if len(pieces) == 1:
        return pieces[0]
    for cls in (ShelfMember, Review, Checkin):
        piece = next((p for p in pieces if p.__class__ == cls), None)
        if piece:
            return piece
    return None


def prefetch_pieces_for_posts(
    posts: list["Post"], viewer: APIdentity | None = None
) -> None:
    """
    Batch-prefetch piece and item for a list of Post objects to avoid N+1 queries.
    With a viewer, also attach the viewer's own Mark to each item as ``item.mark``
    so the bookmark action can render its state without a query per post.
    The group a Page card names is looked up here too, for the same reason:
    every list of posts comes through this call.
    """
    from catalog.models import Item
    from journal.models import Mark, ShelfMember

    if not posts:
        return
    Takahe.prefetch_local_communities(posts)
    post_ids = [p.pk for p in posts]
    # Collect piece IDs grouped by post from the through table
    piece_ids_by_post: dict[int, list[int]] = {}
    all_piece_ids: set[int] = set()
    for rel in PiecePost.objects.filter(post_id__in=post_ids).values(
        "post_id", "piece_id"
    ):
        piece_ids_by_post.setdefault(rel["post_id"], []).append(rel["piece_id"])
        all_piece_ids.add(rel["piece_id"])
    # Fetch all pieces via polymorphic manager to get concrete types
    pieces_by_id: dict[int, Piece] = {
        p.pk: p for p in Piece.objects.filter(pk__in=all_piece_ids)
    }
    # Resolve piece per post
    all_pieces: list[Piece | None] = []
    item_ids: set[int] = set()
    for post in posts:
        pids = piece_ids_by_post.get(post.pk, [])
        pcs = [pieces_by_id[pid] for pid in pids if pid in pieces_by_id]
        piece = pick_post_piece(pcs)
        post.__dict__["piece"] = piece
        all_pieces.append(piece)
        item_id = getattr(piece, "item_id", None) if piece else None
        if item_id:
            item_ids.add(item_id)
    from journal.models.event import resolve_note_places

    resolve_note_places(posts)
    # Batch-fetch items
    items_by_id = {i.pk: i for i in Item.objects.filter(pk__in=item_ids)}
    for post, piece in zip(posts, all_pieces):
        item_id = getattr(piece, "item_id", None) if piece else None
        if item_id:
            item = items_by_id.get(item_id)
            if item:
                setattr(piece, "item", item)
            post.__dict__["item"] = item
        else:
            post.__dict__["item"] = None
    # Batch-prefetch item-card related data so feed templates (item card,
    # rating, credits, external resources) don't fire per-item queries while
    # rendering feed_events.html. Mirrors the list-view prefetch in
    # journal.views.common. Public tags are not shown on feed cards, so they
    # are intentionally not attached.
    items = list(items_by_id.values())
    if items:
        from journal.models import Rating

        Item.prefetch_parent_items(items)
        Item.prefetch_credits(items)
        Item.prefetch_latest_episodes(items)
        Rating.attach_to_items(items)
        # Feed cards render with allow_embed=1, so Album.get_embed_link reads
        # res.metadata (Bandcamp/YouTube ids). Keep metadata in the deferred set
        # to avoid a per-resource deferred load; only the large other_lookup_ids
        # column is skipped.
        prefetch_related_objects(
            items,
            Item.external_resources_prefetch(with_metadata=True),
        )
        if viewer:
            marks = {}
            for item in items:
                m = Mark(viewer, item)
                m.shelfmember = None
                marks[item.pk] = m
                item.mark = m
            for sm in ShelfMember.objects.filter(
                owner=viewer, item_id__in=items_by_id
            ).select_related("parent"):
                marks[sm.item_id].shelfmember = sm


class PieceInteraction(models.Model):
    target = models.ForeignKey(
        Piece, on_delete=models.CASCADE, related_name="interactions"
    )
    target_type = models.CharField(max_length=50)
    interaction_type = models.CharField(max_length=50)
    identity = models.ForeignKey(
        APIdentity, on_delete=models.CASCADE, related_name="interactions"
    )
    created_time = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["identity", "interaction_type", "target"],
                name="unique_interaction",
            ),
        ]
        indexes = [
            models.Index(fields=["identity", "interaction_type", "created_time"]),
            models.Index(fields=["target", "interaction_type", "created_time"]),
        ]


class Content(Piece):
    if TYPE_CHECKING:
        owner_id: int
        item_id: int

    owner = models.ForeignKey(APIdentity, on_delete=models.PROTECT)
    visibility = models.PositiveSmallIntegerField(
        choices=VisibilityType.choices, default=0, null=False
    )
    created_time = models.DateTimeField(default=timezone.now)
    edited_time = models.DateTimeField(auto_now=True)
    metadata = models.JSONField(default=dict)
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    remote_id = models.CharField(max_length=200, null=True, default=None)

    def __str__(self):
        return f"{self.__class__.__name__}:{self.uuid}@{self.item}"

    # content fields compared by dedupe_newest; only types where (owner,
    # item) is logically unique should set this (Comment, Review). The
    # empty default means nothing is ever deleted by accident.
    dedupe_content_fields: tuple[str, ...] = ()

    @classmethod
    def dedupe_newest(cls, owner: APIdentity, item: Item) -> Self | None:
        """Return the newest piece for (owner, item), deleting older
        duplicates whose dedupe_content_fields all match it.

        Only for types where (owner, item) is logically unique but not
        DB-enforced (Comment, Review — unlike Rating/ShelfMember there is no
        unique constraint, so concurrent inbound fetch workers can race
        duplicate rows in). Never use for Note, which allows multiple pieces
        per (owner, item) by design.
        """
        pieces = list(
            cls.objects.filter(owner=owner, item=item).order_by("-edited_time", "-pk")
        )
        newest = pieces[0] if pieces else None
        fields = cls.dedupe_content_fields
        if newest and fields:
            for dup in pieces[1:]:
                if all(getattr(dup, f) == getattr(newest, f) for f in fields):
                    logger.warning(f"deleting duplicate {dup!r} of {newest!r}")
                    dup.delete()
        return newest

    @classmethod
    def apply_ap_update(
        cls,
        p: Self | None,
        owner: APIdentity,
        item: Item,
        d: dict[str, Any],
        link_post_id: int | None = None,
    ) -> Self:
        """Save inbound AP fields onto the already-fetched piece, or create one.

        Updates the fetched row directly; a second lookup via
        update_or_create can hit raced duplicates (no unique constraint on
        owner+item for Comment/Review).

        ``link_post_id`` is linked within save() so the index doc written
        by ``index_when_save`` classes references the post (#1761).
        """
        if p:
            for k, v in d.items():
                setattr(p, k, v)
        else:
            p = cls(owner=owner, item=item, **d)
        p.save(link_post_id=link_post_id if link_post_id else -1)
        return p

    @property
    def display_title(self) -> str:
        raise NotImplementedError("subclass should override this")

    @property
    def brief_description(self) -> str:
        raise NotImplementedError("subclass should override this")

    class Meta:
        abstract = True


class Debris(Content):
    class_name = CharField(max_length=50)

    class Meta:
        indexes = [
            models.Index(fields=["remote_id"], name="debris_remote_id_idx"),
        ]

    @classmethod
    def create_from_piece(cls, c: "Content | ListMember"):
        return cls.objects.create(
            class_name=c.__class__.__name__,
            owner=c.owner,
            visibility=c.visibility,
            created_time=c.created_time,
            metadata=c.ap_object,
            item=c.item,
            remote_id=c.remote_id if hasattr(c, "remote_id") else None,
        )

    def to_indexable_doc(self) -> dict[str, Any]:
        return {}
