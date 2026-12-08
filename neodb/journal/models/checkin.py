import logging
from datetime import datetime
from typing import Any, override

from django.conf import settings
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import gettext as _

from catalog.models import Item, Place
from users.models import APIdentity

from .attachment import Attachment, PostMediaMixin
from .common import Content
from .mark import Mark
from .renderers import render_post_with_macro, render_spoiler_text, render_text
from .shelf import ShelfType

logger = logging.getLogger(__name__)

MAX_CHECKIN_PHOTOS = 4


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

    class Meta:
        indexes = [
            models.Index(fields=["owner", "item", "created_time"]),
            models.Index(fields=["remote_id"], name="checkin_remote_id_idx"),
            models.Index(fields=["edited_time"], name="checkin_edited_time_idx"),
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
    def params_from_ap_object(cls, post, obj, piece) -> dict[str, Any]:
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
        other than that item makes the tagged item the one seen there.
        """
        place = cls._resolve_ap_item(obj.get("withRegardTo"), "Place")
        if isinstance(place, Place) and place.pk != item.pk:
            return place, item
        if not isinstance(item, Place):
            return None, None
        related = cls._resolve_ap_item(obj.get("relatedItem"))
        if related and related.pk == item.pk:
            related = None
        return item, related

    @override
    @classmethod
    def update_by_ap_object(
        cls,
        owner: APIdentity,
        item: Item,
        obj,
        post,
        crosspost: bool | None = False,
    ) -> "Checkin | None":
        place, related = cls.place_from_ap_object(item, obj)
        if place is None:
            logger.warning(f"check-in {obj.get('id')} has no place")
            return None
        checkin = super().update_by_ap_object(owner, place, obj, post, crosspost)
        # as for a note: only from a post whose update was applied
        if checkin and checkin.latest_post_id == post.pk:
            Attachment.sync_from_post(checkin, post)
            related_id = related.pk if related else None
            if checkin.related_item_id != related_id:
                cls.objects.filter(pk=checkin.pk).update(related_item_id=related_id)
                checkin.related_item_id = related_id
        return checkin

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
        items = [self.item]
        if self.related_item:
            items.append(self.related_item)
        return {
            "item_id": [i.pk for i in items],
            "item_class": [i.__class__.__name__ for i in items],
            "item_title": [t for i in items for t in i.to_indexable_titles()],
            "content": [self.content],
        }

    def mark_been_there(self) -> None:
        """Put the place on the complete shelf at the first check-in there.

        The check-in post tells about the visit, so the mark gets no post of
        its own. A mark on another shelf than wishlist is left alone.
        """
        others = Checkin.objects.filter(owner=self.owner, item=self.item).exclude(
            pk=self.pk
        )
        if others.exists():
            return
        mark = Mark(self.owner, self.item)
        if mark.shelf_type not in (None, ShelfType.WISHLIST):
            return
        mark.update(
            ShelfType.COMPLETE,
            visibility=self.visibility,
            created_time=self.created_time,
            publish=False,
        )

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
