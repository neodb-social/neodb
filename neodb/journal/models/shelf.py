import logging
from collections.abc import Iterable
from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import connection, models
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import gettext_lazy as _
from polymorphic.models import ContentType, PolymorphicManager

from catalog.models import Item, ItemCategory, item_categories
from common.models import jsondata
from journal.search import JournalIndex
from takahe.utils import Takahe
from users.models import APIdentity

from .atproto import (
    MARK_NSID,
    AtprotoRecord,
    build_fediverse_uri,
    build_rating,
    build_subject,
    format_datetime,
)
from .common import Piece, q_item_in_category
from .itemlist import List, ListMember
from .renderers import render_post_with_macro, render_rating, render_spoiler_text

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .checkin import Checkin
    from .comment import Comment
    from .mark import Mark
    from .rating import Rating


class ShelfType(models.TextChoices):
    WISHLIST = "wishlist", _("WISHLIST")
    PROGRESS = "progress", _("PROGRESS")
    COMPLETE = "complete", _("COMPLETE")
    DROPPED = "dropped", _("DROPPED")


_REVIEWED = "reviewed"

_SHELF_LABELS = [
    [
        ItemCategory.Book,
        ShelfType.WISHLIST,
        _("Books to read"),  # shelf label
        _("want to read"),  # action label
        _("wants to read {item}"),  # feed
        _("to read"),  # status label
    ],
    [
        ItemCategory.Book,
        ShelfType.PROGRESS,
        _("Books reading"),
        _("start reading"),
        _("started reading {item}"),
        _("reading"),
    ],
    [
        ItemCategory.Book,
        ShelfType.COMPLETE,
        _("Books completed"),
        _("finish reading"),
        _("finished reading {item}"),
        _("read"),
    ],
    [
        ItemCategory.Book,
        ShelfType.DROPPED,
        _("Books dropped"),
        _("stop reading"),
        _("stopped reading {item}"),
        _("stopped reading"),
    ],
    [
        ItemCategory.Book,
        _REVIEWED,
        _("Books reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.Movie,
        ShelfType.WISHLIST,
        _("Movies to watch"),
        _("want to watch"),
        _("wants to watch {item}"),
        _("to watch"),
    ],
    [
        ItemCategory.Movie,
        ShelfType.PROGRESS,
        _("Movies watching"),
        _("start watching"),
        _("started watching {item}"),
        _("watching"),
    ],
    [
        ItemCategory.Movie,
        ShelfType.COMPLETE,
        _("Movies watched"),
        _("finish watching"),
        _("finished watching {item}"),
        _("watched"),
    ],
    [
        ItemCategory.Movie,
        ShelfType.DROPPED,
        _("Movies dropped"),
        _("stop watching"),
        _("stopped watching {item}"),
        _("stopped watching"),
    ],
    [
        ItemCategory.Movie,
        _REVIEWED,
        _("Movies reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.TV,
        ShelfType.WISHLIST,
        _("TV shows to watch"),
        _("want to watch"),
        _("wants to watch {item}"),
        _("to watch"),
    ],
    [
        ItemCategory.TV,
        ShelfType.PROGRESS,
        _("TV shows watching"),
        _("start watching"),
        _("started watching {item}"),
        _("watching"),
    ],
    [
        ItemCategory.TV,
        ShelfType.COMPLETE,
        _("TV shows watched"),
        _("finish watching"),
        _("finished watching {item}"),
        _("watched"),
    ],
    [
        ItemCategory.TV,
        ShelfType.DROPPED,
        _("TV shows dropped"),
        _("stop watching"),
        _("stopped watching {item}"),
        _("stopped watching"),
    ],
    [
        ItemCategory.TV,
        _REVIEWED,
        _("TV shows reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.Music,
        ShelfType.WISHLIST,
        _("Albums to listen"),
        _("want to listen"),
        _("wants to listen {item}"),
        _("to listen"),
    ],
    [
        ItemCategory.Music,
        ShelfType.PROGRESS,
        _("Albums listening"),
        _("start listening"),
        _("started listening {item}"),
        _("listening"),
    ],
    [
        ItemCategory.Music,
        ShelfType.COMPLETE,
        _("Albums listened"),
        _("finish listening"),
        _("finished listening {item}"),
        _("listened"),
    ],
    [
        ItemCategory.Music,
        ShelfType.DROPPED,
        _("Albums dropped"),
        _("stop listening"),
        _("stopped listening {item}"),
        _("stopped listening"),
    ],
    [
        ItemCategory.Music,
        _REVIEWED,
        _("Albums reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.Game,
        ShelfType.WISHLIST,
        _("Games to play"),
        _("want to play"),
        _("wants to play {item}"),
        _("to play"),
    ],
    [
        ItemCategory.Game,
        ShelfType.PROGRESS,
        _("Games playing"),
        _("start playing"),
        _("started playing {item}"),
        _("playing"),
    ],
    [
        ItemCategory.Game,
        ShelfType.COMPLETE,
        _("Games played"),
        _("finish playing"),
        _("finished playing {item}"),
        _("played"),
    ],
    [
        ItemCategory.Game,
        ShelfType.DROPPED,
        _("Games dropped"),
        _("stop playing"),
        _("stopped playing {item}"),
        _("stopped playing"),
    ],
    [
        ItemCategory.Game,
        _REVIEWED,
        _("Games reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.Podcast,
        ShelfType.WISHLIST,
        _("Podcasts to listen"),
        _("want to listen"),
        _("wants to listen {item}"),
        _("to listen"),
    ],
    [
        ItemCategory.Podcast,
        ShelfType.PROGRESS,
        _("Podcasts listening"),
        _("start listening"),
        _("started listening {item}"),
        _("listening"),
    ],
    [
        ItemCategory.Podcast,
        ShelfType.COMPLETE,
        _("Podcasts listened"),
        _("finish listening"),
        _("finished listening {item}"),
        _("listened"),
    ],
    [
        ItemCategory.Podcast,
        ShelfType.DROPPED,
        _("Podcasts dropped"),
        _("stop listening"),
        _("stopped listening {item}"),
        _("stopped listening"),
    ],
    [
        ItemCategory.Podcast,
        _REVIEWED,
        _("Podcasts reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.Performance,
        ShelfType.WISHLIST,
        _("Performances to see"),
        _("want to see"),
        _("wants to see {item}"),
        _("to see"),
    ],
    # disable progress shelf for Performance
    [ItemCategory.Performance, ShelfType.PROGRESS, "", "", "", ""],
    [
        ItemCategory.Performance,
        ShelfType.COMPLETE,
        _("Performances saw"),
        _("finish seeing"),
        _("finished seeing {item}"),
        _("seen"),
    ],
    [
        ItemCategory.Performance,
        ShelfType.DROPPED,
        _("Performances dropped"),
        _("stop seeing"),
        _("stopped seeing {item}"),
        _("stopped seeing"),
    ],
    [
        ItemCategory.Performance,
        _REVIEWED,
        _("Performances reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.Place,
        ShelfType.WISHLIST,
        _("Places to go"),
        _("want to go"),
        _("wants to go to {item}"),
        _("to go"),
    ],
    # a place has no progress, and is not dropped
    [ItemCategory.Place, ShelfType.PROGRESS, "", "", "", ""],
    [
        ItemCategory.Place,
        ShelfType.COMPLETE,
        _("Places been to"),
        _("been there"),
        _("has been to {item}"),
        _("been there"),
    ],
    [ItemCategory.Place, ShelfType.DROPPED, "", "", "", ""],
    [
        ItemCategory.Place,
        _REVIEWED,
        _("Places reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.Exhibition,
        ShelfType.WISHLIST,
        _("Exhibitions to see"),
        _("want to see"),
        _("wants to see {item}"),
        _("to see"),
    ],
    # an exhibition, like a place, has no progress and is not dropped
    [ItemCategory.Exhibition, ShelfType.PROGRESS, "", "", "", ""],
    [
        ItemCategory.Exhibition,
        ShelfType.COMPLETE,
        _("Exhibitions seen"),
        _("seen"),
        _("saw {item}"),
        _("seen"),
    ],
    [ItemCategory.Exhibition, ShelfType.DROPPED, "", "", "", ""],
    [
        ItemCategory.Exhibition,
        _REVIEWED,
        _("Exhibitions reviewed"),
        _("review"),
        _("wrote a review of {item}"),
        "",
    ],
    [
        ItemCategory.People,
        ShelfType.PROGRESS,
        _("People following"),
        _("follow"),
        _("started following {item}"),
        _("following"),
    ],
]
# grammatically problematic, for translation only


_REFUSE_DISABLED_SHELVES = frozenset({ItemCategory.Place, ItemCategory.Exhibition})


class ShelfMemberManager(PolymorphicManager):
    def get_queryset(self):
        from .comment import Comment
        from .rating import Rating

        rating_subquery = Rating.objects.filter(
            owner_id=models.OuterRef("owner_id"), item_id=models.OuterRef("item_id")
        ).values("grade")[:1]
        comment_subquery = Comment.objects.filter(
            owner_id=models.OuterRef("owner_id"), item_id=models.OuterRef("item_id")
        ).values("text")[:1]
        return (
            super()
            .get_queryset()
            .annotate(
                _rating_grade=models.Subquery(rating_subquery),
                _comment_text=models.Subquery(comment_subquery),
                _shelf_type=models.F("parent__shelf_type"),
            )
        )


class ShelfMember(ListMember):
    # NB deliberately not index_when_save: save() runs mid-flow in
    # Mark.update before siblings and the timeline post exist, and an
    # early doc build would cache sibling_comment/sibling_rating as None
    # on the very instance to_post_params renders the post from.
    # Indexing happens via explicit update_index() calls after the flow
    # settles, and via the hooks on Comment, Rating and Tag.
    if TYPE_CHECKING:
        parent: models.ForeignKey["Shelf", "Shelf"]
        owner_id: int
        item_id: int
        _tags: list[str]
        _comment_text: str | None
        _rating_grade: int | None
        current_progress: "ShelfMemberProgress"

    webhook_event = "mark"

    parent = models.ForeignKey(
        "Shelf", related_name="members", on_delete=models.CASCADE
    )

    objects = ShelfMemberManager()

    class Meta:
        unique_together = [["owner", "item"]]
        indexes = [
            models.Index(fields=["parent_id", "visibility", "created_time"]),
            models.Index(fields=["edited_time"], name="shelfmember_edited_time_idx"),
        ]

    @property
    def ap_object(self):
        return {
            "id": self.absolute_url,
            "type": "Status",
            "status": self.parent.shelf_type,
            "published": self.created_time.isoformat(),
            "updated": self.edited_time.isoformat(),
            "attributedTo": self.owner.actor_uri,
            "withRegardTo": self.item.absolute_url,
            "href": self.absolute_url,
        }

    @classmethod
    def update_by_ap_object(
        cls, owner: APIdentity, item: Item, obj: dict, post, crosspost=None
    ):
        if post.local:  # ignore local user updating their post via Mastodon API
            return
        if not ShelfManager.accepts_shelf(obj.get("status", ""), item.category):
            logger.warning(f"ignored {obj.get('status')} status of {item} from {owner}")
            return
        p = cls.objects.filter(owner=owner, item=item).first()
        updated = obj.get("updated") or obj["published"]
        if p and p.edited_time >= datetime.fromisoformat(updated):
            # incoming ap object is not newer than what we have; still
            # link the post in case it replaces a pruned one
            p.relink_post_id(post.id)
            return p
        shelf = owner.shelf_manager.get_shelf(obj["status"])
        if not shelf:
            logger.warning(f"unable to locate shelf for {owner}, {obj}")
            return
        d = {
            "parent": shelf,
            "position": 0,
            "local": False,
            "visibility": Takahe.visibility_t2n(post.visibility),
            "created_time": datetime.fromisoformat(obj["published"]),
            "edited_time": datetime.fromisoformat(updated),
        }
        p, _ = cls.objects.update_or_create(owner=owner, item=item, defaults=d)
        p.link_post_id(post.id)
        # edited_time is auto_now; keep the remote version time
        cls.objects.filter(pk=p.pk).update(edited_time=d["edited_time"])
        p.edited_time = d["edited_time"]
        return p

    def get_crosspost_postfix(self):
        tags = render_post_with_macro(
            self.owner.user.preference.mastodon_append_tag, self.item
        )
        return "\n" + tags if tags else ""

    def get_crosspost_template(self):
        return _(ShelfManager.get_action_template(self.shelf_type, self.item.category))

    def to_crosspost_params(self):
        action = self.get_crosspost_template().format(item="##obj##")
        if self.sibling_comment:
            spoiler, txt = render_spoiler_text(self.sibling_comment.text, self.item)
        else:
            spoiler, txt = None, ""
        rating = self.sibling_rating.grade if self.sibling_rating else ""
        txt = "\n" + txt if txt else ""
        content = f"{action} ##rating## \n##obj_link_if_plain##{txt}{self.get_crosspost_postfix()}"
        params = {
            "content": content,
            "spoiler_text": spoiler,
            "obj": self.item,
            "rating": rating,
        }
        return params

    def to_post_params(self):
        item_link = f"{settings.SITE_INFO['site_url']}/~neodb~{self.item.url}"
        action = self.get_crosspost_template().format(
            item=f'<a href="{item_link}">{escape(self.item.display_title)}</a>'
        )
        if self.sibling_comment:
            spoiler, txt = render_spoiler_text(self.sibling_comment.text, self.item)
        else:
            spoiler, txt = None, ""
        postfix = self.get_crosspost_postfix()
        # add @user.mastodon.handle so that user can see it on Mastodon ?
        # if self.visibility and self.owner.user.mastodon:
        #     postfix += f" @{self.owner.user.mastodon.handle}"
        content = f"{render_rating(self.sibling_rating.grade) if self.sibling_rating else ''} \n{txt}\n{postfix}"
        checkin = self.embedded_checkin
        if checkin:
            action += checkin.place_phrase
        return {
            "prepend_content": action,
            "content": content,
            "summary": spoiler,
            "sensitive": spoiler is not None,
        }

    def atproto_collections(self) -> set[str]:
        return {MARK_NSID}

    def to_atproto_records(self) -> list[AtprotoRecord]:
        record: dict[str, Any] = {
            "$type": MARK_NSID,
            "subject": build_subject(self.item),
            "status": str(self.shelf_type),
            "createdAt": format_datetime(self.created_time),
        }
        # comment_text/rating_grade use the manager's subquery annotations
        # when present, avoiding extra queries per record build
        comment = self.comment_text
        if comment:
            record["comment"] = comment
        # PDS records are world-readable; never include private tags
        tags = self.owner.tag_manager.get_item_tags(self.item, public_only=True)
        if tags:
            record["tags"] = tags
        rating = build_rating(self.rating_grade)
        if rating:
            record["rating"] = rating
        fediverse_uri = build_fediverse_uri(self)
        if fediverse_uri:
            record["fediverseUri"] = fediverse_uri
        return [(MARK_NSID, record)]

    def get_ap_data(self):
        data = super().get_ap_data()
        if self.sibling_comment:
            data["object"]["relatedWith"].append(self.sibling_comment.ap_object)
        if self.sibling_rating:
            data["object"]["relatedWith"].append(self.sibling_rating.ap_object)
        checkin = self.embedded_checkin
        if checkin:
            checkin.embed_in(data)
        return data

    def sync_to_timeline(self, update_mode: int = 0):
        post = super().sync_to_timeline(update_mode)
        if post and self.sibling_comment:
            self.sibling_comment.link_post_id(post.id)
        checkin = self.embedded_checkin if post else None
        if post and checkin:
            checkin.link_post_id(post.id)
        return post

    @property
    def embedded_checkin(self) -> "Checkin | None":
        """The visit that the post of this mark tells about: the latest one
        with the same visibility, never for a wish."""
        from .checkin import Checkin  # checkin.py imports this module

        if self.shelf_type == ShelfType.WISHLIST:
            return None
        checkin = Checkin.current_for(self)
        if checkin and checkin.visibility == self.visibility and checkin.place:
            return checkin
        return None

    def to_indexable_doc(self) -> dict[str, Any]:
        from .tag import Tag

        ids = [self.pk]
        classes = [self.__class__.__name__]
        content = []
        rating = 0
        if self.sibling_rating:
            # ids.append(self.sibling_rating.pk)
            classes.append("Rating")
            rating = self.sibling_rating.grade
        if self.sibling_comment:
            # ids.append(self.sibling_comment.pk)
            classes.append("Comment")
            content = [self.sibling_comment.text]
        items = [self.item]
        checkin = self.embedded_checkin
        if checkin:
            classes.append("Checkin")
            items.append(checkin.item)
        return {
            "piece_id": ids,
            "piece_class": classes,
            "item_id": [i.id for i in items],
            "item_class": [i.__class__.__name__ for i in items],
            "item_title": [t for i in items for t in i.to_indexable_titles()],
            "shelf_type": self.shelf_type,
            "rating": rating,
            "tag": [Tag.deep_cleanup_title(t, replacement="_") for t in self.tags],
            "content": content,
        }

    def save(self, *args, **kwargs):
        try:
            del self._shelf_type  # type:ignore
            del self._rating_grade  # type:ignore
            del self._comment_text  # type:ignore
        except AttributeError:
            pass
        return super().save(*args, **kwargs)

    def update_index(self):
        # always rebuild from db truth: an instance held across a longer
        # flow (e.g. Mark.update) may have resolved and cached siblings
        # before they were saved
        for attr in ("sibling_comment", "sibling_rating", "mark", "_tags"):
            self.__dict__.pop(attr, None)
        super().update_index()

    @cached_property
    def sibling_comment(self) -> "Comment | None":
        from .comment import Comment

        return Comment.objects.filter(owner=self.owner, item=self.item).first()

    @cached_property
    def sibling_rating(self) -> "Rating | None":
        from .rating import Rating

        return Rating.objects.filter(owner=self.owner, item=self.item).first()

    def private_siblings(self) -> list[Piece]:
        from .checkin import Checkin  # checkin.py imports this module

        siblings: list[Piece] = [
            p for p in (self.sibling_comment, self.sibling_rating) if p
        ]
        return siblings + list(Checkin.objects.filter(source_id=self.pk))

    def prepare_owner_view(self) -> None:
        from .checkin import Checkin  # checkin.py imports this module

        Checkin.attach_shown([self], self.owner.user)

    def delete(self, *args, **kwargs):
        from .checkin import Checkin  # checkin.py imports this module

        # its visits go with it; each takes itself out of any older post
        linked = list(Checkin.objects.filter(source_id=self.pk))
        r = super().delete(*args, **kwargs)
        for checkin in linked:
            checkin.delete()
        return r

    def private_post_ids(self) -> set[int]:
        # earlier statuses of the mark keep their posts in the log
        ids = super().private_post_ids()
        ids.update(
            ShelfLogEntryPost.objects.filter(
                log_entry__owner_id=self.owner_id, log_entry__item_id=self.item_id
            ).values_list("post_id", flat=True)
        )
        return ids

    @cached_property
    def mark(self) -> "Mark":
        from .mark import Mark

        m = Mark(self.owner, self.item)
        m.shelfmember = self
        return m

    @property
    def shelf_label(self) -> str | None:
        return ShelfManager.get_label(self.shelf_type, self.item.category)

    @property
    def shelf_type(self):
        try:
            return getattr(self, "_shelf_type")
        except AttributeError:
            return self.parent.shelf_type

    @property
    def rating_grade(self):
        try:
            return getattr(self, "_rating_grade")
        except AttributeError:
            return self.mark.rating_grade

    @property
    def comment_text(self):
        try:
            return getattr(self, "_comment_text")
        except AttributeError:
            return self.mark.comment_text

    @property
    def tags(self):
        try:
            return getattr(self, "_tags")
        except AttributeError:
            return self.mark.tags

    def ensure_log_entry(self):
        log, _ = ShelfLogEntry.objects.get_or_create(
            owner=self.owner,
            shelf_type=self.shelf_type,
            item=self.item,
            timestamp=self.created_time,
        )
        return log

    def log_and_delete(self):
        ShelfLogEntry.objects.get_or_create(
            owner=self.owner,
            shelf_type=None,
            item=self.item,
            timestamp=timezone.now(),
        )
        self.delete()

    def link_post_id(self, post_id: int):
        if self.local:
            self.ensure_log_entry().link_post_id(post_id)
        return super().link_post_id(post_id)


class ShelfMemberProgress(models.Model):
    if TYPE_CHECKING:
        shelf_member_id: int

    shelf_member = models.OneToOneField(
        ShelfMember,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="current_progress",
    )
    progress_type = models.CharField(
        max_length=50,
        blank=True,
        null=True,
    )
    progress_value = models.CharField(
        max_length=500,
        blank=True,
        null=True,
    )
    created_time = models.DateTimeField(auto_now_add=True)
    edited_time = models.DateTimeField(auto_now=True)

    @property
    def progress_display(self) -> str:
        from .note import Note

        return Note.format_progress(self.progress_type, self.progress_value)

    @property
    def progress_short_display(self) -> str:
        from .note import Note

        return Note.format_progress_short(self.progress_type, self.progress_value)

    def progress_percentage(self, total: int | None = None) -> int | None:
        from .note import Note

        return Note.get_progress_percentage(
            self.progress_type, self.progress_value, total
        )


def attach_reading_progress(members: Iterable[ShelfMember]) -> None:
    """Copy each member's progress onto its item, where the cards read it.

    Pass members fetched with ``select_related("current_progress")``.
    """
    for member in members:
        progress = getattr(member, "current_progress", None)
        if not progress:
            continue
        item = member.item
        item.reading_progress = progress.progress_display  # pyrefly: ignore[missing-attribute]
        item.reading_progress_short = progress.progress_short_display  # pyrefly: ignore[missing-attribute]
        item.reading_progress_percent = progress.progress_percentage(  # pyrefly: ignore[missing-attribute]
            getattr(item, "pages", None)
        )


class Shelf(List[ShelfMember]):
    """
    Shelf
    """

    if TYPE_CHECKING:
        members: models.QuerySet[ShelfMember]

    class Meta:
        unique_together = [["owner", "shelf_type"]]

    MEMBER_CLASS = ShelfMember
    items = models.ManyToManyField(Item, through="ShelfMember", related_name="+")
    shelf_type = models.CharField(
        choices=ShelfType.choices, max_length=100, null=False, blank=False
    )

    def __str__(self):
        return f"Shelf:{self.owner.username}:{self.shelf_type}"

    def to_indexable_doc(self) -> dict[str, Any]:
        return {}

    @property
    def display_title(self) -> str:
        # Stable label for AP `name`. Per-locale labels are rendered in the
        # UI; the wire form uses the canonical English shelf-type word.
        return f"{self.owner.handle} / {self.shelf_type}"

    # ---- ActivityPub: stable per-shelf URL ----------------------------
    #
    # Shelves are not addressable by uuid; the dereferenceable AP URL is
    # ``/users/<handle>/shelf/<shelf_type>``. ``url_path`` is left at the
    # ``Piece`` default so other code that derives URLs from ``uuid``
    # (which Shelf doesn't expose publicly) still works for migrations
    # / admin / etc.

    @property
    def url(self) -> str:
        # Uses ``APIdentity.url`` for consistent local vs remote handle
        # formatting (``/users/alice/`` vs ``/users/@bob@example.org/``)
        # so the resolver in ``shelf_ap.py`` can hand the same handle
        # back to ``APIdentity.get_by_handle``.
        base = self.owner.url.rstrip("/")
        return f"{base}/shelf/{self.shelf_type}"

    # ---- ActivityPub: outbound serialization --------------------------

    def ap_object_extra_fields(self) -> dict[str, Any]:
        return {"shelfType": self.shelf_type}

    def ap_member_queryset(self, viewer: APIdentity | None = None):
        # each mark carries its own visibility while the shelf row stays public
        qs = super().ap_member_queryset(viewer)
        ceiling = self._ap_visibility_ceiling(viewer)
        return qs if ceiling is None else qs.filter(visibility__lte=ceiling)

    def _ap_visibility_ceiling(self, viewer: APIdentity | None) -> int | None:
        # memoized per viewer: both the total and the page of one AP request
        # ask, and the follow lookup is a query
        if viewer is None:
            return 0
        ceilings = self.__dict__.setdefault("_ap_visibility_ceilings", {})
        if viewer.pk not in ceilings:
            if viewer.pk == self.owner_id:
                ceilings[viewer.pk] = None
            elif Takahe.get_is_following(viewer.pk, self.owner_id):
                ceilings[viewer.pk] = 1
            else:
                ceilings[viewer.pk] = 0
        return ceilings[viewer.pk]

    def ap_member_entry(self, member: ListMember) -> dict[str, Any]:
        # ``member`` is always a ``ShelfMember`` here (the list's
        # MEMBER_CLASS), but the signature follows the base class contract.
        assert isinstance(member, ShelfMember)
        entry: dict[str, Any] = {
            "type": "ShelfItem",
            "withRegardTo": member.item.absolute_url,
        }
        # `post` lets a peer chain a single signed GET to ingest the
        # associated Mark + Comment + Rating + Review through the
        # existing _post_fetched flow, without first having to follow
        # the user.
        latest_post = member.latest_post
        if latest_post is not None:
            try:
                # ``object_uri`` (long ``@user@domain`` form) is the
                # canonical AP id. Peers chasing this link land on the
                # right resource in one fetch instead of double-backing
                # on a short→long handle mismatch.
                entry["post"] = latest_post.object_uri
            except Exception:
                pass
        return entry

    @property
    def ap_object(self) -> dict[str, Any]:
        return self.ap_envelope()

    # ---- ActivityPub: inbound -----------------------------------------

    @classmethod
    def params_from_envelope(cls, obj: dict[str, Any]) -> dict[str, Any]:
        # Receiver maps the wire `shelfType` back onto the model column.
        shelf_type = obj.get("shelfType") or ""
        valid = {choice.value for choice in ShelfType}
        if shelf_type not in valid:
            shelf_type = ShelfType.WISHLIST.value
        return {"shelf_type": shelf_type}

    @classmethod
    def existing_for_envelope(cls, owner, obj, post):
        # Shelves have a stable natural key — ``(owner, shelf_type)`` — and
        # are auto-initialized for every local user the first time they
        # mark an item. A re-announcement from the same actor must reuse
        # that row, otherwise the unique constraint trips on insert.
        # Prefer ``remote_id`` match (cross-server post-id changes), then
        # fall back to natural key, then to the post-id link.
        list_id = obj.get("id") if isinstance(obj, dict) else None
        if list_id:
            row = cls.objects.filter(owner=owner, remote_id=list_id).first()
            if row is not None:
                return row
        shelf_type = obj.get("shelfType") if isinstance(obj, dict) else None
        if shelf_type:
            row = cls.objects.filter(owner=owner, shelf_type=shelf_type).first()
            if row is not None:
                return row
        return super().existing_for_envelope(owner, obj, post)

    @classmethod
    def update_by_ap_object(cls, owner, item, obj, post, crosspost=None):
        return cls.update_by_ap_envelope(owner, obj, post)

    @classmethod
    def _sync_members_from_ap(
        cls, shelf: "Shelf", item_objs: list[dict[str, Any]]
    ) -> int:
        """Apply a flat ``orderedItems`` list onto local ``ShelfMember`` rows.

        Mirrors ``Collection._sync_members_from_ap`` but for ShelfMember
        (no ``commentText`` / per-list note column). Entries carrying a
        ``post`` URL document the corresponding mark's Status post so a
        receiver can later signed-GET it through the existing
        ``_post_fetched`` flow to ingest Mark + Comment + Rating + Review;
        that hop is left as a follow-up.
        """
        from django.db import transaction

        from catalog.models import Item
        from catalog.search.utils import enqueue_fetch
        from common.validators import is_valid_url
        from journal.models.itemlist import AP_PAGE_SIZE

        if not isinstance(item_objs, list):
            return 0
        max_total = AP_PAGE_SIZE * 1000
        item_objs = [
            e for e in item_objs if isinstance(e, dict) and e.get("type") == "ShelfItem"
        ][:max_total]
        resolved: list[Item] = []
        pending = 0
        known = Item.get_by_remote_urls(
            url for e in item_objs if isinstance(url := e.get("withRegardTo"), str)
        )
        for entry in item_objs:
            url = entry.get("withRegardTo")
            if not url or not isinstance(url, str):
                continue
            looked_up = known.get(url)
            if looked_up:
                resolved.append(looked_up)
                continue
            pending += 1
            try:
                enqueue_fetch(url, is_refetch=False, user=None)
            except Exception as e:
                logger.warning(f"Failed to enqueue fetch for {url}: {e}")
            # If the entry advertises a `post` URL, validate and (TODO)
            # enqueue Takahe to fetch it so Mark/Comment/Rating are
            # ingested. For now we just SSRF-gate it — peers send it but
            # we don't act on it yet.
            post_url = entry.get("post")
            if post_url and not is_valid_url(post_url):
                logger.warning(f"Shelf inbound: bad post URL {post_url!r}")
        with transaction.atomic():
            cls.objects.select_for_update().filter(pk=shelf.pk).first()
            existing_members = {m.item_id: m for m in shelf.members.all()}
            kept: set[int] = set()
            for pos, it in enumerate(resolved, start=1):
                if it.pk in kept or not ShelfManager.accepts_shelf(
                    shelf.shelf_type, getattr(it, "category", None)
                ):
                    continue
                kept.add(it.pk)
                m = existing_members.get(it.pk)
                if m is None:
                    # The same remote owner may already have a ShelfMember
                    # for this item on a *different* shelf (e.g. they moved
                    # an item from wishlist to complete on the origin
                    # before our resync ran). ShelfMember has a unique
                    # constraint on (owner, item), so move the existing
                    # row instead of inserting a duplicate.
                    cross = ShelfMember.objects.filter(
                        owner=shelf.owner, item=it
                    ).first()
                    if cross is not None:
                        cross.parent = shelf
                        cross.position = pos
                        # Inherit visibility from the parent so a
                        # followers-only shelf doesn't leak its members
                        # publicly.
                        cross.visibility = shelf.visibility
                        cross.save(update_fields=["parent", "position", "visibility"])
                    else:
                        ShelfMember.objects.create(
                            parent=shelf,
                            item=it,
                            owner=shelf.owner,
                            position=pos,
                            local=False,
                            visibility=shelf.visibility,
                        )
                elif m.position != pos or m.visibility != shelf.visibility:
                    m.position = pos
                    m.visibility = shelf.visibility
                    m.save(update_fields=["position", "visibility"])
            stale_ids = [
                m.pk for item_id, m in existing_members.items() if item_id not in kept
            ]
            if stale_ids:
                # queryset delete bypasses Piece.delete(), so clean up the
                # index docs explicitly
                ShelfMember.objects.filter(pk__in=stale_ids).delete()
                JournalIndex.instance().delete_by_piece(stale_ids)
        return pending


class ShelfLogEntry(models.Model):
    if TYPE_CHECKING:
        owner_id: int
        item_id: int
    owner = models.ForeignKey(APIdentity, on_delete=models.PROTECT)
    shelf_type = models.CharField(choices=ShelfType.choices, max_length=100, null=True)
    item = models.ForeignKey(Item, on_delete=models.PROTECT)
    metadata = models.JSONField(default=dict)
    timestamp = models.DateTimeField()  # this may later be changed by user
    created_time = models.DateTimeField(auto_now_add=True)
    edited_time = models.DateTimeField(auto_now=True)
    posts = models.ManyToManyField(
        "takahe.Post", related_name="log_entries", through="ShelfLogEntryPost"
    )
    comment_text = jsondata.TextField(null=True, blank=True)
    rating_grade = jsondata.IntegerField(null=True)
    progress_type = jsondata.CharField(max_length=50, null=True, blank=True)
    progress_value = jsondata.CharField(max_length=500, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "item", "timestamp", "shelf_type"],
                name="unique_shelf_log_entry",
            ),
        ]

    def __str__(self):
        return f"LOG:{self.owner}:{self.shelf_type}:{self.item.uuid}:{self.timestamp}"

    @property
    def action_label(self):
        if self.shelf_type:
            return ShelfManager.get_action_label(self.shelf_type, self.item.category)
        else:
            return _("removed mark")

    @property
    def progress_display(self) -> str:
        from .note import Note

        return Note.format_progress(self.progress_type, self.progress_value)

    def link_post_id(self, post_id: int):
        ShelfLogEntryPost.objects.get_or_create(log_entry=self, post_id=post_id)

    def all_post_ids(self):
        return ShelfLogEntryPost.objects.filter(log_entry=self).values_list(
            "post_id", flat=True
        )


class ShelfLogEntryPost(models.Model):
    log_entry = models.ForeignKey(ShelfLogEntry, on_delete=models.CASCADE)
    post = models.ForeignKey(
        "takahe.Post", db_constraint=False, db_index=True, on_delete=models.DO_NOTHING
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["log_entry", "post"], name="unique_log_entry_post"
            ),
        ]


class ShelfManager:
    """
    ShelfManager

    all shelf operations should go thru this class so that ShelfLogEntry can be properly populated
    ShelfLogEntry can later be modified if user wish to change history
    """

    def __init__(self, owner):
        self.owner = owner
        qs = Shelf.objects.filter(owner=self.owner)
        self.shelf_list = {v.shelf_type: v for v in qs}
        if len(self.shelf_list) < len(ShelfType):
            self.initialize()

    def initialize(self):
        for qt in ShelfType:
            self.shelf_list[qt] = Shelf.objects.get_or_create(
                owner=self.owner, shelf_type=qt
            )[0]

    def locate_item(self, item: Item) -> ShelfMember | None:
        return ShelfMember.objects.filter(item=item, owner=self.owner).first()

    def get_log_for_item(self, item: Item):
        return ShelfLogEntry.objects.filter(owner=self.owner, item=item).order_by(
            "timestamp"
        )

    def get_shelf(self, shelf_type: ShelfType):
        # None for an unrecognized type: shelf_type may come from a
        # federation peer, so a bad value must not raise
        return self.shelf_list.get(shelf_type)

    def get_latest_members(
        self, shelf_type: ShelfType, item_category: ItemCategory | None = None
    ):
        qs = self.shelf_list[shelf_type].members.all().order_by("-created_time", "-id")
        if item_category:
            return qs.filter(q_item_in_category(item_category))
        else:
            return qs

    def get_members(
        self, shelf_type: ShelfType, item_category: ItemCategory | None = None
    ):
        qs = self.shelf_list[shelf_type].members.all()
        if item_category:
            return qs.filter(q_item_in_category(item_category))
        else:
            return qs

    @classmethod
    def get_labels_for_category(cls, item_category: ItemCategory):
        return [(n[1], n[2]) for n in _SHELF_LABELS if n[0] == item_category]

    @classmethod
    def get_actions_for_category(cls, item_category: ItemCategory):
        return [
            (n[1], n[3])
            for n in _SHELF_LABELS
            if n[0] == item_category and n[1] != _REVIEWED
        ]

    @classmethod
    def get_statuses_for_category(cls, item_category: ItemCategory):
        return [
            (n[1], n[5])
            for n in _SHELF_LABELS
            if n[0] == item_category and n[1] != _REVIEWED
        ]

    @classmethod
    def accepts_shelf(
        cls, shelf_type: ShelfType | str, item_category: ItemCategory | None
    ) -> bool:
        """Whether a mark of the category may be put on the shelf.

        A shelf with an empty label above is disabled for its category. Only
        the categories in _REFUSE_DISABLED_SHELVES refuse it: Performance hides
        its progress shelf but keeps accepting it, as shipped clients set it.
        """
        if item_category not in _REFUSE_DISABLED_SHELVES:
            return True
        st = str(shelf_type)
        return any(n[2] for n in _SHELF_LABELS if n[0] == item_category and n[1] == st)

    @classmethod
    def get_label(cls, shelf_type: ShelfType | str, item_category: ItemCategory) -> str:
        st = str(shelf_type)
        sts = [n[2] for n in _SHELF_LABELS if n[0] == item_category and n[1] == st]
        return str(sts[0]) if sts else st

    @classmethod
    def get_action_label(
        cls, shelf_type: ShelfType | str, item_category: ItemCategory
    ) -> str:
        st = str(shelf_type)
        sts = [n[3] for n in _SHELF_LABELS if n[0] == item_category and n[1] == st]
        return str(sts[0]) if sts else st

    @classmethod
    def get_status_label(
        cls, shelf_type: ShelfType | str, item_category: ItemCategory
    ) -> str:
        st = str(shelf_type)
        sts = [n[5] for n in _SHELF_LABELS if n[0] == item_category and n[1] == st]
        return str(sts[0]) if sts else st

    @classmethod
    def get_action_template(
        cls, shelf_type: ShelfType | str, item_category: ItemCategory
    ) -> str:
        st = str(shelf_type)
        sts = [n[4] for n in _SHELF_LABELS if n[0] == item_category and n[1] == st]
        return str(sts[0]) if sts else st

    @staticmethod
    def get_manager_for_user(owner: APIdentity):
        return ShelfManager(owner)

    def get_stats(self, q: models.Q | None = None) -> dict:
        from .review import Review

        if not q:
            q = models.Q(owner=self.owner)
        qs = (
            ShelfMember.objects.filter(q)
            .values("parent__shelf_type", "item__polymorphic_ctype_id")
            .annotate(num=models.Count("item"))
        )
        qs2 = (
            Review.objects.filter(q)
            .values("item__polymorphic_ctype_id")
            .annotate(num=models.Count("item"))
        )
        stats = {
            cat: {t: 0 for t in (ShelfType.values + ["reviewed"])}
            for cat in ItemCategory.values
        }
        for cat, item_classes in item_categories().items():
            ct_ids = [
                ContentType.objects.get_for_model(item_cls).pk
                for item_cls in item_classes
            ]
            for typ in ShelfType.values:
                stats[cat][typ] = sum(
                    [
                        s["num"]
                        for s in qs
                        if s["item__polymorphic_ctype_id"] in ct_ids
                        and s["parent__shelf_type"] == typ
                    ],
                    0,
                )
            stats[cat]["reviewed"] = sum(
                [s["num"] for s in qs2 if s["item__polymorphic_ctype_id"] in ct_ids], 0
            )
        return stats

    def get_calendar_data(self, max_visiblity: int):
        shelf_id = self.shelf_list[ShelfType.COMPLETE].pk
        timezone_offset = timezone.localtime(timezone.now()).strftime("%z")
        timezone_offset = timezone_offset[: len(timezone_offset) - 2]
        calendar_data = {}
        queries = [
            (
                "SELECT to_char(DATE(journal_shelfmember.created_time::timestamp AT TIME ZONE %s), 'YYYY-MM-DD') AS dat, django_content_type.model typ, COUNT(1) count FROM journal_shelfmember, catalog_item, django_content_type WHERE journal_shelfmember.item_id = catalog_item.id AND django_content_type.id = catalog_item.polymorphic_ctype_id AND parent_id = %s AND journal_shelfmember.created_time >= NOW() - INTERVAL '366 days' AND journal_shelfmember.visibility <= %s GROUP BY item_id, dat, typ;",
                [timezone_offset, shelf_id, int(max_visiblity)],
            ),
            (
                "SELECT to_char(DATE(journal_comment.created_time::timestamp AT TIME ZONE %s), 'YYYY-MM-DD') AS dat, django_content_type.model typ, COUNT(1) count FROM journal_comment, catalog_item, django_content_type WHERE journal_comment.owner_id = %s AND journal_comment.item_id = catalog_item.id AND django_content_type.id = catalog_item.polymorphic_ctype_id AND journal_comment.created_time >= NOW() - INTERVAL '366 days' AND journal_comment.visibility <= %s AND django_content_type.model in ('tvepisode', 'podcastepisode') GROUP BY item_id, dat, typ;",
                [timezone_offset, self.owner.id, int(max_visiblity)],
            ),
        ]
        for sql, params in queries:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                data = cursor.fetchall()
                for line in data:
                    date = line[0]
                    typ = line[1]
                    if date not in calendar_data:
                        calendar_data[date] = {"items": []}
                    if typ[:2] == "tv":
                        typ = "tv"
                    elif typ[:7] == "podcast":
                        typ = "podcast"
                    elif typ == "album":
                        typ = "music"
                    elif typ == "edition":
                        typ = "book"
                    elif typ not in [
                        "book",
                        "movie",
                        "tv",
                        "music",
                        "game",
                        "podcast",
                        "performance",
                        "exhibition",
                        "place",
                    ]:
                        typ = "other"
                    if typ not in calendar_data[date]["items"]:
                        calendar_data[date]["items"].append(typ)
        return calendar_data
