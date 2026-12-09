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
from common.utils import AuthedHttpRequest
from takahe.utils import Takahe
from users.apis import UserIdentitySchema
from users.models import APIdentity, User

from ..models import (
    Event,
    EventStatus,
    local_times,
    q_piece_visible_to_user,
    rsvp_refusal,
    zone_of,
)
from ..models.attending import EventEntry, entry_events, event_entries
from ..models.common import prefetch_latest_posts
from .article import cover_from_upload
from .checkin import prefetch_for_item_schema


def _viewer_pk(context: Any) -> int | None:
    user = getattr(context.get("request"), "user", None) if context else None
    return user.identity.pk if isinstance(user, User) else None


class EventWebhookSchema(Schema):
    """An event as a webhook sends it: without the answers, which are no
    change of the event and depend on who asks."""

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
    rsvp_enabled: bool = Field(
        description="whether people may answer; of a peer's event, whether it takes answers from here"
    )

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


class EventSchema(EventWebhookSchema):
    going_count: int = Field(
        description="going, of members here only for an event of a peer"
    )
    maybe_count: int
    my_rsvp: str | None = Field(
        description="the answer of the requesting user: going, maybe or declined"
    )

    @staticmethod
    def resolve_going_count(obj: Event, context: Any) -> int:
        return obj.rsvp_summary(_viewer_pk(context))["going"]

    @staticmethod
    def resolve_maybe_count(obj: Event, context: Any) -> int:
        return obj.rsvp_summary(_viewer_pk(context))["maybe"]

    @staticmethod
    def resolve_my_rsvp(obj: Event, context: Any) -> str | None:
        return obj.rsvp_summary(_viewer_pk(context))["mine"]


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
    rsvp_enabled: bool | None = Field(
        None,
        description="whether people may answer going, maybe or not going; left out, a new event allows it and a changed one keeps what it had",
    )


class RsvpInSchema(Schema):
    answer: str = Field(description="going, maybe or declined")


class RsvpSchema(Schema):
    answer: str | None = Field(description="going, maybe or declined; null if none")
    approval: str | None = Field(
        description="for a peer's event whose organizer approves each one: pending, accepted or rejected"
    )
    going_count: int | None = Field(
        description="null after taking back an answer to an event the user can no longer see"
    )
    maybe_count: int | None


class AttendeeSchema(Schema):
    identity: UserIdentitySchema
    answer: str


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
            user = getattr(request, "user", None)
            viewer = user.identity.pk if isinstance(user, User) else None
            post_ids = [e.latest_post_id for e in events if e.latest_post_id]
            summaries = Takahe.rsvp_summaries(post_ids, viewer)
            for e in events:
                if e.latest_post_id:
                    e._rsvp_summary = summaries[e.latest_post_id]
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
            rsvp_enabled=e_in.rsvp_enabled,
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


class AttendingEventSchema(Schema):
    post_id: int
    uuid: str | None = Field(
        description="for the other event endpoints; null for an event of a peer not kept here"
    )
    url: str = Field(
        description="the event page here, or on the server of a peer's event"
    )
    title: str
    start_time: datetime
    end_time: datetime | None = Field(
        description="for an all-day event, midnight after its last day"
    )
    timezone: str
    all_day: bool
    status: str = Field(description="confirmed, tentative or cancelled")
    local: bool
    organizer: UserIdentitySchema
    my_rsvp: str | None = Field(
        description="going or maybe; null for an event the user organizes"
    )


class AttendingPagination(PageNumberPagination):
    """Pagination of the event entries of a member, which reads the events
    of a page only."""

    def paginate_queryset(
        self,
        queryset: Any,
        pagination: PageNumberPagination.Input,
        request: HttpRequest,
        **params: Any,
    ) -> dict[str, Any]:
        val = super().paginate_queryset(queryset, pagination, request, **params)
        val["data"] = [
            {
                "post_id": post.pk,
                "uuid": event.uuid if kept else None,
                "url": event.absolute_url if kept else post.url or post.object_uri,
                "title": event.title,
                "start_time": event.start_time,
                "end_time": event.end_time,
                "timezone": event.timezone,
                "all_day": event.all_day,
                "status": event.status,
                "local": post.local,
                "organizer": {
                    "username": post.author.handle
                    if not post.author.local
                    else post.author.username,
                    "url": post.author.url,
                    "display_name": post.author.name or post.author.username or "",
                    "avatar": post.author.local_icon_url(),
                },
                "my_rsvp": entry.answer,
            }
            for entry, post, event, kept in entry_events(list(val["data"]))
        ]
        return val


@api.get(
    "/me/event/attending",
    response={200: list[AttendingEventSchema], 401: Result, 403: Result},
    tags=["event"],
)
@paginate(AttendingPagination)
def list_attending_events(
    request: AuthedHttpRequest, past: bool = False
) -> list[EventEntry]:
    """
    Get the events of current user: those it organizes, of every visibility,
    and those it answered going or maybe to, here and on other servers.
    Those not over yet, the soonest first; with `past`, those over, the
    latest first.
    """
    upcoming, over = event_entries(request.user.identity)
    return over if past else upcoming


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


def _rsvp_result(event: Event, identity_pk: int, counts: bool = True) -> dict[str, Any]:
    post_id = event.latest_post_id
    summary = Takahe.rsvp_summaries([post_id], identity_pk)[post_id] if post_id else {}
    return {
        "answer": summary.get("mine"),
        "approval": summary.get("approval"),
        "going_count": summary.get("going", 0) if counts else None,
        "maybe_count": summary.get("maybe", 0) if counts else None,
    }


def _answerable(
    request: AuthedHttpRequest, event_uuid: str, take_back: bool = False
) -> tuple[Event, Any] | Status:
    e = Event.get_by_url(event_uuid)
    if not e:
        return Status(404, {"message": "Event not found"})
    post = e.latest_post
    if not e.is_visible_to(request.user) and not (
        # one who can no longer see the event may still take back an answer
        take_back
        and post is not None
        and Takahe.has_rsvp(post.pk, request.user.identity.pk)
    ):
        return Status(403, {"message": "Permission denied"})
    if post is None:
        return Status(400, {"message": "This event takes no answers"})
    return e, post


@api.post(
    "/event/{event_uuid}/rsvp",
    response={200: RsvpSchema, 400: Result, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def rsvp_event(
    request: AuthedHttpRequest, event_uuid: str, a_in: RsvpInSchema
) -> dict[str, Any] | Status:
    """
    Answer an event: `going`, `maybe` or `declined` (not going). A new answer
    replaces the one before. The organizer does not answer their own event;
    an event that is over or cancelled takes only `declined`. For an event of
    a peer, the answer is sent to its organizer as the peer expects it, and
    `approval` tells whether a Join still waits for the organizer.
    """
    r = _answerable(request, event_uuid)
    if isinstance(r, Status):
        return r
    event, post = r
    identity_pk = request.user.identity.pk
    refusal = rsvp_refusal(post, identity_pk, a_in.answer)
    if refusal:
        return Status(400, {"message": refusal})
    Takahe.set_rsvp(post.pk, identity_pk, a_in.answer)
    record_activity("event_rsvp", "api")
    return _rsvp_result(event, identity_pk)


@api.delete(
    "/event/{event_uuid}/rsvp",
    response={200: RsvpSchema, 400: Result, 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def unrsvp_event(
    request: AuthedHttpRequest, event_uuid: str
) -> dict[str, Any] | Status:
    """
    Take back the answer of the current user to an event, also one the user
    can no longer see; the counts are null then.
    """
    r = _answerable(request, event_uuid, take_back=True)
    if isinstance(r, Status):
        return r
    event, post = r
    identity_pk = request.user.identity.pk
    Takahe.set_rsvp(post.pk, identity_pk, None)
    return _rsvp_result(event, identity_pk, counts=event.is_visible_to(request.user))


@api.get(
    "/event/{event_uuid}/attendees",
    response={200: list[AttendeeSchema], 401: Result, 403: Result, 404: Result},
    tags=["event"],
)
def list_event_attendees(
    request: AuthedHttpRequest, event_uuid: str
) -> list[dict[str, Any]] | Status:
    """
    Who is going and who said maybe, the latest first, for an event the
    requesting user may see; who declined, for its organizer only. Answers
    to an event of a peer are kept by the peer, so the list of one is empty.
    At most 60 people are listed for each answer; the counts are in the
    event.
    """
    e = Event.get_by_url(event_uuid)
    if not e:
        return Status(404, {"message": "Event not found"})
    if not e.is_visible_to(request.user):
        return Status(403, {"message": "Permission denied"})
    return [
        {
            "identity": {
                "username": i.handle if not i.local else i.username,
                "url": i.url,
                "display_name": i.name or i.username or "",
                "avatar": i.local_icon_url(),
            },
            "answer": group["answer"],
        }
        for group in e.attendees(request.user.identity)
        for i in group["identities"]
    ]
