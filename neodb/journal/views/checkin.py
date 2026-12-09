import json
import logging
from typing import Any

from asgiref.sync import async_to_sync
from django import forms
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import BadRequest
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseRedirect,
    QueryDict,
)
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.views.decorators.vary import vary_on_headers

from catalog.common.downloaders import short_requests
from catalog.common.sites import SiteManager
from catalog.models import Item, ItemCategory, Place
from catalog.models.place import NEARBY_LIMIT_MAX, POINT_KINDS, parse_nearby
from catalog.models.place_map import PlaceMap
from catalog.search import get_fetch_lock, release_fetch_lock, suggest_items
from catalog.templatetags.place_map import distance
from catalog.sites.osm import OpenStreetMap, nominatim_url, photon_url
from common.activitypub import activitypub_media_type, journal_ap_response
from common.sentry import record_activity
from common.utils import AuthedHttpRequest, get_uuid_or_404
from common.validators import get_safe_referer_url
from takahe.auth import resolve_signed_viewer
from users.models import User

from ..forms import VISIBILITY_WIDGET_ATTRS, PostLanguageField, post_language_initial
from ..models import MAX_CHECKIN_PHOTOS, Attachment, Checkin, Piece
from ..models.checkin import UNCHANGED, PlaceChange
from ..models.common import VisibilityType

logger = logging.getLogger(__name__)

PLACE_QUERY_MAX = 100
PLACE_SEARCH_OSM_SIZE = 8
PLACE_SEARCH_CACHE_TTL = 300
# places of the catalog that "Near me" offers, and how far they may be
PLACE_NEAR_SIZE = 8
PLACE_NEAR_RADIUS_M = 2000
# seconds before a member's "Near me" asks OpenStreetMap again
PLACE_NEAR_INTERVAL = 3
# seconds that a pick waits for Nominatim
PLACE_PICK_TIMEOUT = 5


class CheckinForm(forms.Form):
    content = forms.CharField(
        required=False,
        widget=forms.Textarea(
            attrs={"placeholder": gettext_lazy("How was it? (optional)")}
        ),
    )
    visit_time = forms.DateTimeField(
        label=gettext_lazy("Visit time"),
        required=False,
        widget=forms.DateTimeInput(
            format="%Y-%m-%dT%H:%M", attrs={"type": "datetime-local"}
        ),
    )
    visibility = forms.TypedChoiceField(
        label=gettext_lazy("Visibility"),
        initial=0,
        coerce=int,
        choices=VisibilityType.choices,
        widget=forms.Select(attrs=VISIBILITY_WIDGET_ATTRS),
    )
    language = PostLanguageField()
    share_to_mastodon = forms.BooleanField(
        label=gettext_lazy("Crosspost"),
        help_text=gettext_lazy("Crosspost to your connected social networks"),
        initial=False,
        required=False,
    )
    remove_photos = forms.MultipleChoiceField(
        required=False, widget=forms.CheckboxSelectMultiple
    )

    def __init__(self, *args, photos: list[Attachment], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["remove_photos"].choices = [(p.uuid, p.uuid) for p in photos]  # type: ignore


@login_required
@require_http_methods(["GET", "POST"])
def checkin_edit(
    request: AuthedHttpRequest, item_uuid: str, checkin_uuid: str = ""
) -> HttpResponse:
    item = get_object_or_404(Item, uid=get_uuid_or_404(item_uuid))
    # as the mark dialog, this does not follow a merge
    if item.is_deleted or item.merged_to_item_id:
        raise Http404
    if not isinstance(item, Place):
        raise BadRequest(_("Only a place can have check-ins."))
    owner = request.user.identity
    checkin = None
    if checkin_uuid:
        checkin = get_object_or_404(
            Checkin, owner=owner, item=item, uid=get_uuid_or_404(checkin_uuid)
        )
        if checkin.source_id:
            raise BadRequest(_("Change this place in its mark or review."))
    photos = checkin.attachment_list if checkin else []
    preference = request.user.preference
    initial = {
        "content": checkin.content if checkin else "",
        "visit_time": checkin.created_time if checkin else timezone.now(),
        "visibility": checkin.visibility if checkin else preference.default_visibility,
        "language": post_language_initial(request.user, checkin),
        # as in the review editor, only a new check-in crossposts by default
        "share_to_mastodon": False if checkin else preference.mastodon_default_repost,
    }
    form = CheckinForm(request.POST or None, initial=initial, photos=photos)
    context = {
        "item": item,
        "checkin": checkin,
        "form": form,
        "photos": photos,
        "max_photos": MAX_CHECKIN_PHOTOS,
    }
    if request.method == "GET":
        return render(request, "checkin_edit.html", context)
    if not form.is_valid():
        return render(request, "checkin_edit.html", context, status=400)
    removed = set(form.cleaned_data["remove_photos"])
    kept = [p for p in photos if p.uuid not in removed]
    files = request.FILES.getlist("photos")
    if len(kept) + len(files) > MAX_CHECKIN_PHOTOS:
        form.add_error(
            None,
            _("A check-in can have up to {count} photos.").format(
                count=MAX_CHECKIN_PHOTOS
            ),
        )
        return render(request, "checkin_edit.html", context, status=400)
    for f in files:
        try:
            Attachment.validate_image(f)
        except ValueError:
            form.add_error(None, _("{name} is not a usable image.").format(name=f.name))
    if form.errors:
        return render(request, "checkin_edit.html", context, status=400)
    # registered only when all are valid, so a refused form stores none
    added = [Attachment.register_image(owner, f) for f in files]
    data = form.cleaned_data
    if checkin:
        visit_time = data["visit_time"]
        # the field has minutes only; the same minute keeps the stored time
        if visit_time == checkin.created_time.replace(second=0, microsecond=0):
            visit_time = None
        checkin.edit(
            data["content"],
            data["visibility"],
            created_time=visit_time,
            related_item=checkin.related_item,
            attachments=kept + added if removed or added else None,
            share_to_mastodon=data["share_to_mastodon"],
            language=data["language"],
        )
    else:
        Checkin.check_in(
            owner,
            item,
            data["content"],
            visibility=data["visibility"],
            created_time=data["visit_time"],
            attachments=added,
            share_to_mastodon=data["share_to_mastodon"],
            language=data["language"],
        )
    record_activity("checkin", "web")
    return HttpResponseRedirect(get_safe_referer_url(request))


@require_http_methods(["GET", "HEAD"])
@never_cache
@vary_on_headers("Accept")
def checkin_retrieve(request: HttpRequest, checkin_uuid: str) -> HttpResponse:
    media_type = activitypub_media_type(request)
    checkin = Checkin.get_by_url(checkin_uuid)
    if checkin is None:
        raise Http404(_("Content not found"))
    if media_type:
        viewer, error = resolve_signed_viewer(request)
        if error is not None:
            return error
        if not checkin.local or not checkin.is_visible_to_identity(viewer):
            raise Http404
        return journal_ap_response(checkin.ap_object, media_type)
    viewer = request.user if isinstance(request.user, User) else None
    if not checkin.is_visible_to(viewer):
        raise Http404(_("Content not found"))
    if request.method == "HEAD":
        return HttpResponse()
    place = checkin.item if isinstance(checkin.item, Place) else None
    return render(
        request,
        "checkin.html",
        {
            "checkin": checkin,
            "item": checkin.item,
            "place_map": PlaceMap.of_linked_place(place),
        },
    )


def place_from_post(data: QueryDict) -> tuple[PlaceChange, bool | None]:
    """The "Where" of a mark or review form. A form without the field, as a
    quick mark from a card, keeps the place."""
    if not data.get("place_shown"):
        return UNCHANGED, None
    uuid = data.get("place", "").strip()
    if not uuid:
        return None, None
    place = Item.get_by_url(uuid, resolve_merge=True)
    if not isinstance(place, Place) or place.is_deleted:
        raise BadRequest(_("Invalid parameter"))
    return place, bool(data.get("place_private"))


def place_picker_context(source: Piece | None, item: Item) -> dict[str, Any]:
    """What the "Where" field of a mark or review shows; nothing for a place."""
    if isinstance(item, Place):
        return {"place_picker": False}
    checkin = Checkin.current_for(source) if source and source.pk else None
    return {
        "place_picker": True,
        "place": checkin.place if checkin else None,
        "place_private": bool(
            checkin and source and checkin.place_private_for(source.visibility)
        ),
    }


def _can_search_osm() -> bool:
    # a pick reads the place from Nominatim
    return bool(
        photon_url()
        and nominatim_url()
        and OpenStreetMap in SiteManager.get_sites_for_search()
    )


@login_required
@require_http_methods(["GET"])
def place_search(request: AuthedHttpRequest) -> HttpResponse:
    """Places for the "Where" field: local ones as the user types, and
    OpenStreetMap ones only when asked for."""
    q = request.GET.get("q", "").strip()[:PLACE_QUERY_MAX]
    if not q:
        return HttpResponse("")
    osm = bool(request.GET.get("osm")) and _can_search_osm()
    places: list[dict[str, str]] = []
    osm_results = []
    if osm:
        # only the OpenStreetMap search, so the text goes to no peer; its
        # list is not the one the catalog search caches, so its key differs
        key = f"place_osm_{get_language()}_{q}"
        osm_results = cache.get(key)
        if osm_results is None:
            osm_results = async_to_sync(OpenStreetMap.search_task)(
                q, 1, ItemCategory.Place.value, PLACE_SEARCH_OSM_SIZE
            )
            cache.set(key, osm_results, PLACE_SEARCH_CACHE_TTL)
    else:
        places = [
            {"uuid": s.url.rsplit("/", 1)[-1], "title": s.title, "alt": s.alt_title}
            for s in suggest_items(q, [ItemCategory.Place])
        ]
    return render(
        request,
        "_place_search.html",
        {
            "q": q,
            "places": places,
            "osm": osm,
            "osm_results": osm_results,
            "can_search_osm": _can_search_osm() and not osm,
        },
    )


@login_required
@require_http_methods(["POST"])
def place_near(request: AuthedHttpRequest) -> HttpResponse:
    """Places near the browser for the "Where" field: those of the catalog,
    then OpenStreetMap ones.

    The position comes in the body of a POST, so it stays out of the access
    log, and it is not stored. OpenStreetMap gets it rounded to 2 decimals,
    at most once every few seconds for a member.
    """
    try:
        lat, lon, _radius, _limit = parse_nearby(
            request.POST.get("lat"),
            request.POST.get("lon"),
            None,
            None,
            PLACE_NEAR_RADIUS_M,
            PLACE_NEAR_SIZE,
        )
    except ValueError:
        raise BadRequest(_("Invalid parameter"))
    lat, lon = round(lat, 3), round(lon, 3)
    q = request.POST.get("q", "").strip()[:PLACE_QUERY_MAX]
    nearest = Place.nearby(
        lat,
        lon,
        PLACE_NEAR_RADIUS_M,
        NEARBY_LIMIT_MAX if q else PLACE_NEAR_SIZE,
        kinds=POINT_KINDS,
    )
    if q:
        nearest = [p for p in nearest if q.casefold() in p.display_title.casefold()]
    places = [
        {
            "uuid": p.uuid,
            "title": p.display_title,
            "alt": " • ".join(s for s in [p.display_kind, distance(p.distance)] if s),
        }
        for p in nearest[:PLACE_NEAR_SIZE]
    ]
    osm_results = []
    note = ""
    if _can_search_osm():
        if cache.add(f"place_near:{request.user.pk}", 1, PLACE_NEAR_INTERVAL):
            osm_results = async_to_sync(OpenStreetMap.near_task)(
                lat, lon, q, PLACE_SEARCH_OSM_SIZE
            )
        else:
            note = _("Please try again later.")
    return render(
        request,
        "_place_search.html",
        {"places": places, "osm_results": osm_results, "note": note},
    )


@login_required
@require_http_methods(["POST"])
def place_pick(request: AuthedHttpRequest) -> HttpResponse:
    """Import an OpenStreetMap place for the "Where" field, then tell the
    field which place it is."""
    site = SiteManager.get_site_by_url(request.POST.get("url", ""))
    if not isinstance(site, OpenStreetMap) or not site.url:
        raise BadRequest(_("Invalid parameter"))
    item = site.get_item()
    if item is None:
        if not get_fetch_lock(request.user, site.url):
            return _place_pick_error(request, _("Please try again later."))
        try:
            # the dialog waits for this fetch
            with short_requests(PLACE_PICK_TIMEOUT):
                site.get_resource_ready()
        except Exception as e:
            logger.warning(f"unable to import place {site.url}: {e}")
        item = site.get_item()
        if item is None:
            release_fetch_lock(site.url)
    if item and item.merged_to_item:
        item = item.merged_to_item
    if not isinstance(item, Place) or item.is_deleted:
        return _place_pick_error(request, _("Unable to import the place."))
    response = HttpResponse("")
    response["HX-Trigger"] = json.dumps(
        {"placePicked": {"uuid": item.uuid, "title": item.display_title}}
    )
    return response


def _place_pick_error(request: AuthedHttpRequest, msg: str) -> HttpResponse:
    return render(request, "_place_search.html", {"error": msg})
