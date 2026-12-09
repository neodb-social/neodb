"""Places near a point: the "Nearby" section and page of a place, and the
places near the browser on the nearby page.

A member's position never goes in the address of a page: "Near me" posts it,
and the answer is swapped into the page. It is not stored.
"""

from functools import partial
from typing import Any

from django.core.exceptions import BadRequest
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from common.utils import get_uuid_or_404
from journal.models import Event
from users.models import User

from ..models import Place, PlaceEvents
from ..models.place import (
    NEARBY_LIMIT_MAX,
    NEARBY_RADIUS_MAX_M,
    POINT_KINDS,
    parse_nearby,
)
from ..models.place_map import PlaceMap

# the "Nearby" section of a place page
NEARBY_SECTION_RADIUS_M = 2000
NEARBY_SECTION_LIMIT = 8
# the nearby pages
NEARBY_PAGE_RADIUS_M = 2000
NEARBY_RADIUS_CHOICES = [500, 1000, 2000, 5000, 10_000, 50_000]
# the widest radius for a visitor who is not logged in
NEARBY_GUEST_RADIUS_MAX_M = 10_000
# events on now, and events to come, shown on a nearby page
NEARBY_EVENTS_SHOWN = 50

__all__ = [
    "place_nearby",
    "place_nearby_results",
    "place_nearby_of",
    "place_nearby_section",
]


def _viewer(request: HttpRequest) -> User | None:
    return request.user if isinstance(request.user, User) else None


def _radius_max(request: HttpRequest) -> float:
    if _viewer(request) is None:
        return NEARBY_GUEST_RADIUS_MAX_M
    return NEARBY_RADIUS_MAX_M


def _radius_choices(request: HttpRequest) -> list[int]:
    top = _radius_max(request)
    return [r for r in NEARBY_RADIUS_CHOICES if r <= top]


def _parse(
    request: HttpRequest,
    latitude: str | None,
    longitude: str | None,
    radius: str | None,
) -> tuple[float, float, float]:
    try:
        lat, lon, r, _limit = parse_nearby(
            latitude, longitude, radius, None, NEARBY_PAGE_RADIUS_M, NEARBY_LIMIT_MAX
        )
    except ValueError:
        raise BadRequest(_("Invalid parameter"))
    return lat, lon, min(r, _radius_max(request))


def _nearby(
    request: HttpRequest,
    lat: float,
    lon: float,
    radius: float,
    home: Place | None = None,
) -> dict[str, Any]:
    """Places, and events on now and to come, near a point; ``home`` is the
    place the point comes from, whose events count as near."""
    places = Place.nearby(
        lat,
        lon,
        radius,
        NEARBY_LIMIT_MAX,
        exclude_pk=home.pk if home else None,
        kinds=POINT_KINDS,
    )
    venues = {p.pk: p for p in places}
    if home:
        venues[home.pk] = home
    events = PlaceEvents.at_venues(
        venues,
        member_events=partial(Event.visible_at, viewer=_viewer(request)),
    )
    shown = [home, *places] if home else places
    return {
        "radius": radius,
        "places": places,
        "on_now": events.on_now[:NEARBY_EVENTS_SHOWN],
        "on_now_count": len(events.on_now),
        "upcoming": events.upcoming[:NEARBY_EVENTS_SHOWN],
        "upcoming_count": len(events.upcoming),
        "place_map": PlaceMap.of_places(shown, _("Map of places nearby")),
    }


@require_http_methods(["GET", "HEAD"])
def place_nearby(request: HttpRequest) -> HttpResponse:
    """The "Near me" page: its results come by POST, see place_nearby_results."""
    if {"lat", "lon"} & set(request.GET):
        # a typed position is not used, and is not echoed in the page
        return redirect(reverse("catalog:place_nearby"))
    if request.method == "HEAD":
        return HttpResponse()
    return render(request, "place_nearby.html", {})


@require_http_methods(["POST"])
def place_nearby_results(request: HttpRequest) -> HttpResponse:
    """What is near the position the browser posts, for the nearby page; the
    radius buttons post the same position again."""
    lat, lon, radius = _parse(
        request,
        request.POST.get("lat"),
        request.POST.get("lon"),
        request.POST.get("radius"),
    )
    context = _nearby(request, lat, lon, radius)
    context["radius_links"] = [(r, None, r == radius) for r in _radius_choices(request)]
    # its map never loads without a press, as it shows where the member is
    context["manual_map"] = True
    return render(request, "_place_nearby_results.html", context)


@require_http_methods(["GET", "HEAD"])
def place_nearby_of(request: HttpRequest, item_uuid: str) -> HttpResponse:
    """What is near a place of the catalog, whose point is public."""
    place = get_object_or_404(Place, uid=get_uuid_or_404(item_uuid))
    if place.merged_to_item_id:
        final = place.final_item
        if not isinstance(final, Place) or final.is_deleted:
            raise Http404
        return redirect(reverse("catalog:place_nearby_of", args=[final.uuid]))
    lat, lon = place.latitude, place.longitude
    if place.is_deleted or lat is None or lon is None:
        raise Http404
    _lat, _lon, radius = _parse(
        request, str(lat), str(lon), request.GET.get("radius") or None
    )
    if request.method == "HEAD":
        return HttpResponse()
    context = _nearby(request, lat, lon, radius, home=place)
    url = reverse("catalog:place_nearby_of", args=[place.uuid])
    context["radius_links"] = [
        (r, f"{url}?radius={r}", r == radius) for r in _radius_choices(request)
    ]
    context["center"] = place
    return render(request, "place_nearby.html", context)


@require_http_methods(["GET"])
def place_nearby_section(request: HttpRequest, item_uuid: str) -> HttpResponse:
    """The nearest other places of a place page, loaded after the page."""
    place = get_object_or_404(Place, uid=get_uuid_or_404(item_uuid))
    if place.is_deleted or place.merged_to_item_id:
        raise Http404
    lat, lon = place.latitude, place.longitude
    if lat is None or lon is None:
        return HttpResponse("")
    places = Place.nearby(
        lat,
        lon,
        NEARBY_SECTION_RADIUS_M,
        NEARBY_SECTION_LIMIT,
        exclude_pk=place.pk,
        kinds=POINT_KINDS,
    )
    return render(
        request,
        "_place_nearby.html",
        {
            "places": places,
            "more_url": reverse("catalog:place_nearby_of", args=[place.uuid]),
        },
    )
