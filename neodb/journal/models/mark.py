import copy
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import cached_property
from itertools import batched
from typing import Any, Iterable, Sequence

from django.db import IntegrityError, transaction
from django.db.models import Count, F, QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from catalog.models import Item, PodcastEpisode, TVEpisode
from journal.models.common import (
    Piece,
    prefetch_latest_posts,
    q_owned_parent_piece_visible_to_user,
    q_owned_piece_visible_to_user,
)
from journal.models.tag import TagMember
from takahe.utils import Takahe
from users.models import APIdentity
from users.models.user import User

from .checkin import MADE_BY_CHECKIN_KEY, UNCHANGED, Checkin, PlaceChange
from .comment import Comment
from .note import Note
from .rating import Rating
from .review import Review
from .shelf import (
    Shelf,
    ShelfMemberProgress,
    ShelfLogEntry,
    ShelfManager,
    ShelfMember,
    ShelfType,
)


#: Item types whose mark count also counts marks on their child items, mapped
#: to the child model, the foreign key on it that names the parent, and
#: whether deleted or merged children are skipped, as in each type's
#: ``child_item_ids``.
ROLLED_UP_MARK_COUNT_TYPES: dict[str, tuple[type[Item], str, bool]] = {
    "Podcast": (PodcastEpisode, "program_id", True),
    "TVSeason": (TVEpisode, "season_id", False),
}

#: Longer IN lists are planned as a full scan of the shelf member index.
_MARK_COUNT_CHUNK = 1000

#: Metadata keys of a shelf member that name its posts on other networks;
#: shared_link is the form in which older marks keep their Mastodon post.
_CROSSPOST_ID_PREFIXES = ("mastodon_", "bluesky_", "threads_", "shared_link")


def _rolled_up_mark_counts(item_type: str, root_ids: list[int]) -> dict[int, int]:
    """Distinct owners over each root and its children, keyed by root id.

    Shelf members are filtered on item_id alone so that the lookup stays on
    the index. An OR across the child join makes postgres hash-join the
    whole table, which exhausts the dynamic shared memory of a container.
    """
    child_model, parent_fk, live_only = ROLLED_UP_MARK_COUNT_TYPES[item_type]
    child_to_root: dict[int, int] = dict(
        child_model.objects.filter(**{f"{parent_fk}__in": root_ids}).values_list(
            "item_ptr_id", parent_fk
        )
    )
    if live_only and child_to_root:
        live: set[int] = set()
        for chunk in batched(child_to_root, _MARK_COUNT_CHUNK):
            live.update(
                Item.objects.filter(
                    id__in=chunk, is_deleted=False, merged_to_item__isnull=True
                ).values_list("id", flat=True)
            )
        child_to_root = {c: r for c, r in child_to_root.items() if c in live}
    owners: dict[int, set[int]] = defaultdict(set)
    for chunk in batched([*root_ids, *child_to_root], _MARK_COUNT_CHUNK):
        rows = QuerySet(ShelfMember).filter(item_id__in=chunk)
        for item_id, owner_id in rows.values_list("item_id", "owner_id"):
            owners[child_to_root.get(item_id, item_id)].add(owner_id)
    return {root: len(s) for root, s in owners.items()}


class Mark:
    """
    Holding Mark for an item on an shelf,
    which is a combo object of ShelfMember, Comment, Rating and Tags.
    it mimics previous mark behaviour.
    """

    def __init__(self, owner: APIdentity, item: Item):
        self.owner = owner
        self.item = item

    @cached_property
    def shelfmember(self) -> ShelfMember | None:
        return self.owner.shelf_manager.locate_item(self.item)

    @property
    def id(self) -> int | None:
        return self.shelfmember.pk if self.shelfmember else None

    @property
    def shelf(self) -> Shelf | None:
        return self.shelfmember.parent if self.shelfmember else None

    @property
    def shelf_type(self) -> ShelfType | str | None:
        return self.shelfmember.parent.shelf_type if self.shelfmember else None

    @property
    def action_label(self) -> str:
        if self.shelfmember and self.shelf_type:
            return ShelfManager.get_action_label(self.shelf_type, self.item.category)
        if self.comment:
            return ShelfManager.get_action_label(
                ShelfType.PROGRESS, self.comment.item.category
            )
        return ""

    @property
    def status_label(self) -> str:
        if self.shelfmember and self.shelf_type:
            return ShelfManager.get_status_label(self.shelf_type, self.item.category)
        if self.comment:
            return ShelfManager.get_status_label(
                ShelfType.PROGRESS, self.comment.item.category
            )
        return ""

    @property
    def action_label_for_feed(self) -> str:
        return str(self.action_label)

    def get_action_for_feed(self, item_link: str | None = None):
        if self.shelfmember and self.shelf_type:
            tpl = ShelfManager.get_action_template(self.shelf_type, self.item.category)
        elif self.comment:
            tpl = ShelfManager.get_action_template(
                ShelfType.PROGRESS, self.comment.item.category
            )
        else:
            tpl = ""
        if item_link:
            i = f'<a href="{item_link}">{self.item.display_title}</a>'
        else:
            i = self.item.display_title
        return _(tpl).format(item=i)

    @property
    def shelf_label(self) -> str | None:
        return (
            ShelfManager.get_label(self.shelf_type, self.item.category)
            if self.shelf_type
            else None
        )

    @cached_property
    def current_progress(self) -> ShelfMemberProgress | None:
        if not self.shelfmember:
            return None
        try:
            return self.shelfmember.current_progress
        except ShelfMemberProgress.DoesNotExist:
            return None

    @property
    def progress_type(self) -> str | None:
        return self.current_progress.progress_type if self.current_progress else None

    @property
    def progress_value(self) -> str | None:
        return self.current_progress.progress_value if self.current_progress else None

    @property
    def progress_display(self) -> str:
        return Note.format_progress(self.progress_type, self.progress_value)

    @property
    def progress_short_display(self) -> str:
        return Note.format_progress_short(self.progress_type, self.progress_value)

    @property
    def progress_type_choices(self) -> list[tuple[str, str]]:
        return [
            (progress_type.value, str(progress_type.label))
            for progress_type in Note.get_progress_types_by_item(self.item)
        ]

    @cached_property
    def notes(self) -> list[Note]:
        return list(
            Note.objects.filter(owner=self.owner, item=self.item)
            # attachment_records feeds Note.attachment_list in the template
            .prefetch_related("attachment_records")
            .order_by("-created_time")
        )

    @property
    def created_time(self) -> datetime | None:
        return self.shelfmember.created_time if self.shelfmember else None

    @property
    def metadata(self) -> dict[str, Any] | None:
        return self.shelfmember.metadata if self.shelfmember else None

    @property
    def visibility(self) -> int:
        if self.shelfmember:
            return self.shelfmember.visibility
        else:
            # mark not created/saved yet, use user's default visibility
            return self.owner.preference.default_visibility

    @cached_property
    def tags(self) -> list[str]:
        return self.owner.tag_manager.get_item_tags(self.item)

    @cached_property
    def tag_text(self) -> str:
        tags = [f"#{t}" for t in self.tags]
        appending = self.owner.user.preference.mastodon_append_tag
        if appending:
            tags.append(appending)
        tag_text = f"\n{' '.join(tags)}\n" if tags else ""
        return tag_text

    @cached_property
    def rating(self):
        return Rating.objects.filter(owner=self.owner, item=self.item).first()

    @property
    def rating_grade(self) -> int | None:
        return self.rating.grade if self.rating else None

    @cached_property
    def comment(self) -> Comment | None:
        return Comment.objects.filter(owner=self.owner, item=self.item).first()

    @property
    def comment_text(self) -> str | None:
        return (self.comment.text or None) if self.comment else None

    @property
    def comment_html(self) -> str | None:
        return self.comment.html if self.comment else None

    @cached_property
    def review(self) -> Review | None:
        return Review.objects.filter(owner=self.owner, item=self.item).first()

    @classmethod
    def get_marks_by_items(
        cls, owner: APIdentity, items: Iterable[Item], viewing_user: User | None
    ) -> dict[int, "Mark"]:
        marks = {}
        for i in items:
            m = Mark(owner, i)
            m.rating = None
            m.shelfmember = None
            m.comment = None
            m.review = None
            m.tags = []
            m.notes = []
            marks[i.pk] = m
        q = q_owned_piece_visible_to_user(viewing_user, owner)
        q2 = q_owned_parent_piece_visible_to_user(viewing_user, owner)
        for m in (
            ShelfMember.objects.filter(item__in=items)
            .filter(q)
            .select_related("parent", "current_progress")
        ):
            marks[m.item_id].shelfmember = m
        for c in Comment.objects.filter(item__in=items).filter(q):
            marks[c.item_id].comment = c
        for g in Rating.objects.filter(item__in=items).filter(q):
            marks[g.item_id].rating = g
        for r in Review.objects.filter(item__in=items).filter(q):
            marks[r.item_id].review = r
        for n in Note.objects.filter(item__in=items).filter(q):
            marks[n.item_id].notes.append(n)
        for t in (
            TagMember.objects.filter(item__in=items)
            .filter(q2)
            .annotate(title=F("parent__title"))
        ):
            marks[t.item_id].tags.append(t.title)
        # Batch-prefetch latest_post for all pieces to avoid N+1 queries
        # when templates access mark.shelfmember.latest_post etc.
        pieces_to_prefetch: list[Piece] = []
        for m in marks.values():
            if m.shelfmember:
                pieces_to_prefetch.append(m.shelfmember)
            if m.comment:
                pieces_to_prefetch.append(m.comment)
            if m.review:
                pieces_to_prefetch.append(m.review)
        prefetch_latest_posts(pieces_to_prefetch)
        # each of these passed the visibility filter, so with no viewer a
        # place its post tells about is as visible as it
        Checkin.attach_shown(
            [p for p in pieces_to_prefetch if not isinstance(p, Comment)],
            viewing_user,
        )
        return marks

    @classmethod
    def attach_to_items(
        cls, owner: APIdentity, items: Sequence[Item], viewing_user: User | None
    ) -> Sequence[Item]:
        marks = Mark.get_marks_by_items(owner, items, viewing_user)
        for i in items:
            i.mark = marks.get(i.pk) or Mark(owner, i)
        return items

    @property
    def logs(self):
        return ShelfLogEntry.objects.filter(owner=self.owner, item=self.item).order_by(
            "timestamp"
        )

    def status_days(
        self, shelf_type: ShelfType | str, exclude_time: datetime | None = None
    ) -> set[date]:
        """Local days on which the item got this status. A progress update
        leaves an entry of the shelf it is on, and that is not a status."""
        qs = self.logs.filter(shelf_type=shelf_type).exclude(
            metadata__has_key="progress_value"
        )
        if exclude_time:
            qs = qs.exclude(timestamp=exclude_time)
        return {
            timezone.localtime(ts).date()
            for ts in qs.values_list("timestamp", flat=True)
        }

    @property
    def finish_count(self) -> int:
        return len(self.status_days(ShelfType.COMPLETE))

    def status_time(self, shelf_type: ShelfType | str) -> datetime | None:
        """Time of the latest entry of this status. A later progress update
        moves the time of the mark, but not this."""
        return (
            self.logs.filter(shelf_type=shelf_type)
            .exclude(metadata__has_key="progress_value")
            .order_by("-timestamp")
            .values_list("timestamp", flat=True)
            .first()
        )

    @property
    def date_is_of_status(self) -> bool:
        """False when the mark took its time from a progress update, whose
        log entry is not one to move as the date of the status."""
        if not self.shelfmember:
            return False
        return not self.logs.filter(
            shelf_type=self.shelf_type,
            timestamp=self.shelfmember.created_time,
            metadata__has_key="progress_value",
        ).exists()

    """
    log entries
    log entry will be created when item is added to shelf
    log entry will be created when item is moved to another shelf
    log entry will be created when a finished item is finished again
    log entry will be created when item is removed from shelf
    timestamp of log entry will be updated whenever created_time of shelfmember is updated
    any log entry can be deleted by user arbitrarily

    posts
    post will be created and set as current when item added to shelf
    current post will be updated when comment or rating is updated
    post will not be updated if only created_time is changed
    post will be deleted, re-created and set as current if visibility changed
    when item is moved to another shelf, a new post will be created
    when item is removed from shelf, all post will be deleted

    boost
    post will be boosted to mastodon if user has mastodon token and site configured
    """

    @property
    def all_post_ids(self) -> QuerySet:
        """all post ids for this user and item"""
        return self.logs.filter(posts__isnull=False).values_list("posts", flat=True)

    @property
    def current_post_ids(self):
        """all post ids for this user and item for its current status"""
        return self.shelfmember.all_post_ids if self.shelfmember else []

    @property
    def latest_post_id(self):
        """latest post id for this user and item for its current status"""
        return self.shelfmember.latest_post_id if self.shelfmember else None

    def _update_tags(self, tags: list[str] | None, visibility: int):
        if tags is not None:
            self.owner.tag_manager.tag_item(self.item, tags, visibility)

    def _handle_shelf_removal(self):
        # take item off shelf
        if self.shelfmember:
            self.shelfmember.delete_from_timeline()
            self.shelfmember.log_and_delete()
        if self.comment:
            self.comment.delete()
        if self.rating:
            self.rating.delete()

    def _update_shelf_member(
        self,
        shelf_type: ShelfType,
        visibility: int,
        metadata: dict[str, Any] | None,
        created_time: datetime | None,
        last_shelf_type: ShelfType | str | None,
        last_visibility: int | None,
        again: bool = False,
    ) -> tuple[bool, int, ShelfLogEntry]:
        """
        Returns:
            shelfmember_changed (bool)
            update_mode (int): 0 (no post update), 1 (retract and repost), 2 (create new)
            log_entry (ShelfLogEntry)
        """
        update_mode = 0
        shelfmember_changed = False

        if self.shelfmember and last_shelf_type == shelf_type and not again:
            log_entry = self.shelfmember.ensure_log_entry()
            if metadata is not None:
                metadata = {
                    **{
                        k: v
                        for k, v in metadata.items()
                        if not k.startswith(_CROSSPOST_ID_PREFIXES)
                    },
                    **{
                        k: v
                        for k, v in self.shelfmember.metadata.items()
                        if k.startswith(_CROSSPOST_ID_PREFIXES)
                    },
                }
            if metadata is not None and metadata != self.shelfmember.metadata:
                self.shelfmember.metadata = metadata
                shelfmember_changed = True
            if last_visibility != visibility:
                self.shelfmember.visibility = visibility
                shelfmember_changed = True
                # retract most recent post about this status when visibility changed
                update_mode = 1
            if created_time and created_time != self.shelfmember.created_time:
                self.shelfmember.created_time = created_time
                log_entry.timestamp = created_time
                try:
                    with transaction.atomic():
                        log_entry.save(update_fields=["timestamp"])
                except IntegrityError:
                    dup_log = (
                        ShelfLogEntry.objects.filter(
                            owner_id=log_entry.owner_id,
                            shelf_type=log_entry.shelf_type,
                            item_id=log_entry.item_id,
                            timestamp=log_entry.timestamp,
                        )
                        .exclude(pk=log_entry.pk)
                        .first()
                    )
                    if dup_log:
                        log_entry.delete()
                        log_entry = dup_log
                shelfmember_changed = True
            if shelfmember_changed:
                self.shelfmember.save()
        else:
            # ignore most recent post if exists and create new one
            shelfmember_changed = True
            update_mode = 2
            shelf = self.owner.shelf_manager.get_shelf(shelf_type)
            d: dict[str, object] = {
                "parent": shelf,
                "visibility": visibility,
                "position": 0,
            }
            if metadata:
                d["metadata"] = metadata
            elif again and self.shelfmember:
                # the remote posts of the earlier finish stay as they are;
                # without their ids a later edit cannot rewrite or delete them
                d["metadata"] = {
                    k: v
                    for k, v in self.shelfmember.metadata.items()
                    if not k.startswith(_CROSSPOST_ID_PREFIXES)
                }
            d["created_time"] = created_time or timezone.now()
            shelfmember, _ = ShelfMember.objects.update_or_create(
                owner=self.owner, item=self.item, defaults=d
            )
            self.shelfmember = shelfmember
            log_entry = shelfmember.ensure_log_entry()
            shelfmember.clear_post_ids()

        if shelf_type != ShelfType.PROGRESS:
            ShelfMemberProgress.objects.filter(shelf_member=self.shelfmember).delete()
            self.__dict__.pop("current_progress", None)

        return shelfmember_changed, update_mode, log_entry

    def _update_comment(
        self,
        comment_text: str | None,
        visibility: int,
        last_visibility: int | None,
        shelfmember_changed: bool,
    ):
        shelfmember = self.shelfmember
        assert shelfmember is not None
        if comment_text is not None:
            if comment_text != self.comment_text or visibility != last_visibility:
                self.comment = Comment.comment_item(
                    self.item,
                    self.owner,
                    comment_text,
                    visibility,
                    shelfmember.created_time,
                )
                if self.comment and not shelfmember_changed:
                    shelfmember.edited_time = self.comment.edited_time
                    shelfmember.save(update_fields=["edited_time"])

    def _update_rating(
        self,
        rating_grade: int | None,
        visibility: int,
        last_visibility: int | None,
    ):
        if rating_grade is not None:
            if rating_grade != self.rating_grade or visibility != last_visibility:
                self.rating = Rating.update_item_rating(
                    self.item, self.owner, rating_grade, visibility
                )

    def _update_log_entry(self, log_entry: ShelfLogEntry):
        if (
            log_entry.rating_grade != self.rating_grade
            or log_entry.comment_text != self.comment_text
        ):
            log_entry.rating_grade = self.rating_grade
            log_entry.comment_text = self.comment_text
            log_entry.save(update_fields=["metadata"])

    def _sync_timeline(
        self,
        update_mode: int,
        share_to_mastodon: bool,
        application_id: int | None,
        shelf_type: ShelfType,
        created: bool,
        language: str | None = None,
        publish: bool = True,
        announce: bool = True,
    ):
        # publish a new or updated ActivityPub post
        shelfmember = self.shelfmember
        assert shelfmember is not None
        shelfmember.application_id_when_save = application_id
        shelfmember.language_when_save = language
        post = shelfmember.sync_to_timeline(update_mode) if publish else None
        if share_to_mastodon and publish:
            shelfmember.sync_to_social_accounts(update_mode)
        elif announce:
            shelfmember.sync_bluesky_records()
        shelfmember.update_index()
        if announce:
            shelfmember.sync_to_webhooks("create" if created else "update")
        # auto add bookmark
        if (
            post
            and shelf_type == ShelfType.PROGRESS
            and self.item.category
            in (self.owner.user.preference.auto_bookmark_cats or [])
        ):
            Takahe.bookmark(post.pk, self.owner.pk)

    @transaction.atomic
    def set_progress(
        self,
        progress_type: Note.ProgressType | str | None,
        progress_value: str | None,
    ) -> ShelfLogEntry | None:
        """Set progress without creating or updating a timeline post."""
        if not self.shelfmember:
            raise ValueError(_("Please mark the item before setting progress."))

        normalized_value = progress_value.strip() if progress_value else None
        if normalized_value and len(normalized_value) > 500:
            raise ValueError(_("Progress must be 500 characters or fewer."))

        normalized_type: Note.ProgressType | None = None
        if normalized_value and progress_type:
            try:
                normalized_type = Note.ProgressType(progress_type)
            except ValueError as error:
                raise ValueError(_("Invalid progress type.")) from error
            if normalized_type not in Note.get_progress_types_by_item(self.item):
                raise ValueError(_("Invalid progress type for this item."))

        shelfmember = (
            ShelfMember.objects.select_for_update()
            .select_related("parent")
            .get(pk=self.shelfmember.pk)
        )
        self.shelfmember = shelfmember
        current_progress = (
            ShelfMemberProgress.objects.select_for_update()
            .filter(shelf_member=shelfmember)
            .first()
        )
        if (
            (current_progress and current_progress.progress_type == normalized_type)
            and current_progress.progress_value == normalized_value
        ) or (current_progress is None and normalized_value is None):
            return None

        latest_log = (
            ShelfLogEntry.objects.select_for_update()
            .filter(owner=self.owner, item=self.item)
            .order_by("-timestamp", "-pk")
            .first()
        )
        metadata = copy.deepcopy(latest_log.metadata) if latest_log else {}
        metadata.pop("comment_text", None)
        metadata.pop("rating_grade", None)
        timestamp = timezone.now()
        log_entry = ShelfLogEntry(
            owner=self.owner,
            item=self.item,
            shelf_type=shelfmember.parent.shelf_type,
            timestamp=timestamp,
            metadata=metadata,
        )
        log_entry.progress_type = normalized_type
        log_entry.progress_value = normalized_value
        while True:
            try:
                with transaction.atomic():
                    log_entry.save(force_insert=True)
                break
            except IntegrityError:
                collision_exists = ShelfLogEntry.objects.filter(
                    owner_id=log_entry.owner_id,
                    item_id=log_entry.item_id,
                    shelf_type=log_entry.shelf_type,
                    timestamp=log_entry.timestamp,
                ).exists()
                if not collision_exists:
                    raise
                log_entry.pk = None  # pyrefly: ignore[bad-assignment]
                log_entry.timestamp += timedelta(microseconds=1)

        if normalized_value:
            if current_progress:
                current_progress.progress_type = normalized_type
                current_progress.progress_value = normalized_value
                current_progress.save(
                    update_fields=["progress_type", "progress_value", "edited_time"]
                )
            else:
                current_progress = ShelfMemberProgress.objects.create(
                    shelf_member=shelfmember,
                    progress_type=normalized_type,
                    progress_value=normalized_value,
                )
        elif current_progress:
            current_progress.delete()
            current_progress = None

        shelfmember.created_time = timestamp
        shelfmember.save(update_fields=["created_time"])
        self.current_progress = current_progress
        shelfmember.sync_to_webhooks("update")
        return log_entry

    @transaction.atomic
    def update(
        self,
        shelf_type: ShelfType | None,
        comment_text: str | None = None,
        rating_grade: int | None = None,
        tags: list[str] | None = None,
        visibility: int | None = None,
        metadata: dict[str, Any] | None = None,
        created_time: datetime | None = None,
        share_to_mastodon: bool = False,
        application_id: int | None = None,
        language: str | None = None,
        again: bool = False,
        publish: bool = True,
        place: PlaceChange = UNCHANGED,
        announce: bool = True,
        place_private: bool | None = None,
    ):
        """change shelf, comment or rating

        ``again`` records one more finish of an item that is already on the
        complete shelf, and is ignored otherwise. A finish later than the
        current one becomes the mark, with a post of its own; an earlier one
        is added to the history only, and the rest is saved as an edit.

        Without ``publish`` the mark gets no post and no crosspost, for a mark
        that another piece's post already tells about. Without ``announce``
        it also writes no ATProto record and sends no webhook, for a mark
        that an import of check-ins makes, which tells nobody.

        ``place`` is where the owner saw the item, as a check-in told in the
        mark post: UNCHANGED keeps it, None removes it. One more finish with a
        place adds a visit; a finish added to the history only, or a wish,
        takes no place.
        """
        # A Mark may have cached this row before a crosspost replaced its ID.
        self.shelfmember = (
            ShelfMember.objects.select_for_update()
            .filter(owner=self.owner, item=self.item)
            .first()
        )
        if created_time and created_time >= timezone.now():
            created_time = None
        normalized_visibility = self.visibility if visibility is None else visibility
        last_shelf_type = self.shelf_type
        last_visibility = self.visibility if last_shelf_type else None
        if (
            shelf_type is not None
            and self.owner.shelf_manager.get_shelf(shelf_type) is None
        ):
            # a member row with no parent shelf fails only at insert time,
            # after the tags were already written
            raise ValueError(f"Unknown shelf type {shelf_type!r}")

        self._update_tags(tags, normalized_visibility)

        if shelf_type is None:
            self._handle_shelf_removal()
            return

        # a shelf change starts a new post, which keeps the comment's language
        if language is None and self.shelfmember and self.shelfmember.latest_post:
            language = self.shelfmember.latest_post.language

        again = bool(
            again
            and self.shelfmember
            and shelf_type == ShelfType.COMPLETE
            and last_shelf_type == shelf_type
        )
        if again and created_time and self.shelfmember:
            # the finish to compare with is the one the mark shows; only a
            # mark dated by a progress update has to look it up in the log
            current = self.shelfmember.created_time
            if not self.date_is_of_status:
                current = self.status_time(shelf_type) or current
            if created_time <= current:
                ShelfLogEntry.objects.get_or_create(
                    owner=self.owner,
                    item=self.item,
                    shelf_type=shelf_type,
                    timestamp=created_time,
                )
                again = False
                created_time = None
                # the earlier finish has no post to tell where it was, and
                # the place of the current one is not about it
                place = UNCHANGED

        shelfmember_changed, update_mode, log_entry = self._update_shelf_member(
            shelf_type,
            normalized_visibility,
            metadata,
            created_time,
            last_shelf_type,
            last_visibility,
            again,
        )

        self._update_comment(
            comment_text, normalized_visibility, last_visibility, shelfmember_changed
        )
        self._update_rating(rating_grade, normalized_visibility, last_visibility)
        self._update_log_entry(log_entry)
        shelfmember = self.shelfmember
        assert shelfmember is not None
        if publish and MADE_BY_CHECKIN_KEY in shelfmember.metadata:
            # with a post of its own, it is no longer the mark a check-in made
            shelfmember.metadata = {
                k: v
                for k, v in shelfmember.metadata.items()
                if k != MADE_BY_CHECKIN_KEY
            }
            ShelfMember.objects.filter(pk=shelfmember.pk).update(
                metadata=shelfmember.metadata
            )
        if shelf_type == ShelfType.WISHLIST:
            # a wish tells of no visit: any visit so far is a past one
            Checkin.update_for_source(
                shelfmember, UNCHANGED, None, last_visibility, new_visit=True
            )
        elif publish:
            latest = shelfmember.latest_post_id
            Checkin.update_for_source(
                shelfmember,
                place,
                place_private,
                last_visibility,
                new_visit=again,
                # a new status starts a new post; any other change renders
                # or reposts the latest one
                rerendered={latest} if latest and update_mode != 2 else None,
            )

        self._sync_timeline(
            update_mode,
            share_to_mastodon,
            application_id,
            shelf_type,
            created=last_shelf_type is None,
            language=language,
            publish=publish,
            announce=announce,
        )

    def delete(self, keep_tags=False):
        self.update(None, tags=None if keep_tags else [])

    def delete_log(self, log_id: int):
        ShelfLogEntry.objects.filter(
            owner=self.owner, item=self.item, id=log_id
        ).delete()

    def delete_all_logs(self):
        self.logs.delete()

    @staticmethod
    def get_mark_count_for_item(item: Item) -> int:
        item_type = item.get_type()
        if item_type in ROLLED_UP_MARK_COUNT_TYPES:
            return _rolled_up_mark_counts(item_type, [item.pk]).get(item.pk, 0)
        else:
            return ShelfMember.objects.filter(item=item).count()

    @staticmethod
    def get_mark_count_for_items(items: "Iterable[Item]") -> dict[int, int]:
        """Mark count for many items, in a constant number of queries.

        Same counts as ``get_mark_count_for_item``: rows for a plain item, and
        owners over the item and its children for the types that roll their
        children up. The returned map holds an entry for every item.
        """
        item_list = list(items)
        counts: dict[int, int] = {i.pk: 0 for i in item_list}
        rolled_up: dict[str, list[int]] = {t: [] for t in ROLLED_UP_MARK_COUNT_TYPES}
        plain_ids: list[int] = []
        for i in item_list:
            item_type = i.get_type()
            if item_type in rolled_up:
                rolled_up[item_type].append(i.pk)
            else:
                plain_ids.append(i.pk)
        if plain_ids:
            rows = (
                ShelfMember.objects.filter(item_id__in=plain_ids)
                .values("item_id")
                .annotate(n=Count("id"))
            )
            for row in rows:
                counts[row["item_id"]] = row["n"]
        for item_type, root_ids in rolled_up.items():
            if root_ids:
                counts.update(_rolled_up_mark_counts(item_type, root_ids))
        return counts
