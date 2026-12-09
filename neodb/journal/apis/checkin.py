import uuid
from datetime import UTC, datetime
from typing import Any

from django.db.models import QuerySet, prefetch_related_objects
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja import Field, Schema, Status
from ninja.pagination import paginate

from catalog.models import Item, ItemSchema, Place
from common.api import (
    NOT_FOUND,
    OK,
    PageNumberPagination,
    RedirectedResult,
    Result,
    api,
    resolve_item_for_read,
    resolve_item_for_write,
)
from common.sentry import record_activity
from takahe.utils import Takahe
from users.apis import UserIdentitySchema
from users.models import APIdentity

from ..models import MAX_CHECKIN_PHOTOS, Attachment, Checkin, Mark, Rating
from ..models.checkin import SHOWN_CHECKIN_ATTR, UNCHANGED, PlaceChange
from ..models.common import prefetch_latest_posts
from .attachment import AttachmentSchema


class CheckinSchema(Schema):
    id: str = Field(alias="absolute_url")
    uuid: str
    url: str
    api_url: str
    post_id: int | None = Field(alias="latest_post_id")
    item: ItemSchema
    related_item: ItemSchema | None = None
    owner: UserIdentitySchema
    content: str
    attachments: list[AttachmentSchema]
    visibility: int = Field(ge=0, le=2)
    created_time: datetime

    @staticmethod
    def resolve_api_url(obj: Checkin) -> str:
        return f"/api/me/checkin/{obj.uuid}"

    @staticmethod
    def resolve_attachments(obj: Checkin) -> list[Attachment]:
        return list(obj.attachment_records.all())


class CheckinInSchema(Schema):
    content: str = ""
    visibility: int = Field(ge=0, le=2)
    created_time: datetime | None = Field(
        None, description="time of the visit; now if empty, never later than now"
    )
    related_item_uuid: str | None = Field(
        None, description="uuid of the catalog item seen at the place"
    )
    attachments: list[str] | None = Field(
        None,
        description=f"uuids of photos uploaded with /api/me/attachment/, up to {MAX_CHECKIN_PHOTOS}; on update, null keeps the photos",
    )
    post_to_fediverse: bool = False


def prefetch_for_item_schema(items: list[Item]) -> None:
    """What ItemSchema reads of items, in a fixed number of queries."""
    if not items:
        return
    prefetch_related_objects(
        items, Item.external_resources_prefetch(), Item.credits_prefetch()
    )
    Item.prefetch_parent_items(items)
    Item.prefetch_edition_works(items)
    Rating.attach_to_items(items)


class CheckinPageNumberPagination(PageNumberPagination):
    """Pagination that batch-loads what CheckinSchema reads after slicing."""

    def paginate_queryset(
        self,
        queryset: QuerySet,
        pagination: PageNumberPagination.Input,
        request: HttpRequest,
        **params: Any,
    ):
        val = super().paginate_queryset(queryset, pagination, request, **params)
        data = val.get("data")
        if data:
            Takahe.prefetch_takahe_identities([c.owner for c in data])
            prefetch_latest_posts(data)
            items = [c.item for c in data] + [
                c.related_item for c in data if c.related_item
            ]
            prefetch_for_item_schema(items)
        return val


def place_input(
    fields_set: set[str], place_uuid: str | None
) -> tuple[PlaceChange, str]:
    """The place of a mark or review input, or an error message."""
    if "place_uuid" not in fields_set:
        return UNCHANGED, ""
    if place_uuid is None:
        return None, ""
    place = Item.get_by_url(place_uuid, resolve_merge=True)
    if not isinstance(place, Place) or place.is_deleted:
        return UNCHANGED, "Place not found"
    return place, ""


def attach_places(sources: list[Any], viewer: Any) -> None:
    """Find the places of marks or reviews in a list, with what ItemSchema
    reads of them, in a fixed number of queries."""
    Checkin.attach_shown(sources, viewer)
    places = [c.item for s in sources if (c := getattr(s, SHOWN_CHECKIN_ATTR, None))]
    prefetch_for_item_schema(places)


def shown_checkin(obj: Any, context: dict[str, Any] | None) -> Checkin | None:
    """The visit of a mark or review in a response, if the viewer may see it.
    With no request, the visit that Checkin.attach_shown found before, else
    only one with the visibility of its source. For a webhook,
    prepare_owner_view finds it for the owner, so the apps of the owner also
    get a private place."""
    source = obj.shelfmember if isinstance(obj, Mark) else obj
    request = (context or {}).get("request")
    return Checkin.shown_for(source, request.user if request else None)


def _visit_time(created_time: datetime | None) -> datetime | None:
    # a time without an offset is UTC, as in the mark API
    if created_time and created_time.tzinfo is None:
        return timezone.make_aware(created_time, UTC)
    return created_time


def _parse_input(
    owner: APIdentity, c_in: CheckinInSchema
) -> tuple[Item | None, list[Attachment] | None, str]:
    """The related item and the photos of the input, or an error message."""
    related_item = None
    if c_in.related_item_uuid:
        related_item = Item.get_by_url(c_in.related_item_uuid, resolve_merge=True)
        if not related_item or related_item.is_deleted:
            return None, None, "Related item not found"
    if c_in.attachments is None:
        return related_item, None, ""
    if len(c_in.attachments) > MAX_CHECKIN_PHOTOS:
        return None, None, f"Up to {MAX_CHECKIN_PHOTOS} attachments"
    try:
        uids = [uuid.UUID(a) for a in c_in.attachments]
    except ValueError:
        return None, None, "Attachment not found"
    found = {a.uid: a for a in Attachment.objects.filter(owner=owner, uid__in=uids)}
    if len(found) != len(set(uids)):
        return None, None, "Attachment not found"
    return related_item, [found[u] for u in dict.fromkeys(uids)], ""


@api.get(
    "/me/checkin/item/{item_uuid}/",
    response={
        200: list[CheckinSchema],
        302: RedirectedResult,
        401: Result,
        403: Result,
        404: Result,
    },
    tags=["checkin"],
)
@paginate(CheckinPageNumberPagination)
def list_checkins_for_item(request, item_uuid: str, response: HttpResponse):
    """
    List check-ins by current user at a place, latest visit first

    Check-ins by others are in `/api/item/{uuid}/posts/?type=checkin`.

    If the item was merged into another one, HTTP 302 is returned.
    """
    item, redirect = resolve_item_for_read(
        item_uuid, "/api/me/checkin/item/{uuid}/", response
    )
    if not item:
        return redirect
    return (
        Checkin.objects.filter(owner=request.user.identity, item=item)
        .select_related("owner")
        .prefetch_related("item", "related_item", "attachment_records")
        .order_by("-created_time")
    )


@api.post(
    "/me/checkin/item/{item_uuid}/",
    response={
        200: CheckinSchema,
        307: RedirectedResult,
        400: Result,
        401: Result,
        403: Result,
        404: Result,
    },
    tags=["checkin"],
)
def add_checkin_for_item(
    request, item_uuid: str, c_in: CheckinInSchema, response: HttpResponse
):
    """
    Check in at a place

    The item must be a place. At the first check-in there, a place which is not
    marked or is on the wishlist shelf goes to the complete shelf.

    If the item was merged into another one, HTTP 307 is returned; repeat the
    request against the returned url.
    """
    item, redirect = resolve_item_for_write(
        item_uuid, "/api/me/checkin/item/{uuid}/", response
    )
    if not item:
        return redirect
    if not isinstance(item, Place):
        return Status(400, {"message": "Only a place can have check-ins"})
    owner = request.user.identity
    related_item, attachments, error = _parse_input(owner, c_in)
    if error:
        return Status(400, {"message": error})
    checkin = Checkin.check_in(
        owner,
        item,
        content=c_in.content,
        visibility=c_in.visibility,
        created_time=_visit_time(c_in.created_time),
        related_item=related_item,
        attachments=attachments,
        share_to_mastodon=c_in.post_to_fediverse,
        application_id=getattr(request, "application_id", None),
    )
    record_activity("checkin", "api")
    return checkin


@api.put(
    "/me/checkin/{checkin_uuid}",
    response={200: CheckinSchema, 400: Result, 401: Result, 403: Result, 404: Result},
    tags=["checkin"],
)
def update_checkin(request, checkin_uuid: str, c_in: CheckinInSchema):
    """
    Update a check-in.
    """
    owner = request.user.identity
    checkin = Checkin.get_by_url_and_owner(checkin_uuid, owner.pk)
    if not checkin:
        return NOT_FOUND
    if checkin.source_id:
        return Status(400, {"message": "Change this place in its mark or review"})
    related_item, attachments, error = _parse_input(owner, c_in)
    if error:
        return Status(400, {"message": error})
    checkin.application_id_when_save = getattr(request, "application_id", None)
    checkin.edit(
        content=c_in.content,
        visibility=c_in.visibility,
        created_time=_visit_time(c_in.created_time),
        related_item=related_item,
        attachments=attachments,
        share_to_mastodon=c_in.post_to_fediverse,
    )
    record_activity("checkin", "api")
    return checkin


@api.delete(
    "/me/checkin/{checkin_uuid}",
    response={200: Result, 401: Result, 403: Result, 404: Result},
    tags=["checkin"],
)
def delete_checkin(request, checkin_uuid: str):
    """
    Delete a check-in and its post. The mark of the place is kept.
    """
    checkin = Checkin.get_by_url_and_owner(checkin_uuid, request.user.identity.pk)
    if not checkin:
        return NOT_FOUND
    checkin.delete()
    return OK
