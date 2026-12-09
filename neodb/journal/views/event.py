from typing import Any

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from catalog.models import Item, Place
from common.sentry import record_activity
from common.utils import AuthedHttpRequest, get_uuid_or_404
from users.models import User

from ..forms import EventForm, post_language_initial
from ..models import Event, zone_of
from .article import _parse_tags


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
        form = EventForm(initial=initial)
        return render(
            request,
            "event_edit.html",
            {"form": form, "event": event, "place": place},
        )
    form = EventForm(request.POST, request.FILES, initial=initial)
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
            cover=data.get("cover"),
            event=event,
            share_to_mastodon=data["share_to_mastodon"],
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
    zone = timezone.get_current_timezone()
    return render(
        request,
        "event.html",
        {
            "event": event,
            "when": event.when_text(zone),
            "event_when": event.when_text() if event.shows_other_zone(zone) else "",
            "is_over": event.is_over(),
        },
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
