from datetime import datetime, time
from typing import Any

from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.http import HttpRequest
from ninja import Field, File, Schema, Status
from ninja.files import UploadedFile
from ninja.pagination import paginate

from catalog.models import Item, ItemSchema, Place, PlaceRefSchema
from common.api import (
    NOT_FOUND,
    OK,
    OptionalOAuthAccessTokenAuth,
    PageNumberPagination,
    Result,
    api,
)
from common.sentry import record_activity
from takahe.utils import Takahe
from users.apis import UserIdentitySchema
from users.models import APIdentity

from ..models import Event, EventStatus, local_times, q_piece_visible_to_user, zone_of
from ..models.common import prefetch_latest_posts
from .article import cover_from_upload
from .checkin import prefetch_for_item_schema


class EventSchema(Schema):
    id: str = Field(alias="absolute_url")
    uuid: str
    url: str
    api_url: str
    visibility: int = Field(ge=0, le=2)
    post_id: int | None = Field(alias="latest_post_id")
    owner: UserIdentitySchema
    created_time: datetime
    title: str
    content: str = Field(alias="body")
    html_content: str
    start_time: datetime = Field(
        description="for an all-day event, midnight of its first day in its zone"
    )
    end_time: datetime | None = Field(
        None,
        description="for an all-day event, midnight of its last day in its zone",
    )
    timezone: str
    all_day: bool
    status: str
    place: PlaceRefSchema | None = Field(None, alias="shown_place")
    location_name: str
    address: str
    online_url: str
    related_item: ItemSchema | None = Field(None, alias="shown_related_item")
    language: str
    tags: list[str] = Field(alias="normalized_tags")
    cover_image_url: str | None = None
    sequence: int

    # an all-day event has its first and last day, as the input takes them
    @staticmethod
    def resolve_start_time(obj: Event) -> datetime:
        if obj.all_day:
            return datetime.combine(obj.first_date, time(0), obj.zone)
        return obj.start_time

    @staticmethod
    def resolve_end_time(obj: Event) -> datetime | None:
        if obj.all_day:
            return datetime.combine(obj.last_date, time(0), obj.zone)
        return obj.end_time


class EventInSchema(Schema):
    title: str = Field(max_length=500)
    content: str = ""
    start_time: datetime = Field(
        description="a time without an offset is read in the zone of the event; for an all-day event only the date as written counts"
    )
    end_time: datetime | None = Field(
        None,
        description="after start_time; for an all-day event, its last day: only the date as written counts",
    )
    timezone: str = Field(
        max_length=64, description="IANA name of the zone of the event"
    )
    all_day: bool = False
    status: str = Field(
        EventStatus.CONFIRMED, description="confirmed, tentative or cancelled"
    )
    place_uuid: str | None = Field(None, description="uuid of a place in the catalog")
    location_name: str = Field("", max_length=500)
    address: str = Field("", max_length=1000)
    online_url: str = Field("", max_length=1000)
    related_item_uuid: str | None = Field(
        None, description="uuid of the catalog item the event is about, not a place"
    )
    visibility: int = Field(ge=0, le=2)
    language: str = Field("", max_length=8)
    tags: list[str] = []
    post_to_fediverse: bool = False


class EventPageNumberPagination(PageNumberPagination):
    """Pagination that batch-loads what EventSchema reads after slicing."""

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
            events = list(data)
            prefetch_latest_posts(events)
            Takahe.prefetch_takahe_identities([e.owner for e in events])
            # polymorphic, so not by select_related, which gives base items
            ids = {e.related_item_id for e in events if e.related_item_id}
            items = {i.pk: i for i in Item.objects.filter(pk__in=ids)}
            for e in events:
                if item := items.get(e.related_item_id):
                    e.related_item = item
            prefetch_for_item_schema(list(items.values()))
        return val


def _live_item(uuid: str | None) -> Item | None:
    item = Item.get_by_url(uuid, resolve_merge=True) if uuid else None
    return item if item is not None and not item.is_deleted else None


def _save(
    request: HttpRequest, owner: APIdentity, e_in: EventInSchema, event: Event | None
) -> Event | Status:
    zone = zone_of(e_in.timezone)
    if zone is None:
        return Status(400, {"message": "Unknown time zone"})
    place = None
    if e_in.place_uuid:
        place = _live_item(e_in.place_uuid)
        if not isinstance(place, Place):
            return Status(400, {"message": "Place not found"})
    related = None
    if e_in.related_item_uuid:
        related = _live_item(e_in.related_item_uuid)
        if related is None:
            return Status(400, {"message": "Related item not found"})
    start = e_in.start_time
    end = e_in.end_time
    if start.tzinfo is None:
        start = start.replace(tzinfo=zone)
    if end is not None and end.tzinfo is None:
        end = end.replace(tzinfo=zone)
    try:
        if e_in.all_day:
            # the dates as written, whatever offset comes with them
            start, end = local_times(
                start.date(), None, end.date() if end else None, None, zone, True
            )
        return Event.update_local_event(
            owner,
            title=e_in.title,
            body=e_in.content,
            start_time=start,
            end_time=end,
            timezone=e_in.timezone,
            all_day=e_in.all_day,
            status=e_in.status,
            place=place,
            location_name=e_in.location_name,
            address=e_in.address,
            online_url=e_in.online_url,
            related_item=related,
            visibility=e_in.visibility,
            language=e_in.language or request.user.language,  # type: ignore
            tags=e_in.tags,
            event=event,
            share_to_mastodon=e_in.post_to_fediverse,
            application_id=getattr(request, "application_id", None),
        )
    except ValidationError as e:
        return Status(400, {"message": " ".join(e.messages)})


@api.get(
    "/me/event/",
    response={200: list[EventSchema], 401: Result, 403: Result},
    tags=["event"],
)
@paginate(EventPageNumberPagination)
def list_events(request):
    """
    Get events organized by current user, the latest start first
    """
    return (
        Event.objects.filter(owner=request.user.identity)
        .select_related("owner", "place")
        .order_by("-start_time", "-pk")
    )


@api.get(
    "/me/event/{event_uuid}",
    response={200: EventSchema, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def get_user_event(request, event_uuid: str):
    """
    Get an event organized by current user by its uuid
    """
    e = Event.get_by_url_and_owner(event_uuid, request.user.identity.pk)
    if not e:
        return NOT_FOUND
    return e


@api.post(
    "/me/event/",
    response={200: EventSchema, 400: Result, 401: Result, 403: Result},
    tags=["event"],
)
def create_event(request, e_in: EventInSchema):
    """
    Create an event of current user.

    `title`, `start_time`, `timezone` and `visibility` are required. The place
    is a catalog place (`place_uuid`), or a venue as text (`location_name` and
    `address`); `online_url`, an http or https URL, can come with either. For
    an all-day event, `start_time` and `end_time` give its first and last day:
    only the dates as written count, and the event ends at the end of the last
    day. The response gives them as midnight of those days in the event zone,
    so that they can be sent back unchanged. The cover has its own endpoint.
    """
    r = _save(request, request.user.identity, e_in, None)
    if isinstance(r, Event):
        record_activity("event", "api")
    return r


@api.put(
    "/me/event/{event_uuid}",
    response={200: EventSchema, 400: Result, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def update_event(request, event_uuid: str, e_in: EventInSchema):
    """
    Update an event of current user. Followers who have it get the change.
    """
    event = Event.get_by_url_and_owner(event_uuid, request.user.identity.pk)
    if not event or not event.local:
        return NOT_FOUND
    r = _save(request, request.user.identity, e_in, event)
    if isinstance(r, Event):
        record_activity("event", "api")
    return r


@api.put(
    "/me/event/{event_uuid}/cover",
    response={200: EventSchema, 400: Result, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def set_event_cover(request, event_uuid: str, cover: File[UploadedFile]):
    """
    Set the cover image of an event of current user.

    Send the image as `multipart/form-data` with a `cover` file field; it must
    be a valid image no larger than 5MB. The old image is deleted.
    """
    event = Event.get_by_url_and_owner(event_uuid, request.user.identity.pk)
    if not event or not event.local:
        return NOT_FOUND
    f = cover_from_upload(cover)
    if isinstance(f, str):
        return Status(400, {"message": f})
    event.set_cover(f, getattr(request, "application_id", None))
    record_activity("event", "api")
    return event


@api.delete(
    "/me/event/{event_uuid}/cover",
    response={200: EventSchema, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def remove_event_cover(request, event_uuid: str):
    """
    Remove the cover image of an event of current user, and delete the file.
    """
    event = Event.get_by_url_and_owner(event_uuid, request.user.identity.pk)
    if not event or not event.local:
        return NOT_FOUND
    event.set_cover(None, getattr(request, "application_id", None))
    record_activity("event", "api")
    return event


@api.post(
    "/me/event/{event_uuid}/cancel",
    response={200: EventSchema, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def cancel_event(request, event_uuid: str):
    """
    Cancel an event of current user. It keeps its data and stays visible.
    """
    event = Event.get_by_url_and_owner(event_uuid, request.user.identity.pk)
    if not event or not event.local:
        return NOT_FOUND
    event.cancel()
    record_activity("event", "api")
    return event


@api.delete(
    "/me/event/{event_uuid}",
    response={200: Result, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def delete_event(request, event_uuid: str):
    """
    Delete an event of current user.
    """
    event = Event.get_by_url_and_owner(event_uuid, request.user.identity.pk)
    if not event:
        return NOT_FOUND
    event.delete()
    return OK


@api.get(
    "/event/{event_uuid}",
    response={200: EventSchema, 401: Result, 403: Result, 404: Result},
    tags=["event"],
    auth=OptionalOAuthAccessTokenAuth(),
)
def get_event(request, event_uuid: str):
    """
    Get an event by its uuid, if the requesting user may see it.
    """
    e = Event.get_by_url(event_uuid)
    if not e:
        return Status(404, {"message": "Event not found"})
    if not e.is_visible_to(request.user):
        return Status(403, {"message": "Permission denied"})
    return e


@api.get(
    "/place/{place_uuid}/event/",
    response={200: list[EventSchema], 401: Result, 403: Result, 404: Result},
    tags=["event"],
    auth=OptionalOAuthAccessTokenAuth(),
)
@paginate(EventPageNumberPagination)
def list_events_at_place(request, place_uuid: str):
    """
    Get the events at a place that the requesting user may see, the latest
    start first
    """
    place = _live_item(place_uuid)
    if not isinstance(place, Place):
        return Event.objects.none()
    return (
        Event.objects.filter(place=place)
        .filter(q_piece_visible_to_user(request.user))
        .select_related("owner", "place")
        .order_by("-start_time", "-pk")
    )
