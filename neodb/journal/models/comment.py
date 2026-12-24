from datetime import datetime
from functools import cached_property
from typing import Any

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import gettext as _

from catalog.models import Item
from takahe.utils import Takahe
from users.models import APIdentity

from .common import Content, Piece
from .rating import Rating
from .renderers import (
    render_post_with_macro,
    render_rating,
    render_spoiler_text,
    render_text,
)
from .shelf import ShelfLogEntry, ShelfLogEntryPost, ShelfManager, ShelfType


class Comment(Content):
    index_when_save = True
    text = models.TextField(blank=False, null=False)
    # An owner may hold several comments on an item. At most one is the
    # mark's comment: it has no post of its own, it is carried by the mark
    # post and indexed within the mark's doc. A standalone comment has its
    # own post, doc and visibility: an episode comment, one added outside
    # the mark, or the comment of an earlier mark entry.
    standalone = models.BooleanField(default=False)
    webhook_event = "comment"

    class Meta:
        indexes = [
            models.Index(fields=["remote_id"], name="comment_remote_id_idx"),
            models.Index(fields=["edited_time"], name="comment_edited_time_idx"),
        ]

    @property
    def ap_object(self):
        d = {
            "id": self.absolute_url,
            "type": "Comment",
            "content": self.text,
            "published": self.created_time.isoformat(),
            "updated": self.edited_time.isoformat(),
            "attributedTo": self.owner.actor_uri,
            "withRegardTo": self.item.absolute_url,
            "href": self.absolute_url,
        }
        if self.metadata.get("position"):
            d["relatedWithItemPosition"] = self.metadata["position"]
            d["relatedWithItemPositionType"] = "time"
        return d

    @classmethod
    def update_by_ap_object(
        cls, owner, item, obj, post, crosspost=None, in_mark: bool | None = None
    ):
        """``in_mark`` says whether the post also carries the mark's Status;
        None keeps what the row has, for callers that cannot tell."""
        if post.local:  # ignore local user updating their post via Mastodon API
            return
        p = cls.match_ap_object(owner, item, obj, post.id)
        updated = obj.get("updated") or obj["published"]
        if p and p.edited_time >= datetime.fromisoformat(updated):
            # incoming ap object is not newer than what we have; still
            # link the post in case it replaces a pruned one
            p.relink_post_id(post.id)
            if p.remote_id is None:
                # adopt a legacy row, so that another comment on the item
                # from this peer does not match it again
                cls.objects.filter(pk=p.pk, remote_id__isnull=True).update(
                    remote_id=obj["id"]
                )
                p.remote_id = obj["id"]
            return p
        content = obj.get("content", "").strip() if obj else ""
        if not content:
            if p:
                p.delete()
            return
        d = {
            "text": content,
            "local": False,
            "remote_id": obj["id"],
            "visibility": Takahe.visibility_t2n(post.visibility),
            "created_time": datetime.fromisoformat(obj["published"]),
            "edited_time": datetime.fromisoformat(updated),
        }
        if in_mark is not None:
            d["standalone"] = not in_mark
        if obj.get("relatedWithItemPosition"):
            d["metadata"] = {"position": obj["relatedWithItemPosition"]}
        p = cls.apply_ap_update(p, owner, item, d, post.id)
        # edited_time is auto_now; keep the remote version time
        cls.objects.filter(pk=p.pk).update(edited_time=d["edited_time"])
        p.edited_time = d["edited_time"]
        if in_mark:
            # the comment of an earlier entry, which this one replaces as
            # the mark's
            for other in cls.objects.filter(
                owner=owner, item=item, standalone=False
            ).exclude(pk=p.pk):
                other.detach_from_mark()
        return p

    @property
    def html(self):
        return render_text(self.text)

    @cached_property
    def rating_grade(self):
        if self.standalone:
            # the rating of its own entry, not the one the mark has now
            return self._entry_rating()
        return Rating.get_item_rating(self.item, self.owner)

    @property
    def action_label(self) -> str:
        """What the owner did when writing this, shown next to it in lists."""
        if not self.standalone:
            return self.mark.action_label
        entry = self.mark_entry
        if entry and entry.shelf_type:
            return ShelfManager.get_action_label(entry.shelf_type, self.item.category)
        if self.is_episode_comment:
            return ShelfManager.get_action_label(ShelfType.PROGRESS, self.item.category)
        return ""

    @cached_property
    def mark(self):
        from .mark import Mark

        m = Mark(self.owner, self.item)
        m.comment = self
        return m

    @property
    def item_url(self):
        if self.metadata.get("position"):
            return self.item.get_url_with_position(self.metadata["position"])  # pyrefly: ignore[missing-attribute]
        else:
            return self.item.url

    @staticmethod
    def comment_item(
        item: Item, owner: APIdentity, text: str | None, visibility=0, created_time=None
    ):
        """Write, change or clear the mark's comment; others are untouched."""
        comment = Comment.objects.filter(
            owner=owner, item=item, standalone=False
        ).first()
        if not text:
            if comment is not None:
                comment.delete()
                comment = None
        elif comment is None:
            comment = Comment.objects.create(
                owner=owner,
                item=item,
                text=text,
                visibility=visibility,
                created_time=created_time or timezone.now(),
            )
        elif comment.text != text or comment.visibility != visibility:
            comment.text = text
            comment.visibility = visibility
            if created_time:
                comment.created_time = created_time
            comment.save()
        return comment

    def save(self, *args, **kwargs):
        # a standalone comment posts by itself; the mark posts its own
        kwargs.setdefault("post_when_save", self.local and self.standalone)
        # found by the post, which a change of visibility replaces
        entry = self.mark_entry if self.local and not self._state.adding else None
        super().save(*args, **kwargs)
        if not entry:
            return
        if self.latest_post_id:
            ShelfLogEntryPost.objects.get_or_create(
                log_entry=entry, post_id=self.latest_post_id
            )
        if entry.comment_text != self.text:
            # the mark history shows the comment of each entry
            entry.comment_text = self.text
            entry.save(update_fields=["metadata"])

    def sync_to_webhooks(self, action: str) -> None:
        # a change to the mark's comment is part of the mark's own event
        if self.standalone:
            super().sync_to_webhooks(action)

    def detach_from_mark(self) -> None:
        """Make the mark's comment standalone, when a new mark entry starts
        with another comment. It keeps the posts of its entry, which become
        its own."""
        if self.standalone:
            return
        sm = self.sibling_shelfmember
        self.standalone = True
        Comment.objects.filter(pk=self.pk).update(standalone=True)
        self.__dict__.pop("sibling_shelfmember", None)
        self.update_index()
        if sm:
            sm.update_index()

    @cached_property
    def mark_entry(self) -> "ShelfLogEntry | None":
        """The mark entry a standalone comment was written with, if any."""
        if not self.standalone or not self.latest_post_id:
            return None
        return (
            ShelfLogEntry.objects.filter(
                owner=self.owner,
                item=self.item,
                shelf_type__isnull=False,
                shelflogentrypost__post_id=self.latest_post_id,
            )
            .order_by("-timestamp")
            .first()
        )

    @property
    def is_episode_comment(self) -> bool:
        return self.item.class_name in ("podcastepisode", "tvepisode")

    def get_crosspost_postfix(self):
        tags = render_post_with_macro(
            self.owner.user.preference.mastodon_append_tag, self.item
        )
        return "\n" + tags if tags else ""

    def get_crosspost_template(self) -> str:
        """The line above the text in a standalone comment's post."""
        entry = self.mark_entry
        if entry and entry.shelf_type:
            return _(
                ShelfManager.get_action_template(entry.shelf_type, self.item.category)
            )
        if self.is_episode_comment:
            return _(
                ShelfManager.get_action_template(ShelfType.PROGRESS, self.item.category)
            )
        return "{item}"

    def _entry_rating(self) -> int | None:
        entry = self.mark_entry
        return entry.rating_grade if entry else None

    def to_crosspost_params(self):
        spoiler_text, txt = render_spoiler_text(self.text, self.item)
        txt = "\n" + txt if txt else ""
        action = self.get_crosspost_template().format(item="##obj##")
        rating = self._entry_rating()
        stars = " ##rating##" if rating else ""
        content = (
            f"{action}{stars}\n##obj_link_if_plain##{txt}{self.get_crosspost_postfix()}"
        )
        params: dict[str, Any] = {
            "content": content,
            "spoiler_text": spoiler_text,
            "sensitive": bool(spoiler_text),
            "obj": self.item,
        }
        if rating:
            params["rating"] = rating
        return params

    def to_post_params(self):
        item_link = f"{settings.SITE_INFO['site_url']}/~neodb~{self.item_url}"
        prepend_content = (
            self.get_crosspost_template().format(
                item=f'<a href="{item_link}">{escape(self.item.display_title)}</a>'
            )
            + "<br>"
        )
        spoiler_text, txt = render_spoiler_text(self.text, self.item)
        rating = self._entry_rating()
        stars = render_rating(rating) + " \n" if rating else ""
        content = f"{stars}{txt}\n{self.get_crosspost_postfix()}"
        return {
            "prepend_content": prepend_content,
            "content": content,
            "summary": spoiler_text,
            "sensitive": bool(spoiler_text),
        }

    @cached_property
    def sibling_shelfmember(self):
        """The mark this comment belongs to; None for a standalone one."""
        from .shelf import ShelfMember

        if self.standalone:
            return None
        return ShelfMember.objects.filter(owner=self.owner, item=self.item).first()

    def private_root(self) -> Piece:
        return self.sibling_shelfmember or self

    def update_index(self):
        # a comment with a sibling mark indexes within the mark's doc;
        # drop any own doc left from when the comment was still lone
        if self.sibling_shelfmember:
            self.sibling_shelfmember.update_index()
            super().delete_index()
        else:
            super().update_index()

    def delete(self, *args, **kwargs):
        sm = self.sibling_shelfmember
        if sm and self.local:
            # every mark post is linked here as well, so clearing the comment
            # must unlink them, not delete them and undo their interactions
            self.clear_post_ids()
        entry = self.mark_entry if self.local else None
        if entry and entry.comment_text:
            # the mark history must not keep showing a deleted comment
            entry.comment_text = None
            entry.save(update_fields=["metadata"])
        r = super().delete(*args, **kwargs)
        if sm:
            # the mark doc embeds this comment's text; rebuild it now
            # that the row is gone
            sm.update_index()
        return r

    def to_indexable_doc(self) -> dict[str, Any]:
        if self.sibling_shelfmember:
            return {}
        return {
            "item_id": [self.item.id],
            "item_class": [self.item.__class__.__name__],
            "item_title": self.item.to_indexable_titles(),
            "rating": self.rating_grade or 0,
            "content": [self.text],
        }
