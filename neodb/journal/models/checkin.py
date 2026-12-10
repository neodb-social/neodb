import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from enum import Enum
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal, override

from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.db.models import prefetch_related_objects
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import gettext as _

from catalog.models import Item, Place
from journal.search import JournalIndex
from takahe.models import Post
from takahe.utils import Takahe
from users.models import APIdentity

from .attachment import Attachment, PostMediaMixin
from .common import (
    Content,
    Piece,
    PiecePost,
    VisibilityType,
    q_piece_visible_to_user,
)
from .renderers import render_post_with_macro, render_spoiler_text, render_text
from .shelf import ShelfMember, ShelfType

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser

    from users.models import User

    from .review import Review

logger = logging.getLogger(__name__)

MAX_CHECKIN_PHOTOS = 4
# marks "at <place>" in the HTML of a mark or review post
PLACE_PHRASE_CLASS = "neodb-place"
# set on a mark or review by Checkin.attach_shown
SHOWN_CHECKIN_ATTR = "_shown_checkin"
# in the metadata of a linked check-in: the owner chose that only they see it
PLACE_PRIVATE_KEY = "place_private"
# in the metadata of the mark of a place: the uuid of the check-in that put
# it on the complete shelf, while the mark has no post of its own
MADE_BY_CHECKIN_KEY = "made_by_checkin"


class Unchanged(Enum):
    """The place of a mark or review is not part of the change."""

    UNCHANGED = "unchanged"


UNCHANGED = Unchanged.UNCHANGED
PlaceChange = Place | None | Literal[Unchanged.UNCHANGED]


def tells_about_others(post: Post) -> bool:
    """Whether a post tells about a piece other than a check-in, such as a
    mark or a review with its check-in in it."""
    obj = (post.type_data or {}).get("object") or {}
    related = obj.get("relatedWith") or []
    return any(isinstance(o, dict) and o.get("type") != "Checkin" for o in related)


class Checkin(PostMediaMixin, Content):
    """A visit of the owner to a place at a time.

    ``item`` is the place and ``created_time`` is the time of the visit.
    """

    url_path = "checkin"
    post_when_save = True
    index_when_save = True
    # photos come from the web and API forms only, never through the post
    post_media_from_records = True
    webhook_event = "checkin"

    content = models.TextField(blank=True, default="")
    # what the owner saw at the place, if anything
    related_item = models.ForeignKey(
        Item,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="related_checkins",
    )
    # the mark or review whose "Where" made this check-in; when they have
    # the same visibility, the post of the source tells about the visit and
    # the check-in has no post of its own
    source = models.ForeignKey(
        Piece,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="linked_checkins",
    )
    # the visit of an earlier finish of the source, which a later finish
    # does not change
    past_visit = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=["owner", "item", "created_time"]),
            models.Index(fields=["item", "created_time"], name="checkin_item_time_idx"),
            models.Index(fields=["remote_id"], name="checkin_remote_id_idx"),
            models.Index(fields=["edited_time"], name="checkin_edited_time_idx"),
        ]
        constraints = [
            # a mark or review tells of one current visit at most
            models.UniqueConstraint(
                fields=["source"],
                condition=models.Q(past_visit=False),
                name="checkin_one_current_visit",
            ),
        ]

    @property
    def html(self) -> str:
        return render_text(self.content)

    @property
    def place(self) -> Place | None:
        return self.item if isinstance(self.item, Place) else None

    @property
    def shown_related_item(self) -> Item | None:
        """The item seen there, unless it was deleted from the catalog."""
        item = self.related_item
        return None if item is None or item.is_deleted else item

    @property
    def delete_url(self) -> str:
        return reverse("journal:checkin_delete", args=[self.uuid])

    @cached_property
    def source_piece(self) -> Piece | None:
        """The mark or review of this visit, as its own class."""
        if not self.source_id:
            return None
        return Piece.objects.filter(pk=self.source_id).first()

    @property
    def embedded(self) -> bool:
        """Whether the posts of the source tell about this visit."""
        source = self.source_piece
        return source is not None and source.visibility == self.visibility

    def told_by(self, source: Piece) -> bool:
        """Whether the current post and the doc of ``source`` tell about this
        visit: the current one with the same visibility, never for a wish."""
        if self.past_visit or self.visibility != source.visibility or not self.place:
            return False
        return not (
            isinstance(source, ShelfMember) and source.shelf_type == ShelfType.WISHLIST
        )

    @classmethod
    def embedded_for(cls, source: Piece) -> "Checkin | None":
        """The visit that the current post and the doc of ``source`` tell."""
        if isinstance(source, ShelfMember) and source.shelf_type == ShelfType.WISHLIST:
            return None
        checkin = cls.current_for(source)
        return checkin if checkin and checkin.told_by(source) else None

    def place_private_for(self, source_visibility: int | None) -> bool:
        """Whether the owner chose in the "Where" of the source that only they
        see this visit. A visit linked before the choice was stored tells it
        by being more private than ``source_visibility``."""
        chosen = self.metadata.get(PLACE_PRIVATE_KEY)
        if isinstance(chosen, bool):
            return chosen
        return source_visibility is not None and self.visibility > source_visibility

    @classmethod
    def prefetch_embedded(cls, pieces: Iterable[Piece]) -> None:
        """Set ``embedded_checkin`` of the marks and reviews in ``pieces``
        with a fixed number of queries, as for a bulk reindex."""
        from .review import Review  # review.py imports this module

        sources = [
            p
            for p in pieces
            if isinstance(p, (ShelfMember, Review))
            and "embedded_checkin" not in p.__dict__
        ]
        if not sources:
            return
        # told_by and the doc of a mark read its shelf type
        prefetch_related_objects(
            [
                s
                for s in sources
                if isinstance(s, ShelfMember) and not hasattr(s, "_shelf_type")
            ],
            "parent",
        )
        found: dict[int, Checkin] = {}
        for c in (
            cls.objects.filter(source_id__in=[s.pk for s in sources], past_visit=False)
            .prefetch_related("item")
            .order_by("source_id", "-pk")
        ):
            if c.source_id:
                found.setdefault(c.source_id, c)
        for s in sources:
            c = found.get(s.pk)
            s.__dict__["embedded_checkin"] = c if c and c.told_by(s) else None

    @property
    def in_source_doc(self) -> bool:
        """Whether the doc of the source holds this visit; a past visit has a
        doc of its own, keyed by the older post that tells about it."""
        source = self.source_piece
        return source is not None and self.told_by(source)

    def private_root(self) -> Piece:
        source = self.source_piece
        return source if source is not None and self.embedded else self

    @property
    def place_phrase(self) -> str:
        """HTML for "at <place>" in the post of the source.

        The marker class lets an older post lose the phrase without knowing
        the current title or address of the place.
        """
        link = f"{settings.SITE_INFO['site_url']}/~neodb~{self.item.url}"
        place = f'<a href="{link}">{escape(self.item.display_title)}</a>'
        phrase = _("at {place}").format(place=place)
        return f' <span class="{PLACE_PHRASE_CLASS}">{phrase}</span>'

    def embed_in(self, data: dict[str, Any]) -> None:
        """Add this visit to the ActivityPub data of the post of its source."""
        data["object"]["relatedWith"].append(self.ap_object)
        location = self.ap_location
        if location:
            data["object"]["location"] = location

    def _shared_posts(self) -> list[Post]:
        posts = Post.objects.filter(pk__in=self.all_post_ids).only("pk", "type_data")
        return [p for p in posts if tells_about_others(p)]

    def remove_from_posts(self, rerendered: set[int] | None = None) -> None:
        """Take this visit out of the posts of its source, and unlink them.

        A post in ``rerendered`` is only unlinked, as its source renders it
        again right after.
        """
        shared = [p.pk for p in self._shared_posts()]
        if not shared:
            return
        edited = [
            pk
            for pk in shared
            if pk not in (rerendered or set())
            and Takahe.remove_from_post(pk, self.absolute_url, PLACE_PHRASE_CLASS)
        ]
        PiecePost.objects.filter(piece=self, post_id__in=shared).delete()
        self._invalidate_post_caches()
        if edited:
            JournalIndex.instance().replace_posts(Takahe.get_posts(edited))

    def delete_own_posts(self) -> None:
        """Delete the posts of this visit that tell about nothing else."""
        shared = {p.pk for p in self._shared_posts()}
        own = [pk for pk in self.all_post_ids if pk not in shared]
        if own:
            Takahe.delete_posts(own)
            PiecePost.objects.filter(piece=self, post_id__in=own).delete()
            self._invalidate_post_caches()

    def sync_to_timeline(self, update_mode: int = 0):
        if self.embedded:
            return None
        # its own post must never be one that tells about another piece
        self.remove_from_posts()
        return super().sync_to_timeline(update_mode)

    def sync_to_social_accounts(
        self, update_mode: int = 0, platforms: list[str] | None = None
    ):
        if self.embedded:
            return
        return super().sync_to_social_accounts(update_mode, platforms)

    def delete_from_timeline(self):
        self.remove_from_posts()
        super().delete_from_timeline()

    def update_index(self):
        source = self.source_piece if self.in_source_doc else None
        if source is None:
            super().update_index()
            return
        # indexed within the doc of its source, which has the same post
        super().delete_index()
        source.update_index()

    def save(self, *args: Any, **kwargs: Any) -> None:
        super().save(*args, **kwargs)
        # by an edit, the Where of its source, or make_private
        self.narrow_made_mark()

    def delete(self, *args, **kwargs):
        source = self.source_piece
        r = super().delete(*args, **kwargs)
        if source is not None:
            source.__dict__.pop("embedded_checkin", None)
            source.update_index()
            # the page of a review tells where; its conditional GET must not
            # keep the place
            type(source).objects.filter(pk=source.pk).update(edited_time=timezone.now())
        return r

    def tell_in_source_post(self) -> None:
        """Edit the latest post of the source to tell this visit, for a visit
        linked after that post was made, as an import does."""
        source = self.source_piece
        if source is None or source.latest_post is None:
            return
        if getattr(source, "embedded_checkin", None) != self:
            return
        source.sync_to_timeline(0)

    @property
    def ap_object(self) -> dict[str, Any]:
        d = {
            "id": self.absolute_url,
            "type": "Checkin",
            "content": self.content,
            "published": self.created_time.isoformat(),
            "updated": self.edited_time.isoformat(),
            "attributedTo": self.owner.actor_uri,
            "withRegardTo": self.item.absolute_url,
            "href": self.absolute_url,
        }
        if self.related_item:
            d["relatedItem"] = self.related_item.absolute_url
        return d

    @property
    def ap_location(self) -> dict[str, Any] | None:
        """The place as an ActivityStreams ``Place``, for ``location``."""
        place = self.place
        if place is None:
            return None
        d: dict[str, Any] = {
            "type": "Place",
            "name": place.display_title,
            "url": place.absolute_url,
        }
        if place.has_coordinates:
            d["latitude"] = place.latitude
            d["longitude"] = place.longitude
        return d

    def get_ap_data(self) -> dict[str, Any]:
        data = super().get_ap_data()
        location = self.ap_location
        if location:
            data["object"]["location"] = location
        return data

    @override
    @classmethod
    def params_from_ap_object(
        cls, post: Post, obj: dict[str, Any], piece: "Checkin | None"
    ) -> dict[str, Any]:
        content = obj.get("content")
        return {"content": content.strip() if isinstance(content, str) else ""}

    @staticmethod
    def _resolve_ap_item(url: Any, typ: str = "") -> Item | None:
        """The item at an IRI from a peer; never raises."""
        if not url or not isinstance(url, str):
            return None
        try:
            return Item.get_by_ap_object({"type": typ, "href": url})
        except Exception as e:
            logger.warning(f"unable to resolve {url}: {e}")
            return None

    @classmethod
    def place_from_ap_object(
        cls, item: Item, obj: dict[str, Any]
    ) -> tuple[Place | None, Item | None]:
        """The place of an inbound check-in and the item seen there.

        ``item`` is the item the post is tagged with. A ``withRegardTo`` place
        other than that item makes the tagged item the one seen there. The
        item seen is never the place, nor any other place.
        """
        place = cls._resolve_ap_item(obj.get("withRegardTo"), "Place")
        if isinstance(place, Place) and place.pk != item.pk:
            return place, None if isinstance(item, Place) else item
        if not isinstance(item, Place):
            return None, None
        related = cls._resolve_ap_item(obj.get("relatedItem"))
        if related and (related.pk == item.pk or isinstance(related, Place)):
            related = None
        return item, related

    @classmethod
    def _clamp_published(cls, obj: dict[str, Any]) -> dict[str, Any]:
        """A peer may date a visit in the future, which would stay at the top
        of the place page; the visit time is no later than now. A time with no
        offset is UTC, and is rewritten with it so that it is not read in the
        zone of this site."""
        times: dict[str, str] = {}
        for key in ("published", "updated"):
            try:
                value = datetime.fromisoformat(obj[key])
            except KeyError, TypeError, ValueError:
                continue
            aware = value if value.tzinfo else value.replace(tzinfo=UTC)
            if key == "published":
                aware = cls.visit_time(aware)
            if aware != value or value.tzinfo is None:
                times[key] = aware.isoformat()
        return {**obj, **times} if times else obj

    @override
    @classmethod
    def update_by_ap_object(
        cls,
        owner: APIdentity,
        item: Item,
        obj: dict[str, Any],
        post: Post,
        crosspost: bool | None = False,
    ) -> "Checkin | None":
        place, related = cls.place_from_ap_object(item, obj)
        if place is None:
            logger.warning(f"check-in {obj.get('id')} has no place")
            return None
        obj = cls._clamp_published(obj)
        checkin = super().update_by_ap_object(owner, place, obj, post, crosspost)
        # as for a note: only from a post whose update was applied
        if checkin and checkin.latest_post_id == post.pk:
            Attachment.sync_from_post(checkin, post)
            related_id = related.pk if related else None
            source = cls._source_in_post(owner, related, post)
            source_id = source.pk if source else None
            # the visit told by an older post of the source is a past one
            past = source is not None and source.latest_post_id != post.pk
            if source is not None and not past:
                cls.demote_current(source.pk, keep=checkin, told_by_post_id=post.pk)
            linked = (related_id, source_id, past)
            if (
                checkin.related_item_id,
                checkin.source_id,
                checkin.past_visit,
            ) != linked:
                cls.objects.filter(pk=checkin.pk).update(
                    related_item_id=related_id, source_id=source_id, past_visit=past
                )
                checkin.related_item_id = related_id
                checkin.source_id = source_id
                checkin.past_visit = past
                checkin.__dict__.pop("source_piece", None)
                # the save indexed the check-in before it was linked
                checkin.update_index()
        return checkin

    @classmethod
    def demote_current(
        cls,
        source_id: int,
        keep: "Checkin | None" = None,
        told_by_post_id: int | None = None,
    ) -> None:
        """Make the current visit of a source, other than ``keep``, a past one
        before another visit becomes the current one. The post
        ``told_by_post_id`` tells about the new visit, so the past one is
        unlinked from it."""
        qs = cls.objects.filter(source_id=source_id, past_visit=False)
        if keep is not None and keep.pk:
            qs = qs.exclude(pk=keep.pk)
        for checkin in qs:
            cls.objects.filter(pk=checkin.pk).update(past_visit=True)
            checkin.past_visit = True
            if told_by_post_id and told_by_post_id in checkin.all_post_ids:
                PiecePost.objects.filter(
                    piece=checkin, post_id=told_by_post_id
                ).delete()
                checkin._invalidate_post_caches()
            checkin.update_index()

    def settle_import(self) -> None:
        """Before an imported visit of a mark or review is saved: a wish has
        no current visit, and of two current visits the later one stays."""
        source = self.source_piece
        if source is None or self.past_visit:
            return
        if isinstance(source, ShelfMember) and source.shelf_type == ShelfType.WISHLIST:
            self.past_visit = True
            return
        other = Checkin.objects.filter(source_id=source.pk, past_visit=False)
        if self.pk:
            other = other.exclude(pk=self.pk)
        current = other.first()
        if current is None:
            return
        if current.created_time > self.created_time:
            self.past_visit = True
        elif self.told_by(source):
            # the latest post of the source tells about this visit next
            Checkin.demote_current(
                source.pk, keep=self, told_by_post_id=source.latest_post_id
            )
            source.__dict__.pop("embedded_checkin", None)
        else:
            # no post tells about this visit, so nothing renders the latest
            # post of the source again: take the past visit out of it
            post_id = source.latest_post_id
            if post_id and Takahe.remove_from_post(
                post_id, current.absolute_url, PLACE_PHRASE_CLASS
            ):
                JournalIndex.instance().replace_posts(Takahe.get_posts([post_id]))
            Checkin.demote_current(source.pk, keep=self, told_by_post_id=post_id)
            source.__dict__.pop("embedded_checkin", None)

    @classmethod
    def forget_untold(cls, post: Post) -> None:
        """For a remote post of a mark or review that tells of no visit: the
        visit it told of is gone, and an older visit is a past one."""
        for checkin in cls.objects.filter(
            local=False, past_visit=False, source__post_relations__post_id=post.pk
        ).distinct():
            source = checkin.source_piece
            if checkin.latest_post_id == post.pk:
                checkin.delete()
            elif source and source.latest_post_id == post.pk:
                cls.objects.filter(pk=checkin.pk).update(past_visit=True)
                checkin.past_visit = True
                checkin.update_index()

    @staticmethod
    def _source_in_post(
        owner: APIdentity, item: Item | None, post: Post
    ) -> Piece | None:
        """The mark or review on ``item`` that a post of ``owner`` tells about
        together with a visit."""
        from .review import Review  # review.py imports this module

        if item is None:
            return None
        pieces = Piece.objects.filter(post_relations__post_id=post.pk).instance_of(
            ShelfMember, Review
        )
        return next(
            (
                p
                for p in pieces
                if getattr(p, "owner_id", None) == owner.pk
                and getattr(p, "item_id", None) == item.pk
            ),
            None,
        )

    def get_crosspost_postfix(self) -> str:
        tags = render_post_with_macro(
            self.owner.user.preference.mastodon_append_tag, self.item
        )
        return "\n" + tags if tags else ""

    @staticmethod
    def get_crosspost_template() -> str:
        return _("checked in at {item}")

    def to_post_params(self) -> dict[str, Any]:
        item_link = f"{settings.SITE_INFO['site_url']}/~neodb~{self.item.url}"
        action = self.get_crosspost_template().format(
            item=f'<a href="{item_link}">{escape(self.item.display_title)}</a>'
        )
        spoiler_text, txt = render_spoiler_text(self.content, self.item)
        params: dict[str, Any] = {
            "prepend_content": action + "<br>",
            "content": f"{txt}\n{self.get_crosspost_postfix()}",
            "summary": spoiler_text,
            "sensitive": bool(spoiler_text),
        }
        attachments = self._build_post_attachments()
        if attachments is not None:
            params["attachments"] = attachments
        return params

    def to_crosspost_params(self) -> dict[str, Any]:
        spoiler_text, txt = render_spoiler_text(self.content, self.item)
        txt = "\n" + txt if txt else ""
        action = self.get_crosspost_template().format(item="##obj##")
        params: dict[str, Any] = {
            "content": f"{action}\n##obj_link_if_plain##{txt}{self.get_crosspost_postfix()}",
            "spoiler_text": spoiler_text,
            "sensitive": bool(spoiler_text),
            "obj": self.item,
        }
        if self.latest_post:
            attachments = [
                (atta.file_display_name, atta.file, atta.mimetype)
                for atta in self.latest_post.attachments.all()
            ]
            if attachments:
                params["attachments"] = attachments
        return params

    def to_indexable_doc(self) -> dict[str, Any]:
        if self.in_source_doc:
            return {}
        items = [self.item]
        if self.related_item:
            items.append(self.related_item)
        return {
            "item_id": [i.pk for i in items],
            "item_class": [i.__class__.__name__ for i in items],
            "item_title": [t for i in items for t in i.to_indexable_titles()],
            "content": [self.content],
        }

    def mark_been_there(self, announce: bool = True) -> None:
        """Put the place on the complete shelf at the first check-in there.

        The check-in post tells about the visit, so the mark gets no post of
        its own. A mark on another shelf than wishlist is left alone. Without
        ``announce``, as for an import, the mark also writes no ATProto record
        and sends no webhook (Mark.update).

        The mark takes the more private of the wish and the check-in, with its
        comment and rating: a wish is never widened, and a private visit never
        shows. The mark names the check-in, which narrows it again when it
        becomes more private (narrow_made_mark).
        """
        from .mark import Mark  # mark.py imports this module

        others = Checkin.objects.filter(owner=self.owner, item=self.item).exclude(
            pk=self.pk
        )
        if others.exists():
            return
        mark = Mark(self.owner, self.item)
        if mark.shelf_type not in (None, ShelfType.WISHLIST):
            return
        member = mark.shelfmember
        # with no mark, a comment or rating of the place may still exist
        kept = (
            [mark.visibility]
            if member
            else [p.visibility for p in (mark.comment, mark.rating) if p]
        )
        mark.update(
            ShelfType.COMPLETE,
            comment_text=mark.comment_text,
            rating_grade=mark.rating_grade,
            visibility=max([self.visibility, *kept]),
            metadata={
                **(member.metadata if member else {}),
                MADE_BY_CHECKIN_KEY: self.uuid,
            },
            created_time=self.created_time,
            publish=False,
            announce=announce,
        )

    def narrow_made_mark(self) -> None:
        """Narrow the mark of the place that this check-in made, while that
        mark has no post of its own, so that it is never wider than the
        visit. A wider check-in leaves the mark."""
        from .mark import Mark  # mark.py imports this module

        if not self.local or self.visibility == VisibilityType.Public:
            return
        member = ShelfMember.objects.filter(
            owner_id=self.owner_id, item_id=self.item_id
        ).first()
        if (
            member is None
            or member.metadata.get(MADE_BY_CHECKIN_KEY) != self.uuid
            or member.visibility >= self.visibility
            or member.latest_post_id
        ):
            return
        mark = Mark(self.owner, self.item)
        with transaction.atomic():
            mark.update(
                member.shelf_type,
                comment_text=mark.comment_text,
                rating_grade=mark.rating_grade,
                visibility=self.visibility,
                publish=False,
            )

    def claim_made_mark(self, refs: set[str]) -> None:
        """After an import: name this check-in in the mark of its place, if
        the archive named the check-in that made it by one of ``refs``."""
        member = ShelfMember.objects.filter(
            owner_id=self.owner_id, item_id=self.item_id
        ).first()
        if member is None:
            return
        made_by = member.metadata.get(MADE_BY_CHECKIN_KEY)
        if made_by == self.uuid or made_by not in refs:
            return
        member.metadata = {**member.metadata, MADE_BY_CHECKIN_KEY: self.uuid}
        ShelfMember.objects.filter(pk=member.pk).update(metadata=member.metadata)
        self.narrow_made_mark()

    @staticmethod
    def visit_time(created_time: datetime | None) -> datetime:
        """A visit time no later than now."""
        now = timezone.now()
        return created_time if created_time and created_time < now else now

    @classmethod
    def check_in(
        cls,
        owner: APIdentity,
        place: Item,
        content: str = "",
        visibility: int = 0,
        created_time: datetime | None = None,
        related_item: Item | None = None,
        attachments: list[Attachment] | None = None,
        share_to_mastodon: bool = False,
        language: str | None = None,
        application_id: int | None = None,
    ) -> "Checkin":
        """Create a check-in of a local owner, with its one post."""
        if not isinstance(place, Place):
            raise ValueError(_("Only a place can have check-ins."))
        with transaction.atomic():
            checkin = cls(
                owner=owner,
                item=place,
                content=content,
                visibility=visibility,
                created_time=cls.visit_time(created_time),
                related_item=related_item,
            )
            # posted by the last save, when the photos and the mark are in
            checkin.save(post_when_save=False, index_when_save=False)
            if attachments:
                checkin.attachment_records.set(attachments[:MAX_CHECKIN_PHOTOS])
            checkin.mark_been_there()
            checkin.crosspost_when_save = share_to_mastodon
            checkin.language_when_save = language
            checkin.application_id_when_save = application_id
            checkin.save(created=True)
        return checkin

    def edit(
        self,
        content: str,
        visibility: int,
        created_time: datetime | None = None,
        related_item: Item | None = None,
        attachments: list[Attachment] | None = None,
        share_to_mastodon: bool = False,
        language: str | None = None,
    ) -> None:
        """Change a check-in of a local owner, and its post.

        ``attachments`` None keeps the photos.
        """
        if self.source_id:
            raise ValueError(_("Change this place in its mark or review."))
        with transaction.atomic():
            self.content = content
            self.visibility = visibility
            if created_time:
                self.created_time = self.visit_time(created_time)
            self.related_item = related_item
            if attachments is not None:
                self.attachment_records.set(attachments[:MAX_CHECKIN_PHOTOS])
            self.crosspost_when_save = share_to_mastodon
            self.language_when_save = language
            self.save()

    @classmethod
    def current_for(cls, source: Piece) -> "Checkin | None":
        """The visit of the current finish of a mark, or of a review."""
        return (
            cls.objects.filter(source_id=source.pk, past_visit=False)
            .order_by("-pk")
            .first()
        )

    @classmethod
    def attach_shown(
        cls, sources: Iterable[Piece], viewer: "User | AnonymousUser | None"
    ) -> None:
        """Find the current visit of each mark or review that ``viewer`` may
        see, for ``shown_for``. Without a viewer, only a visit with the
        visibility of its source. A webhook gives the owner as the viewer
        (prepare_owner_view), so the apps of the owner also get a private
        place."""
        sources = [s for s in sources if s is not None and s.pk]
        found: dict[int, Checkin] = {}
        if sources:
            qs = cls.objects.filter(
                source_id__in=[s.pk for s in sources], past_visit=False
            )
            if viewer is not None:
                # it takes an anonymous viewer as well
                qs = qs.filter(q_piece_visible_to_user(viewer))  # pyrefly: ignore[bad-argument-type]
            for c in qs.prefetch_related("item").order_by("source_id", "-pk"):
                if c.source_id:
                    found.setdefault(c.source_id, c)
        for s in sources:
            c = found.get(s.pk)
            if c and viewer is None and c.visibility != s.visibility:
                c = None
            setattr(s, SHOWN_CHECKIN_ATTR, c)

    @classmethod
    def shown_for(
        cls, source: Piece | None, viewer: "User | AnonymousUser | None"
    ) -> "Checkin | None":
        """The current visit of a mark or review, if ``viewer`` may see it."""
        if source is None or not source.pk:
            return None
        if not hasattr(source, SHOWN_CHECKIN_ATTR):
            cls.attach_shown([source], viewer)
        return getattr(source, SHOWN_CHECKIN_ATTR)

    @classmethod
    def _settle_past_visits(cls, source: Piece, new_visit: bool) -> "Checkin | None":
        """Make the visits of ``source`` past ones, except its current visit
        unless ``new_visit``, and make any past visit wider than ``source`` as
        narrow as it. Returns the current visit, read with one query."""
        linked = list(cls.objects.filter(source_id=source.pk).order_by("-pk"))
        current = None
        if not new_visit:
            current = next((c for c in linked if not c.past_visit), None)
        demoted = [c for c in linked if not c.past_visit and c is not current]
        narrowed = [
            c for c in linked if c is not current and c.visibility < source.visibility
        ]
        if demoted:
            cls.objects.filter(pk__in=[c.pk for c in demoted]).update(past_visit=True)
            for c in demoted:
                c.past_visit = True
        if narrowed:
            # as reset_journal_visibility_for_user: never wider than its source
            cls.objects.filter(pk__in=[c.pk for c in narrowed]).update(
                visibility=source.visibility
            )
            for c in narrowed:
                c.visibility = source.visibility
                c.narrow_made_mark()
        for c in {c.pk: c for c in demoted + narrowed}.values():
            c.__dict__["source_piece"] = source
            c.update_index()
        return current

    @classmethod
    def update_for_source(
        cls,
        source: "ShelfMember | Review",
        place: PlaceChange,
        place_private: bool | None,
        last_visibility: int | None,
        new_visit: bool = False,
        rerendered: set[int] | None = None,
    ) -> "Checkin | None":
        """Apply the "Where" of a mark or review, before its post is synced.

        ``place`` UNCHANGED keeps the current visit and None removes it.
        ``new_visit`` starts one more finish: the visits so far become past
        visits, which stay as they are, but never wider than the source.
        ``place_private`` True or False is stored as the choice of the owner;
        None keeps the choice made before. ``rerendered`` holds the post that
        the coming sync renders again.

        The ``embedded_checkin`` of ``source`` is set to the result, for the
        sync that follows.
        """
        source.__dict__.pop("embedded_checkin", None)
        current = cls._apply_where(
            source, place, place_private, last_visibility, new_visit, rerendered
        )
        source.__dict__["embedded_checkin"] = (
            current if current is not None and current.told_by(source) else None
        )
        return current

    @classmethod
    def _apply_where(
        cls,
        source: "ShelfMember | Review",
        place: PlaceChange,
        place_private: bool | None,
        last_visibility: int | None,
        new_visit: bool,
        rerendered: set[int] | None,
    ) -> "Checkin | None":
        if isinstance(source.item, Place):
            # a mark of a place is not at another place, so it has no visits
            return None
        if (
            place is not UNCHANGED
            and place is not None
            and not isinstance(place, Place)
        ):
            raise ValueError(_("Only a place can have check-ins."))
        current = cls._settle_past_visits(source, new_visit)
        if new_visit and place is UNCHANGED:
            return None
        if place is UNCHANGED:
            if current is None or current.place is None:
                return current
            place = current.place
        if place is None:
            if current is not None:
                current.remove_from_posts(rerendered)
                current.delete()
            return None
        assert isinstance(place, Place)
        # only an explicit choice is stored; without one the visit keeps its own
        chosen = {} if place_private is None else {PLACE_PRIVATE_KEY: place_private}
        if place_private is None:
            place_private = current is not None and current.place_private_for(
                last_visibility
            )
        visibility = VisibilityType.Private if place_private else source.visibility
        embedded = visibility == source.visibility
        if current is None:
            checkin = cls(
                owner=source.owner,
                item=place,
                source=source,
                visibility=visibility,
                created_time=source.created_time,
                related_item=source.item,
                metadata=chosen,
            )
            checkin.__dict__["source_piece"] = source
            try:
                with transaction.atomic():
                    checkin.save(post_when_save=False, index_when_save=False)
            except IntegrityError:
                # a concurrent save of the source, as a double submit of a
                # review, made the current visit first: change that one
                current = cls.current_for(source)
                if current is None:
                    raise
            else:
                checkin.mark_been_there()
                if embedded:
                    checkin.sync_to_webhooks("create")
                else:
                    checkin.save(created=True)
                return checkin
        current.__dict__["source_piece"] = source
        moved = current.item_id != place.pk
        if moved or not embedded:
            current.remove_from_posts(rerendered)
        if embedded:
            current.delete_own_posts()
        current.item = place
        current.visibility = visibility
        current.created_time = source.created_time
        current.related_item = source.item
        current.metadata = {**current.metadata, **chosen}
        if embedded:
            current.save(post_when_save=False, index_when_save=False)
            current.sync_to_webhooks("update")
        else:
            current.save()
        if moved:
            current.mark_been_there()
        return current
