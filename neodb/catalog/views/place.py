"""Places near a point: the nearby page and the "Nearby" section of a place.

The position is in the address of the page and nowhere else: it is not
stored, and it is not logged beyond the access log of the web server.
"""

from functools import partial
from urllib.parse import urlencode

from django.core.exceptions import BadRequest
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from common.utils import get_uuid_or_404
from journal.models import Event
from users.models import User

from ..models import Place, PlaceEvents
from ..models.place import NEARBY_LIMIT_MAX, parse_nearby
from ..models.place_map import PlaceMap

# the "Nearby" section of a place page
NEARBY_SECTION_RADIUS_M = 2000
NEARBY_SECTION_LIMIT = 8
# the nearby page
NEARBY_PAGE_RADIUS_M = 2000
NEARBY_RADIUS_CHOICES = [500, 1000, 2000, 5000, 10_000, 50_000]
# events on now, and events to come, shown on the nearby page
NEARBY_EVENTS_SHOWN = 50

__all__ = ["place_nearby", "place_nearby_section", "nearby_url"]


def _coordinate(value: float) -> str:
    return f"{value:.7f}".rstrip("0").rstrip(".")


def nearby_url(latitude: float, longitude: float, radius: float | None = None) -> str:
    params = {"lat": _coordinate(latitude), "lon": _coordinate(longitude)}
    if radius:
        params["radius"] = f"{radius:g}"
    return f"{reverse('catalog:place_nearby')}?{urlencode(params)}"


@require_http_methods(["GET", "HEAD"])
def place_nearby(request: HttpRequest) -> HttpResponse:
    """Places, events and exhibitions near the point of the query string."""
    params = request.GET
    # the login link of the header leaves the position out
    context: dict = {"login_next": reverse("catalog:place_nearby")}
    if params.get("lat") or params.get("lon"):
        try:
            lat, lon, radius, _limit = parse_nearby(
                params.get("lat"),
                params.get("lon"),
                params.get("radius"),
                None,
                NEARBY_PAGE_RADIUS_M,
                NEARBY_LIMIT_MAX,
            )
        except ValueError:
            raise BadRequest(_("Invalid parameter"))
        if request.method == "HEAD":
            return _no_referrer(HttpResponse())
        places = Place.nearby(lat, lon, radius, NEARBY_LIMIT_MAX)
        viewer = request.user if isinstance(request.user, User) else None
        events = PlaceEvents.at_venues(
            {p.pk: p for p in places},
            member_events=partial(Event.visible_at, viewer=viewer),
        )
        context.update(
            {
                "position": True,
                "radius": radius,
                "places": places,
                "on_now": events.on_now[:NEARBY_EVENTS_SHOWN],
                "on_now_count": len(events.on_now),
                "upcoming": events.upcoming[:NEARBY_EVENTS_SHOWN],
                "upcoming_count": len(events.upcoming),
                "place_map": PlaceMap.of_places(places, _("Map of places nearby")),
                "radius_links": [
                    (r, nearby_url(lat, lon, r), r == radius)
                    for r in NEARBY_RADIUS_CHOICES
                ],
            }
        )
    if request.method == "HEAD":
        return _no_referrer(HttpResponse())
    return _no_referrer(render(request, "place_nearby.html", context))


def _no_referrer(response: HttpResponse) -> HttpResponse:
    # a link or request from the nearby page tells no one its address, which
    # holds the position
    response["Referrer-Policy"] = "no-referrer"
    return response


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
        lat, lon, NEARBY_SECTION_RADIUS_M, NEARBY_SECTION_LIMIT, exclude_pk=place.pk
    )
    return render(
        request,
        "_place_nearby.html",
        {"places": places, "more_url": nearby_url(lat, lon)},
    )
