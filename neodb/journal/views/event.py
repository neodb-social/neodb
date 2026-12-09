import hashlib
import logging
import secrets
from datetime import timedelta
from typing import Any

import httpx
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import QuerySet
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.cache import patch_cache_control
from django.views.decorators.http import require_http_methods

from catalog.models import Item, Place
from catalog.models.place_events import area_venues
from catalog.models.place_map import PlaceMap
from common.models import SiteConfig
from common.sentry import record_activity
from common.utils import AuthedHttpRequest, get_uuid_or_404
from takahe.utils import Takahe
from users.models import APIdentity, Preference, User

from ..forms import EventForm, post_language_initial
from ..ical import ICAL_MEDIA_TYPE, calendar
from ..models import Event, q_piece_visible_to_user, zone_of
from ..models.atproto import RSVP_NSID
from ..models.attending import calendar_entries, event_entries
from ..models.common import prefetch_pieces_for_posts
from ..models.event import ends_bound
from .article import _parse_tags

logger = logging.getLogger(__name__)

# the count of answers on the Atmosphere is asked for at most this often
ATMOSPHERE_CACHE_TTL = 900
ATMOSPHERE_FAILURE_TTL = 300
# httpx bounds each phase, not the whole call: at most 5 s together
ATMOSPHERE_TIMEOUT = httpx.Timeout(2.0, connect=1.0, write=1.0, pool=1.0)
# one view of an event asks at a time; the others show nothing meanwhile
ATMOSPHERE_LOCK_TTL = 10
_ATMOSPHERE_KEY = "event_atmosphere:"


def constellation_url() -> str:
    return (SiteConfig.system.constellation_url or "").rstrip("/")


def atmosphere_answer_total(uri: str) -> int | None:
    """How many ``community.lexicon.calendar.rsvp`` records in any
    repository point at the event record ``uri``, by the Constellation
    backlink index; None when it is off or does not answer. Only the
    ``at://`` uri of a public record is sent."""
    base = constellation_url()
    if not base:
        return None
    key = _ATMOSPHERE_KEY + hashlib.sha256(uri.encode()).hexdigest()
    cached = cache.get(key)
    if cached is not None:
        return cached if cached >= 0 else None
    lock = key + ":lock"
    if not cache.add(lock, 1, ATMOSPHERE_LOCK_TTL):
        return None
    total = None
    try:
        response = httpx.get(
            f"{base}/xrpc/blue.microcosm.links.getBacklinksCount",
            params={"subject": uri, "source": f"{RSVP_NSID}:subject.uri"},
            headers={
                "User-Agent": settings.NEODB_USER_AGENT,
                "Accept": "application/json",
            },
            timeout=ATMOSPHERE_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        # {"total": n} as it answers; the page does not document the shape
        value = data.get("total", data.get("count"))
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            total = value
    except Exception as e:
        logger.warning(f"Constellation count of {uri} error {e}")
    # a failure is kept too, so that an index that is down does not hold
    # every page view for the timeout
    if total is None:
        cache.set(key, -1, ATMOSPHERE_FAILURE_TTL)
    else:
        cache.set(key, total, ATMOSPHERE_CACHE_TTL)
    cache.delete(lock)
    return total


def default_time_zone(request: HttpRequest) -> str:
    """The zone the browser told, else the zone of the site."""
    detected = request.session.get("detected_tz")
    if isinstance(detected, str) and zone_of(detected):
        return detected
    return settings.TIME_ZONE if zone_of(settings.TIME_ZONE) else "UTC"


def _live_item(uuid: str | None) -> Item | None:
    item = Item.get_by_url(uuid, resolve_merge=True) if uuid else None
    return item if item is not None and not item.is_deleted else None


def _initial(request: AuthedHttpRequest, event: Event | None) -> dict[str, Any]:
    user = request.user
    if event is None:
        place = _live_item(request.GET.get("place"))
        item = _live_item(request.GET.get("item"))
        return {
            "timezone": default_time_zone(request),
            "visibility": user.preference.default_visibility,
            "language": post_language_initial(user),
            "share_to_mastodon": user.preference.mastodon_default_repost,
            "rsvp_enabled": True,
            "related_item": item.absolute_url
            if item and not isinstance(item, Place)
            else "",
            "_place": place if isinstance(place, Place) else None,
        }
    start, end = event.local_start, event.local_end
    initial: dict[str, Any] = {
        "title": event.title,
        "body": event.body,
        "start_date": start.date(),
        "start_clock": None if event.all_day else start.time(),
        "end_date": event.last_date if end else None,
        "end_clock": end.time() if end and not event.all_day else None,
        "all_day": event.all_day,
        "timezone": event.timezone,
        "status": event.status,
        "location_name": event.location_name,
        "address": event.address,
        "online_url": event.online_url,
        "related_item": event.related_item.absolute_url if event.related_item else "",
        "cover": event.cover,
        "tags": ", ".join(event.normalized_tags),
        "visibility": event.visibility,
        "language": post_language_initial(user, event),
        "share_to_mastodon": False,
        "rsvp_enabled": event.rsvp_enabled,
        "invitees": " ".join(
            f"@{i.handle}"
            for i in event.invitees.filter(deleted__isnull=True).order_by(
                "username", "domain_name"
            )
        ),
        "_place": event.shown_place,
    }
    return initial


@login_required
@require_http_methods(["GET", "POST"])
def event_edit(
    request: AuthedHttpRequest, event_uuid: str | None = None
) -> HttpResponse:
    event = None
    if event_uuid:
        event = get_object_or_404(Event, uid=get_uuid_or_404(event_uuid))
        if not event.local or not event.is_editable_by(request.user):
            raise PermissionDenied(_("Insufficient permission"))
    initial = _initial(request, event)
    place = initial.pop("_place")
    if request.method == "GET":
        form = EventForm(initial=initial, owner=request.user.identity)
        return render(
            request,
            "event_edit.html",
            {"form": form, "event": event, "place": place},
        )
    form = EventForm(
        request.POST,
        request.FILES,
        initial=initial,
        owner=request.user.identity,
        invited=list(event.invitees.filter(deleted__isnull=True)) if event else [],
    )
    if not form.is_valid():
        return render(
            request,
            "event_edit.html",
            {
                "form": form,
                "event": event,
                "place": _live_item(request.POST.get("place")) or place,
            },
            status=400,
        )
    data = form.cleaned_data
    language = data["language"]
    if language is None:
        language = event.language if event else request.user.language
    try:
        event = Event.update_local_event(
            request.user.identity,
            title=data["title"],
            body=data["body"],
            start_time=data["start_time"],
            end_time=data["end_time"],
            timezone=data["timezone"],
            all_day=data["all_day"],
            status=data["status"],
            place=data["place"],
            location_name=data["location_name"],
            address=data["address"],
            online_url=data["online_url"],
            related_item=data["related_item"],
            visibility=data["visibility"],
            language=language or "",
            tags=_parse_tags(data["tags"]),
            # without an upload the form gives back the initial cover
            cover=data["cover"] if "cover" in request.FILES else None,
            remove_cover=data["remove_cover"],
            event=event,
            share_to_mastodon=data["share_to_mastodon"],
            rsvp_enabled=data["rsvp_enabled"],
            invitees=data.get("invitees"),
        )
    except ValidationError as e:
        form.add_error(None, e)
        return render(
            request,
            "event_edit.html",
            {"form": form, "event": event, "place": data.get("place")},
            status=400,
        )
    record_activity("event", "web")
    return redirect(event.url)


def _shows_body(event: Event, viewer: User | None) -> bool:
    # as event.html: a guest sees the text of an organizer who allows it
    return viewer is not None or event.owner.anonymous_viewable


@require_http_methods(["GET", "HEAD"])
def event_retrieve(request: HttpRequest, event_uuid: str) -> HttpResponse:
    event = get_object_or_404(
        Event.objects.select_related("owner", "place"),
        uid=get_uuid_or_404(event_uuid),
    )
    viewer = request.user if isinstance(request.user, User) else None
    if not event.is_visible_to(viewer):
        raise PermissionDenied(_("Insufficient permission"))
    if request.method == "HEAD":
        return HttpResponse()
    # the zone of the viewer only when the browser told it, else the site
    # default would pass for it
    zone = (
        timezone.get_current_timezone()
        if getattr(request, "timezone_active", False)
        else None
    )
    identity = viewer.identity if viewer else None
    # only to a viewer who is shown the text of the event
    ref = event.atproto_record_ref if _shows_body(event, viewer) else None
    return render(
        request,
        "event.html",
        {
            "event": event,
            "when": event.when_text(zone),
            "attendees": event.attendees(identity),
            "invited": event.invited(identity),
            "atmo_rsvp_url": Event.atmo_rsvp_url(ref),
            "atmosphere": bool(constellation_url()) and ref is not None,
            "place_map": PlaceMap.of_linked_place(event.shown_place),
        },
    )


@require_http_methods(["GET"])
def event_atmosphere(request: HttpRequest, event_uuid: str) -> HttpResponse:
    """The line of the event page that tells how many answers to the event
    the Atmosphere holds, those of members here with a record included;
    loaded after the page, and empty without a record or a count."""
    event = get_object_or_404(
        Event.objects.select_related("owner"), uid=get_uuid_or_404(event_uuid)
    )
    viewer = request.user if isinstance(request.user, User) else None
    if not event.is_visible_to(viewer):
        raise PermissionDenied(_("Insufficient permission"))
    ref = event.atproto_record_ref if _shows_body(event, viewer) else None
    total = atmosphere_answer_total(ref["uri"]) if ref else None
    return render(
        request,
        "_event_atmosphere.html",
        {"count": total or 0, "url": Event.atmo_rsvp_url(ref)},
    )


@login_required
@require_http_methods(["POST"])
def event_cancel(request: AuthedHttpRequest, event_uuid: str) -> HttpResponse:
    event = get_object_or_404(Event, uid=get_uuid_or_404(event_uuid))
    if not event.local or not event.is_editable_by(request.user):
        raise PermissionDenied(_("Insufficient permission"))
    event.cancel()
    record_activity("event_cancel", "web")
    return redirect(event.url)


# a feed lists events to come, then those that ended at most FEED_PAST ago
FEED_PAST = timedelta(days=90)
FEED_LIMIT = 200
FEED_PAST_LIMIT = 50
FEED_MAX_AGE = 900


def _ics_response(
    text: str, filename: str, public_max_age: int | None = None
) -> HttpResponse:
    response = HttpResponse(text, content_type=ICAL_MEDIA_TYPE)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    if public_max_age:
        # calendar clients poll a feed; the same for every viewer
        patch_cache_control(response, public=True, max_age=public_max_age)
    return response


def _public_feed(events: QuerySet[Event]) -> list[Event]:
    """Public events only, as an anonymous viewer sees them: a feed takes
    no token. Those to come first, so that old ones never crowd them out."""
    now = timezone.now()
    public = (
        events.filter(q_piece_visible_to_user(None))  # pyrefly: ignore[bad-argument-type]
        .annotate(ends=ends_bound())
        .select_related("owner", "place")
    )
    return [
        *public.filter(ends__gt=now).order_by("start_time", "pk")[:FEED_LIMIT],
        *public.filter(ends__lte=now, ends__gte=now - FEED_PAST).order_by(
            "-start_time", "-pk"
        )[:FEED_PAST_LIMIT],
    ]


@require_http_methods(["GET", "HEAD"])
def event_ics(request: HttpRequest, event_uuid: str) -> HttpResponse:
    event = get_object_or_404(
        Event.objects.select_related("owner", "place"),
        uid=get_uuid_or_404(event_uuid),
    )
    viewer = request.user if isinstance(request.user, User) else None
    if not event.is_visible_to(viewer):
        raise PermissionDenied(_("Insufficient permission"))
    return _ics_response(calendar([event]), f"event-{event.uuid}.ics")


@require_http_methods(["GET", "HEAD"])
def place_events_ics(request: HttpRequest, place_uuid: str) -> HttpResponse:
    place = Item.get_by_url(place_uuid, resolve_merge=True)
    if not isinstance(place, Place) or place.is_deleted:
        raise Http404(_("Item not found"))
    venues = area_venues(place)
    events = _public_feed(Event.objects.filter(place_id__in=list(venues)))
    return _ics_response(
        calendar(events, place.display_title),
        f"place-{place.uuid}.ics",
        FEED_MAX_AGE,
    )


@require_http_methods(["GET", "HEAD"])
def user_events_ics(request: HttpRequest, user_name: str) -> HttpResponse:
    try:
        owner = APIdentity.get_by_handle(user_name)
    except APIdentity.DoesNotExist:
        raise Http404(_("User not found"))
    if not owner.local or not owner.anonymous_viewable:
        raise Http404(_("User not found"))
    events = _public_feed(Event.objects.filter(owner=owner))
    return _ics_response(
        calendar(events, owner.display_name or owner.username or ""),
        f"events-{owner.username}.ics",
        FEED_MAX_AGE,
    )


MY_EVENTS_PAGE_SIZE = 20
# events in a private calendar feed, those to come first
PRIVATE_FEED_LIMIT = 500


@login_required
@require_http_methods(["GET"])
def my_events(request: AuthedHttpRequest) -> HttpResponse:
    """The events the member organizes or answered going or maybe to, those
    to come or those past, with the link of its private calendar feed."""
    identity = request.user.identity
    past = request.GET.get("tab") == "past"
    upcoming, over = event_entries(identity)
    page = Paginator(over if past else upcoming, MY_EVENTS_PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    entries = list(page.object_list)
    posts = {p.pk: p for p in Takahe.get_posts([e.post_id for e in entries])}
    rows = [
        {"post": posts[e.post_id], "answer": e.answer, "pending": e.pending}
        for e in entries
        if e.post_id in posts
    ]
    shown = [r["post"] for r in rows]
    prefetch_pieces_for_posts(shown, identity)
    Takahe.prefetch_interaction_flags(shown, identity.pk)
    token = request.user.preference.calendar_token
    return render(
        request,
        "my_events.html",
        {
            "rows": rows,
            "page": page,
            "past": past,
            "calendar_url": request.build_absolute_uri(
                reverse("journal:private_events_ics", args=[token])
            )
            if token
            else None,
        },
    )


@login_required
@require_http_methods(["POST"])
def calendar_link(request: AuthedHttpRequest) -> HttpResponse:
    """Makes the secret link of the member's private calendar feed, or a new
    one in place of the old, which then stops working."""
    preference = request.user.preference
    if request.POST.get("reset") or not preference.calendar_token:
        preference.calendar_token = secrets.token_urlsafe(32)
        preference.save(update_fields=["calendar_token"])
    return redirect(reverse("journal:my_events"))


@require_http_methods(["GET", "HEAD"])
def private_events_ics(request: HttpRequest, token: str) -> HttpResponse:
    """The private calendar feed of a member, by its secret link: the events
    it organizes, of every visibility, and those it answered going or maybe
    to. A link that is not one gives the same 404 as any missing page."""
    preference = (
        Preference.objects.filter(calendar_token=token).select_related("user").first()
        if token
        else None
    )
    user = preference.user if preference else None
    identity = user.identity if user and user.is_active else None
    if identity is None or identity.deleted:
        raise Http404()
    upcoming, past = event_entries(identity)
    entries = [*upcoming, *past][:PRIVATE_FEED_LIMIT]
    response = _ics_response(
        calendar(
            calendar_entries(entries),
            identity.display_name or identity.username or "",
        ),
        "events.ics",
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
