import re
from datetime import datetime
from html import unescape
from functools import cached_property
from typing import Any

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.translation import gettext as _
from markdownify import markdownify as md

from catalog.models import Item
from common.utils import get_default_cover_image_url, json_ld_dumps
from takahe.utils import Takahe
from users.models import APIdentity

from .atproto import (
    DOCUMENT_NSID,
    REVIEW_NSID,
    AtprotoRecord,
    build_document,
    build_fediverse_uri,
    build_rating,
    build_subject,
    build_updated_at,
    format_datetime,
)
from .attachment import link_attachments_to_piece
from .checkin import UNCHANGED, Checkin, PlaceChange
from .common import Content, Piece
from .rating import Rating
from .renderers import (
    cached_body_property,
    has_spoiler,
    render_md,
    render_post_with_macro,
    render_rating,
)
from .shelf import ShelfManager

_RE_HTML_TAG = re.compile(r"<[^>]*>")
_RE_SPOILER_TAG = re.compile(r'<(div|span)\sclass="spoiler">.*</(div|span)>')


class Review(Content):
    url_path = "review"
    post_when_save = True
    index_when_save = True
    webhook_event = "review"
    dedupe_content_fields = ("title", "body")
    title = models.CharField(max_length=500, blank=False, null=False)
    body = models.TextField()

    class Meta:
        indexes = [
            models.Index(fields=["remote_id"], name="review_remote_id_idx"),
            models.Index(fields=["edited_time"], name="review_edited_time_idx"),
        ]

    @property
    def display_title(self):
        return self.title

    @property
    def brief_description(self):
        return self.plain_content[:155]

    @cached_body_property
    def html_content(self):
        return render_md(self.body)

    @cached_body_property
    def plain_content(self):
        html = self.html_content
        text = _RE_HTML_TAG.sub(
            " ", _RE_SPOILER_TAG.sub("***", html.replace("\n", " "))
        )
        # Stripping tags leaves character references behind, so markdown's own
        # escaping ("&amp;", "&gt;") survives into what every caller treats as
        # plain text and is escaped a second time by whoever renders it. Same
        # fix as ``Article.plain_content``.
        return unescape(text)

    @property
    def display_summary(self) -> str:
        """Auto-summary used in timeline teasers and the AP wire ``summary``
        field. Always reads "a review of <item>"; spoiler marker is
        appended when the body uses ``>!...!<`` markup."""
        item_title = (
            self.item.display_title if hasattr(self.item, "display_title") else ""
        )
        text = _("a review of {title}").format(title=item_title)
        if has_spoiler(self.body):
            text += " " + _("(may contain spoilers)")
        return text

    @property
    def ap_object(self):
        return {
            "id": self.absolute_url,
            "type": "Review",
            "name": self.title,
            # "content": self.html_content,
            "content": self.body,
            "mediaType": "text/markdown",
            "published": self.created_time.isoformat(),
            "updated": self.edited_time.isoformat(),
            "attributedTo": self.owner.actor_uri,
            "withRegardTo": self.item.absolute_url,
            "href": self.absolute_url,
        }

    def get_ap_data(self):
        data = super().get_ap_data()
        data["object"].update(
            {
                "name": self.title,
                "content": self.html_content,
                "source": {"content": self.body, "mediaType": "text/markdown"},
                # Mastodon strips converted-type bodies down to
                # ``<h2>{name}</h2> {summary} {url}``; expose the
                # auto-summary so federation peers (and our own
                # timeline teaser) see "a review of <item>"
                # instead of just the title + URL.
                "summary": self.display_summary,
            }
        )
        checkin = self.embedded_checkin
        if checkin:
            checkin.embed_in(data)
        return data

    @property
    def embedded_checkin(self) -> Checkin | None:
        """The visit that the post of this review tells about, when it has
        the same visibility."""
        checkin = Checkin.current_for(self)
        if checkin and checkin.visibility == self.visibility and checkin.place:
            return checkin
        return None

    def sync_to_timeline(self, update_mode: int = 0):
        post = super().sync_to_timeline(update_mode)
        checkin = self.embedded_checkin if post else None
        if post and checkin:
            checkin.link_post_id(post.id)
        return post

    def private_siblings(self) -> list[Piece]:
        return list(Checkin.objects.filter(source_id=self.pk))

    def prepare_owner_view(self) -> None:
        Checkin.attach_shown([self], self.owner.user)

    def delete(self, *args, **kwargs):
        # its visit goes with it, and takes itself out of any post left
        linked = list(Checkin.objects.filter(source_id=self.pk))
        r = super().delete(*args, **kwargs)
        for checkin in linked:
            checkin.delete()
        return r

    @classmethod
    def update_by_ap_object(cls, owner, item, obj, post, crosspost=None):
        if post.local:  # ignore local user updating their post via Mastodon API
            return
        p = cls.dedupe_newest(owner, item)
        updated = obj.get("updated") or obj["published"]
        if p and p.edited_time >= datetime.fromisoformat(updated):
            # incoming ap object is not newer than what we have; still
            # link the post in case it replaces a pruned one
            p.relink_post_id(post.id)
            return p
        content = (
            obj["content"]
            if obj.get("mediaType") == "text/markdown"
            else md(obj["content"])
        )
        d = {
            "title": obj["name"],
            "body": content,
            "local": False,
            "remote_id": obj["id"],
            "visibility": Takahe.visibility_t2n(post.visibility),
            "created_time": datetime.fromisoformat(obj["published"]),
            "edited_time": datetime.fromisoformat(updated),
        }
        p = cls.apply_ap_update(p, owner, item, d, post.id)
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
        return _(ShelfManager.get_action_template("reviewed", self.item.category))

    def to_crosspost_params(self):
        content = (
            self.get_crosspost_template().format(item=self.item.display_title)
            + " ##rating##\n##obj##\n##obj_link_if_plain##"
            + self.get_crosspost_postfix()
        )
        params = {"content": content, "obj": self, "rating": self.rating_grade}
        return params

    def atproto_collections(self) -> set[str]:
        return {REVIEW_NSID}

    def to_atproto_records(self) -> list[AtprotoRecord]:
        record: dict[str, Any] = {
            "$type": REVIEW_NSID,
            "subject": build_subject(self.item),
            "title": self.title,
            "body": self.body,
            "createdAt": format_datetime(self.created_time),
        }
        updated_at = build_updated_at(self)
        if updated_at:
            record["updatedAt"] = updated_at
        rating = build_rating(self.rating_grade)
        if rating:
            record["rating"] = rating
        fediverse_uri = build_fediverse_uri(self)
        if fediverse_uri:
            record["fediverseUri"] = fediverse_uri
        return [(REVIEW_NSID, record)]

    def atproto_document_collections(self) -> set[str]:
        return {DOCUMENT_NSID}

    def to_atproto_document(self) -> dict[str, Any]:
        # description is the spoiler-safe auto-summary ("a review of X"),
        # not a body excerpt, so external previews cannot leak spoilers;
        # the item subject and rating stay on the net.neodb.review record
        return build_document(
            self,
            title=self.title,
            body=self.body,
            text=self.plain_content,
            description=self.display_summary,
        )

    def to_post_params(self):
        item_link = f"{settings.SITE_INFO['site_url']}/~neodb~{self.item.url}"
        checkin = self.embedded_checkin
        prepend_content = (
            self.get_crosspost_template().format(
                item=f'<a href="{item_link}">{escape(self.item.display_title)}</a>'
            )
            + (checkin.place_phrase if checkin else "")
            + f'<br><a href="{self.absolute_url}">{escape(self.title)}</a>'
        )
        content = f"{render_rating(self.rating_grade)}\n{self.get_crosspost_postfix()}"
        params: dict[str, Any] = {
            "prepend_content": prepend_content,
            "content": content,
            "post_type": "Article",
        }
        return params

    @property
    def edit_url(self) -> str:
        return reverse("journal:review_edit", args=[self.item.uuid, self.uuid])

    @property
    def delete_url(self) -> str:
        return reverse("journal:review_delete", args=[self.uuid])

    @property
    def default_cover_image_url(self) -> str:
        return get_default_cover_image_url("review")

    @property
    def display_cover_image_url(self) -> str:
        return self.cover_image_url or self.default_cover_image_url

    @property
    def cover_image_url(self) -> str | None:
        return self.item.cover_image_url

    @property
    def cover(self):
        """Reviewed item's cover, surfaced for link-preview embeds: the
        Bluesky external card reads ``obj.cover`` for its thumbnail."""
        return self.item.cover

    @cached_property
    def mark(self):
        from .mark import Mark

        m = Mark(self.owner, self.item)
        m.review = self
        return m

    @cached_property
    def rating_grade(self):
        return Rating.get_item_rating(self.item, self.owner)

    @classmethod
    def update_item_review(
        cls,
        item: Item,
        owner: APIdentity,
        title: str | None,
        body: str | None,
        visibility=0,
        created_time=None,
        share_to_mastodon: bool = False,
        application_id: int | None = None,
        language: str | None = None,
        place: PlaceChange = UNCHANGED,
        place_private: bool | None = None,
    ):
        """``place`` is where the owner saw the item: UNCHANGED keeps the
        current one and None removes it."""
        review = Review.objects.filter(owner=owner, item=item).first()
        if title is None:
            # title=None signals deletion: drop the existing review if any,
            # otherwise no-op (e.g. deleting an item that was never reviewed,
            # or a concurrent/repeated delete). Never fall through to create
            # a new Review with a null title.
            if review is not None:
                review.delete()
            return
        defaults = {
            "title": title,
            "body": body,
            "visibility": visibility,
        }
        if created_time:
            defaults["created_time"] = (
                created_time if created_time < timezone.now() else timezone.now()
            )
        last_visibility = review.visibility if review else None
        created = review is None
        if not review:
            review = Review(item=item, owner=owner, **defaults)
        else:
            for name, value in defaults.items():
                setattr(review, name, value)
        if created and place not in (UNCHANGED, None):
            # posted by the last save, once the visit is there to tell about
            review.save(post_when_save=False, index_when_save=False)
        if review.pk:
            post = review.latest_post_id
            Checkin.update_for_source(
                review,
                place,
                place_private,
                last_visibility,
                rerendered={post} if post else None,
            )
        review.crosspost_when_save = share_to_mastodon
        review.application_id_when_save = application_id
        review.language_when_save = language
        review.save(
            update_fields=[*defaults, "edited_time"] if review.pk else None,
            created=created,
        )
        # see Article.update_local_article: local-author path only
        link_attachments_to_piece(review, review.body or "")
        return review

    def to_indexable_doc(self) -> dict[str, Any]:
        items = [self.item]
        doc: dict[str, Any] = {"content": [self.title, self.body]}
        checkin = self.embedded_checkin
        if checkin:
            items.append(checkin.item)
            doc["piece_class"] = ["Review", "Checkin"]
        doc.update(
            {
                "item_id": [i.id for i in items],
                "item_class": [i.__class__.__name__ for i in items],
                "item_title": [t for i in items for t in i.to_indexable_titles()],
            }
        )
        return doc

    def to_schema_org(self):
        """Generate Schema.org structured data for review."""
        data = {
            "@context": "https://schema.org",
            "@type": "Review",
            "name": self.title,
            "reviewBody": self.body,
            "datePublished": self.created_time.isoformat(),
            "dateModified": self.edited_time.isoformat(),
            "url": self.absolute_url,
            "author": {
                "@type": "Person",
                "name": self.owner.display_name,
            },
            "itemReviewed": self.item.to_schema_org(),
        }
        if hasattr(self, "rating_grade") and self.rating_grade:
            data["reviewRating"] = {
                "@type": "Rating",
                "ratingValue": self.rating_grade,
                "bestRating": 10,
            }
        return data

    def to_schema_org_json(self):
        return json_ld_dumps(self.to_schema_org())
