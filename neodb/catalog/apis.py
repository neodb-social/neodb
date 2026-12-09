from datetime import datetime
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import QuerySet, prefetch_related_objects
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja import Field, Schema, Status
from ninja.pagination import paginate

from common.api import (
    NO_DATA,
    OK,
    OptionalOAuthAccessTokenAuth,
    PageNumberPagination,
    RedirectedResult,
    Result,
    api,
)
from journal.models.mark import Mark
from journal.models.rating import Rating
from journal.models.tag import TagManager

from .common import SiteManager
from .models import (
    Album,
    AlbumSchema,
    Edition,
    EditionSchema,
    Exhibition,
    ExhibitionSchema,
    Game,
    GameSchema,
    Item,
    ItemCredit,
    ItemSchema,
    Movie,
    MovieSchema,
    People,
    PeopleSchema,
    Performance,
    PerformanceProduction,
    PerformanceProductionSchema,
    PerformanceSchema,
    Place,
    PlaceSchema,
    Podcast,
    PodcastEpisode,
    PodcastEpisodeSchema,
    PodcastSchema,
    RecommendationDismissal,
    TVEpisode,
    TVEpisodeSchema,
    TVSeason,
    TVSeasonSchema,
    TVShow,
    TVShowSchema,
    Work,
)
from .models.place import parse_nearby
from .recommendation import (
    blended_for_discover,
    can_show_reco,
    dismiss_item,
    for_you,
    from_your_circles,
    restore_item,
    similar_items,
)
from .search.utils import (
    enqueue_fetch,
    get_fetch_lock,
    guest_page_limit,
    query_index,
)
from .sites.fedi import FediverseInstance

PAGE_SIZE = 20
NEARBY_API_RADIUS_M = 2000


class SearchResult(Schema):
    data: list[
        EditionSchema
        | TVShowSchema
        | TVSeasonSchema
        | MovieSchema
        | AlbumSchema
        | PodcastSchema
        | GameSchema
        | PerformanceSchema
        | PodcastEpisodeSchema
        | PeopleSchema
        | PlaceSchema
        | ExhibitionSchema
    ]
    pages: int
    count: int


class EpisodeList(Schema):
    data: list[PodcastEpisodeSchema]
    pages: int
    count: int


class PodcastList(Schema):
    data: list[PodcastSchema]
    pages: int
    count: int


class PeopleSummarySchema(Schema):
    id: str = Field(alias="absolute_url")
    uuid: str
    url: str
    api_url: str
    people_type: str
    # display_name is deprecated, use name instead (as in PeopleSchema)
    display_name: str = Field(deprecated=True)
    name: str = Field(alias="display_name")
    cover_image_url: str | None


class ItemSummarySchema(Schema):
    id: str = Field(alias="absolute_url")
    type: str = Field(alias="ap_object_type")
    uuid: str
    url: str
    api_url: str
    category: str
    parent_uuid: str | None
    # display_title is deprecated, use title instead (as in BaseSchema)
    display_title: str = Field(deprecated=True)
    title: str = Field(alias="display_title")
    cover_image_url: str | None


class CreditDetailSchema(Schema):
    role: str
    # Localized like person.display_name below.
    name: str = Field(alias="display_name")
    character_name: str
    person: PeopleSummarySchema | None


class CreditListSchema(Schema):
    data: list[CreditDetailSchema]
    pages: int
    count: int


class PeopleWorkCreditSchema(Schema):
    role: str
    name: str = Field(alias="display_name")
    character_name: str


class PeopleWorkSchema(Schema):
    item: ItemSummarySchema
    credits: list[PeopleWorkCreditSchema]


class PeopleWorkListSchema(Schema):
    data: list[PeopleWorkSchema]
    pages: int
    count: int


class SearchableItemCategory(Enum):
    Book = "book"
    Movie = "movie"
    TV = "tv"
    Movie_And_TV = "movie,tv"
    Music = "music"
    Game = "game"
    Podcast = "podcast"
    Performance = "performance"
    Exhibition = "exhibition"
    Place = "place"


class CreditItemType(str, Enum):
    Item = "item"
    Book = "book"
    Edition = "edition"
    Movie = "movie"
    TV = "tv"
    TVShow = "tvshow"
    TVSeason = "tvseason"
    TVEpisode = "tvepisode"
    Album = "album"
    Game = "game"
    Podcast = "podcast"
    PodcastEpisode = "podcastepisode"
    Performance = "performance"
    PerformanceProduction = "performanceproduction"
    Exhibition = "exhibition"
    Work = "work"


_CREDIT_ITEM_MODELS: dict[CreditItemType, type[Item]] = {
    CreditItemType.Item: Item,
    CreditItemType.Book: Edition,
    CreditItemType.Edition: Edition,
    CreditItemType.Movie: Movie,
    CreditItemType.TV: TVShow,
    CreditItemType.TVShow: TVShow,
    CreditItemType.TVSeason: TVSeason,
    CreditItemType.TVEpisode: TVEpisode,
    CreditItemType.Album: Album,
    CreditItemType.Game: Game,
    CreditItemType.Podcast: Podcast,
    CreditItemType.PodcastEpisode: PodcastEpisode,
    CreditItemType.Performance: Performance,
    CreditItemType.PerformanceProduction: PerformanceProduction,
    CreditItemType.Exhibition: Exhibition,
    CreditItemType.Work: Work,
}

_CANONICAL_CREDIT_ITEM_TYPES: dict[type[Item], CreditItemType] = {
    Edition: CreditItemType.Book,
    Movie: CreditItemType.Movie,
    TVShow: CreditItemType.TV,
    TVSeason: CreditItemType.TVSeason,
    TVEpisode: CreditItemType.TVEpisode,
    Album: CreditItemType.Album,
    Game: CreditItemType.Game,
    Podcast: CreditItemType.Podcast,
    PodcastEpisode: CreditItemType.PodcastEpisode,
    Performance: CreditItemType.Performance,
    PerformanceProduction: CreditItemType.PerformanceProduction,
    Exhibition: CreditItemType.Exhibition,
    Work: CreditItemType.Work,
}


class Gallery(Schema):
    name: str
    items: list[ItemSchema]


@api.get(
    "/catalog/search",
    response={200: SearchResult, 400: Result, 401: Result},
    summary="Search items in catalog",
    auth=OptionalOAuthAccessTokenAuth(),
    tags=["catalog"],
)
def search_item(
    request, query: str, category: SearchableItemCategory | None = None, page: int = 1
):
    """
    Search items in catalog

    count and pages are estimated, the actual data may be less

    unlike the web search, this does not show external results,
    nor does it parse a url to fetch an item. to do that, use /catalog/fetch.

    without an access token, pages past the site's guest page limit return 401.
    """
    query = query.strip()
    if not query:
        return Status(400, {"message": "Invalid query"})
    page_limit = guest_page_limit(request.user)
    if page_limit and page > page_limit:
        return Status(401, {"message": "Login required for more pages"})
    categories = category.value.split(",") if category else None
    exclude_categories = (
        request.user.preference.hidden_categories
        if not categories and request.user.is_authenticated
        else None
    )
    items, num_pages, count, _, _, _ = query_index(
        query,
        page=page,
        categories=categories,
        prepare_external=False,
        exclude_categories=exclude_categories,
    )
    Item.prefetch_parent_items(items)
    Item.prefetch_edition_works(items)
    prefetch_related_objects(
        items,
        Item.credits_prefetch(),
    )
    Rating.attach_to_items(items)
    # Public tags already ride along from the search index (query_index); no
    # per-request journal_tagmember aggregation here. The caller's marks are
    # not attached: no field of the item schemas reads them.
    return Status(200, {"data": items, "pages": num_pages, "count": count})


@api.get(
    "/catalog/fetch",
    response={
        302: RedirectedResult,
        202: Result,
        404: Result,
        422: Result,
        429: Result,
    },
    summary="Fetch item from URL of a supported site",
    auth=None,
    tags=["catalog"],
)
def fetch_item(request, url: str, response: HttpResponse):
    """
    Convert a URL from a supported site (e.g. https://m.imdb.com/title/tt2852400/) to an item.

    An item URL of this server (e.g. https://neodb.social/movie/4W2ZHSBFHfCbRhdBUlHhBS)
    is also accepted, and resolved directly without fetching.
    If such URL doesn't match an item here, HTTP 404 will be returned.

    If the URL is not supported by this server, HTTP 422 will be returned.
    If the item is available in the catalog, HTTP 302 will be returned.
    If the item is not available in the catalog, HTTP 202 will be returned.
    Wait 15 seconds or longer, call with same input again, it may return the actual fetched item.
    Some site may take ~90 seconds to fetch.
    If not getting the item after 120 seconds, please stop and consider the URL is not available.
    Frequent request may result with HTTP 429.
    """
    if FediverseInstance.is_local_item_url(url):
        # our own item URL: resolve it locally, no fetching or rate limit needed.
        # match on path only, so the host can't fool the uuid search in get_by_url
        item = Item.get_by_url(urlparse(url).path, resolve_merge=True)
        if not item or item.is_deleted:
            return Status(404, {"message": "Item not found"})
        response["Location"] = item.api_url
        return Status(302, {"message": "Item fetched", "url": item.api_url})
    site = SiteManager.get_site_by_url(url, detect_redirection=False)
    if not site:
        return Status(422, {"message": "URL not supported"})
    item = site.get_item()
    if item:
        response["Location"] = item.api_url
        return Status(302, {"message": "Item fetched", "url": item.api_url})
    if get_fetch_lock(request.user, url):
        enqueue_fetch(url, False, request.user)
    else:
        return Status(429, {"message": "Try again later"})
    return Status(202, {"message": "Fetch in progress"})


@api.get(
    "/catalog/gallery/",
    response={200: list[Gallery]},
    summary="Trending items in catalog",
    auth=None,
    tags=["trending"],
    deprecated=True,
)
def trending_items(request):
    """
    Returns a list of galleries, each gallery is a list of items, deprecated, removing by May 1 2025
    """
    gallery_list = cache.get("public_gallery", [])

    # rotate every 6 minutes
    rot = timezone.now().minute // 6
    for gallery in gallery_list:
        items = cache.get(gallery["name"], [])
        i = rot * len(items) // 10
        gallery["items"] = items[i:] + items[:i]
    return Status(200, gallery_list)


def _get_trending(name):
    rot = timezone.now().minute // 6
    items = cache.get(name, [])
    i = rot * len(items) // 10
    return items[i:] + items[:i]


@api.get(
    "/trending/book/",
    response={200: list[ItemSchema]},
    summary="Trending books in catalog",
    auth=None,
    tags=["trending"],
)
def trending_book(request):
    return _get_trending("trending_book")


@api.get(
    "/trending/movie/",
    response={200: list[ItemSchema]},
    summary="Trending movies in catalog",
    auth=None,
    tags=["trending"],
)
def trending_movie(request):
    return _get_trending("trending_movie")


@api.get(
    "/trending/tv/",
    response={200: list[ItemSchema]},
    summary="Trending tv in catalog",
    auth=None,
    tags=["trending"],
)
def trending_tv(request):
    return _get_trending("trending_tv")


@api.get(
    "/trending/music/",
    response={200: list[ItemSchema]},
    summary="Trending music in catalog",
    auth=None,
    tags=["trending"],
)
def trending_music(request):
    return _get_trending("trending_music")


@api.get(
    "/trending/game/",
    response={200: list[ItemSchema]},
    summary="Trending games in catalog",
    auth=None,
    tags=["trending"],
)
def trending_game(request):
    return _get_trending("trending_game")


@api.get(
    "/trending/podcast/",
    response={200: list[ItemSchema]},
    summary="Trending podcasts in catalog",
    auth=None,
    tags=["trending"],
)
def trending_podcast(request):
    return _get_trending("trending_podcast")


@api.get(
    "/trending/performance/",
    response={200: list[ItemSchema]},
    summary="Trending performances in catalog",
    auth=None,
    tags=["trending"],
)
def trending_performance(request):
    return _get_trending("trending_performance")


@api.get(
    "/trending/place/",
    response={200: list[ItemSchema]},
    summary="Trending places in catalog",
    auth=None,
    tags=["trending"],
)
def trending_place(request):
    return _get_trending("trending_place")


@api.get(
    "/trending/exhibition/",
    response={200: list[ItemSchema]},
    summary="Trending exhibitions in catalog",
    auth=None,
    tags=["trending"],
)
def trending_exhibition(request):
    return _get_trending("trending_exhibition")


@api.get(
    "/trending/podcast/original/",
    response={200: list[PodcastEpisodeSchema]},
    summary="Recent episodes of podcasts with a verified creator",
    auth=None,
    tags=["trending"],
)
def trending_original_episodes(request):
    return _get_trending("original_episodes")


@api.get(
    "/trending/podcast/verified/",
    response={200: PodcastList},
    summary="Podcasts with a verified creator",
    auth=None,
    tags=["trending"],
)
def trending_verified_podcasts(request, page: int = 1):
    """Podcasts that have a verified creator, most recently verified first.

    These are the shows behind the discover page's "original episodes".
    """
    paginator = Paginator(Podcast.verified_originals(), PAGE_SIZE)
    podcasts = list(paginator.get_page(page).object_list)
    # PodcastSchema serializes credits/external_resources/rating/tags, each of
    # which queries per item; hydrate in bulk to avoid N+1 during serialization.
    prefetch_related_objects(
        podcasts,
        Item.external_resources_prefetch(),
        Item.credits_prefetch(),
    )
    Rating.attach_to_items(podcasts)
    return Status(
        200,
        {"data": podcasts, "pages": paginator.num_pages, "count": paginator.count},
    )


def _get_item(cls, uuid, response, attach_credits: bool = True, subresource: str = ""):
    """Resolve the item a catalog read is about, redirecting merged/recast ones.

    `subresource` is appended to the redirect target, so a route under an item
    ("/sibling/", "/episode/") points at the same subresource of the item it
    redirects to rather than at that item's detail route, which would answer
    with a different shape than the caller asked for.
    """
    item = Item.get_by_url(uuid)
    if not item:
        return Status(404, {"message": "Item not found"})
    if item.merged_to_item:
        url = f"{item.merged_to_item.api_url}{subresource}"
        response["Location"] = url
        return Status(302, {"message": "Item merged", "url": url})
    if item.is_deleted:
        return Status(404, {"message": "Item not found"})
    if item.__class__ != cls:
        # a recast item may not have this subresource, so point at its detail
        response["Location"] = item.api_url
        return Status(302, {"message": "Item recasted", "url": item.api_url})
    # Public tags are returned for single-item lookups; aggregate for this item
    # only (list endpoints no longer attach tags).
    item.tags = TagManager.indexable_tags_for_item(item)
    if attach_credits and cls is not People:  # PeopleSchema has no credits
        # Credit names follow the request locale, as on the HTML item page.
        prefetch_related_objects([item], Item.credits_prefetch())
        Item.attach_localized_credit_names([item])
    return item


@api.get(
    "/people/{people_uuid}",
    response={200: PeopleSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_people(request, people_uuid: str, response: HttpResponse):
    return _get_item(People, people_uuid, response)


@api.get(
    "/catalog/{item_type}/{item_uuid}/credit/",
    response={200: CreditListSchema, 302: RedirectedResult, 404: Result},
    summary="List all credits for a catalog item",
    auth=None,
    tags=["catalog"],
)
def get_item_credits(
    request,
    item_type: CreditItemType,
    item_uuid: str,
    response: HttpResponse,
    page: int = 1,
):
    item = Item.get_by_url(item_uuid)
    if not item or item.is_deleted:
        return Status(404, {"message": "Item not found"})
    expected_cls = _CREDIT_ITEM_MODELS[item_type]
    if item.merged_to_item:
        target_type = (
            item_type
            if expected_cls is Item
            else _CANONICAL_CREDIT_ITEM_TYPES.get(
                item.merged_to_item.__class__, CreditItemType.Item
            )
        )
        url = f"/api/catalog/{target_type.value}/{item.merged_to_item.uuid}/credit/"
        response["Location"] = url
        return Status(302, {"message": "Item merged", "url": url})
    if expected_cls is not Item and item.__class__ is not expected_cls:
        target_type = _CANONICAL_CREDIT_ITEM_TYPES.get(
            item.__class__, CreditItemType.Item
        )
        url = f"/api/catalog/{target_type.value}/{item.uuid}/credit/"
        response["Location"] = url
        return Status(302, {"message": "Item recasted", "url": url})

    paginator = Paginator(
        ItemCredit.objects.filter(item=item)
        .select_related("person")
        .order_by("role", "order", "pk"),
        PAGE_SIZE,
    )
    credit_page = paginator.get_page(page)
    credits = list(credit_page.object_list)
    # Follow the request locale, as the embedded person.display_name does.
    ItemCredit.attach_localized_names(credits)
    return Status(
        200,
        {
            "data": credits,
            "pages": paginator.num_pages,
            "count": paginator.count,
        },
    )


@api.get(
    "/people/{people_uuid}/work/",
    response={200: PeopleWorkListSchema, 302: RedirectedResult, 404: Result},
    summary="List all catalog works credited to a person or organization",
    auth=None,
    tags=["catalog"],
)
def get_people_works(request, people_uuid: str, response: HttpResponse, page: int = 1):
    item = Item.get_by_url(people_uuid)
    if not item or item.is_deleted:
        return Status(404, {"message": "Item not found"})
    if item.merged_to_item:
        url = f"{item.merged_to_item.api_url}/work/"
        response["Location"] = url
        return Status(302, {"message": "Item merged", "url": url})
    if item.__class__ is not People:
        response["Location"] = item.api_url
        return Status(302, {"message": "Item recasted", "url": item.api_url})

    item_ids = (
        ItemCredit.objects.filter(
            person=item,
            item__is_deleted=False,
            item__merged_to_item__isnull=True,
        )
        .order_by()
        .values_list("item_id", flat=True)
        .distinct()
    )
    paginator = Paginator(
        Item.objects.filter(pk__in=item_ids).order_by("-pk"), PAGE_SIZE
    )
    work_page = paginator.get_page(page)
    items = list(work_page.object_list)
    Item.prefetch_parent_items(items)
    Item.prefetch_edition_works(items)

    credits_by_item: dict[int, list[ItemCredit]] = {}
    work_credits = list(
        ItemCredit.objects.filter(
            person=item, item_id__in=[work.pk for work in items]
        ).order_by("item_id", "role", "order", "pk")
    )
    # Follow the request locale, as /api/people/{people_uuid} does for this person.
    ItemCredit.attach_localized_names(work_credits)
    for credit in work_credits:
        credits_by_item.setdefault(credit.item_id, []).append(credit)

    data = [
        {"item": work, "credits": credits_by_item.get(work.pk, [])} for work in items
    ]
    return Status(
        200,
        {"data": data, "pages": paginator.num_pages, "count": paginator.count},
    )


@api.get(
    "/book/{item_uuid}",
    response={200: EditionSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_book(request, item_uuid: str, response: HttpResponse):
    return _get_item(Edition, item_uuid, response)


class EditionPageNumberPagination(PageNumberPagination):
    def paginate_queryset(
        self,
        queryset: QuerySet,
        pagination: PageNumberPagination.Input,
        request: HttpRequest,
        **params: Any,
    ) -> dict[str, Any]:
        val = super().paginate_queryset(queryset, pagination, request, **params)
        # EditionSchema reads parent_uuid, external_resources and rating of
        # each edition; load them for the whole page instead.
        editions = list(val["data"])
        if editions:
            prefetch_related_objects(editions, Item.external_resources_prefetch())
            Item.prefetch_edition_works(editions)
            # Credit names follow the request locale, as on /api/book/{uuid}.
            Item.attach_localized_credit_names(editions)
            Rating.attach_to_items(editions)
        val["data"] = editions
        return val


@api.get(
    "/book/{item_uuid}/sibling/",
    response={
        200: list[EditionSchema],
        302: RedirectedResult,
        404: Result,
    },
    auth=None,
    tags=["catalog"],
)
@paginate(EditionPageNumberPagination)
def get_sibling_editions_for_book(request, item_uuid: str, response: HttpResponse):
    # Only the siblings are serialized, so skip this edition's credit load.
    i = _get_item(
        Edition, item_uuid, response, attach_credits=False, subresource="/sibling/"
    )
    if not isinstance(i, Edition):
        # Hand the 302/404 back rather than an empty page; ninja unwraps it
        # before paginating and PageNumberPagination passes the payload through.
        return i
    return i.sibling_items


@api.get(
    "/movie/{item_uuid}",
    response={200: MovieSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_movie(request, item_uuid: str, response: HttpResponse):
    return _get_item(Movie, item_uuid, response)


@api.get(
    "/tv/{item_uuid}",
    response={200: TVShowSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_tv_show(request, item_uuid: str, response: HttpResponse):
    return _get_item(TVShow, item_uuid, response)


@api.get(
    "/tv/season/{item_uuid}",
    response={200: TVSeasonSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_tv_season(request, item_uuid: str, response: HttpResponse):
    return _get_item(TVSeason, item_uuid, response)


@api.get(
    "/tv/episode/{item_uuid}",
    response={200: TVEpisodeSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_tv_episode(request, item_uuid: str, response: HttpResponse):
    return _get_item(TVEpisode, item_uuid, response)


@api.get(
    "/podcast/{item_uuid}",
    response={200: PodcastSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_podcast(request, item_uuid: str, response: HttpResponse):
    return _get_item(Podcast, item_uuid, response)


@api.get(
    "/podcast/episode/{item_uuid}",
    response={200: PodcastEpisodeSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_podcast_episode(request, item_uuid: str, response: HttpResponse):
    return _get_item(PodcastEpisode, item_uuid, response)


@api.get(
    "/podcast/{item_uuid}/episode/",
    response={200: EpisodeList, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_episodes_in_podcast(
    request,
    item_uuid: str,
    response: HttpResponse,
    page: int = 1,
    guid: str | None = None,
):
    # Only the episodes are serialized, so skip the podcast's credit load.
    podcast = _get_item(
        Podcast, item_uuid, response, attach_credits=False, subresource="/episode/"
    )
    if not isinstance(podcast, Podcast):
        return podcast
    episodes = podcast.child_items.filter(
        is_deleted=False, merged_to_item=None
    ).select_related("program")
    if guid:
        episodes = episodes.filter(guid=guid)
    episodes = episodes.order_by("-pub_date", "-pk")
    paginator = Paginator(episodes, PAGE_SIZE)
    episode_items = list(paginator.get_page(page).object_list)
    prefetch_related_objects(
        episode_items,
        Item.external_resources_prefetch(),
        Item.credits_prefetch(),
    )
    Item.attach_localized_credit_names(episode_items)
    Rating.attach_to_items(episode_items)
    r = {
        "data": episode_items,
        "pages": paginator.num_pages,
        "count": paginator.count,
    }
    return r


@api.get(
    "/album/{item_uuid}",
    response={200: AlbumSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_album(request, item_uuid: str, response: HttpResponse):
    return _get_item(Album, item_uuid, response)


@api.get(
    "/game/{item_uuid}",
    response={200: GameSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_game(request, item_uuid: str, response: HttpResponse):
    return _get_item(Game, item_uuid, response)


@api.get(
    "/performance/{item_uuid}",
    response={200: PerformanceSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_performance(request, item_uuid: str, response: HttpResponse):
    return _get_item(Performance, item_uuid, response)


@api.get(
    "/performance/production/{item_uuid}",
    response={200: PerformanceProductionSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_performance_production(request, item_uuid: str, response: HttpResponse):
    return _get_item(PerformanceProduction, item_uuid, response)


class NearbyPlaceSchema(PlaceSchema):
    distance: int = Field(description="distance from the given point, in metres")

    @staticmethod
    def resolve_distance(obj: Place) -> int:
        return round(obj.distance)


class NearbyPlaceList(Schema):
    data: list[NearbyPlaceSchema]
    has_more: bool = Field(
        description="whether more places are within the radius than `limit`"
    )


# declared before /place/{item_uuid}, which would take "nearby" for a uuid
@api.get(
    "/place/nearby",
    response={200: NearbyPlaceList, 400: Result},
    summary="Places near a point",
    auth=None,
    tags=["catalog"],
)
def nearby_places(
    request,
    lat: str | None = None,
    lon: str | None = None,
    radius: str | None = None,
    limit: str | None = None,
):
    """
    Places within `radius` metres (default 2000, at most 50000) of the point
    at `lat` and `lon` in decimal degrees, the nearest first, at most `limit`
    of them (default 20, at most 100), each with its `distance` in metres;
    `has_more` tells if more are within the radius.

    A missing or bad value is a 400. Deleted and merged places, countries and
    regions are left out. The point is not stored, but as it is in the query,
    it is in the access log of the server.
    """
    try:
        latitude, longitude, radius_m, size = parse_nearby(
            lat, lon, radius, limit, NEARBY_API_RADIUS_M, PAGE_SIZE
        )
    except ValueError:
        return Status(400, {"message": "Invalid parameter"})
    qs = Place.nearby_queryset(latitude, longitude, radius_m)
    places = list(qs[: size + 1]) if qs is not None else []
    has_more = len(places) > size
    places = places[:size]
    if places:
        prefetch_related_objects(
            places,
            "within",
            Item.credits_prefetch(),
            Item.external_resources_prefetch(),
        )
        Rating.attach_to_items(places)
    return Status(200, {"data": places, "has_more": has_more})


@api.get(
    "/place/{item_uuid}",
    response={200: PlaceSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_place(request, item_uuid: str, response: HttpResponse):
    return _get_item(Place, item_uuid, response)


@api.get(
    "/exhibition/{item_uuid}",
    response={200: ExhibitionSchema, 302: RedirectedResult, 404: Result},
    auth=None,
    tags=["catalog"],
)
def get_exhibition(request, item_uuid: str, response: HttpResponse):
    return _get_item(Exhibition, item_uuid, response)


class RecommendationResult(Schema):
    data: list[ItemSchema]
    pages: int
    count: int


class PersonalRecommendationResult(RecommendationResult):
    seeds: dict[str, list[str]] | None = Field(
        None,
        description="For each item in data, by its uuid, the uuids of the "
        "current user's marked items it was recommended for, strongest "
        "first. Items from people the user follows have no entry.",
    )


def _prepare_reco_items(request, items: list) -> None:
    """Hydrate items for ItemSchema serialization. Mirrors search_item.

    Without this the schema dereferences parents, credits, external resources,
    ratings and mark state per row -- a 60-item response would issue hundreds
    of queries. Public tags are intentionally not attached (recommendations are
    a list surface), so ItemSchema.tags serializes as null without a query.
    """
    if not items:
        return
    Item.prefetch_parent_items(items)
    Item.prefetch_edition_works(items)
    prefetch_related_objects(
        items,
        Item.credits_prefetch(),
        # Reco items come from similar_items()/blended_for_discover(), which
        # (unlike query_index) don't pre-hydrate external_resources; without
        # this ItemSchema.external_resources fires one query per item
        # (/similar, /me/recommendations).
        Item.external_resources_prefetch(),
    )
    Rating.attach_to_items(items)
    if request.user.is_authenticated:
        Mark.attach_to_items(request.user.identity, items, request.user)


@api.get(
    "/catalog/item/{item_uuid}/similar",
    response={200: RecommendationResult, 401: Result, 404: Result},
    summary="Items similar to the given item",
    # optional rather than auth=None: the body reads request.user for the
    # viewer's opt-out, their shelved items and their mark state, so a token
    # has to keep being honoured even though anonymous callers are allowed
    auth=OptionalOAuthAccessTokenAuth(),
    tags=["recommendation"],
)
def similar_for_item(request, item_uuid: str, limit: int = 10):
    if not can_show_reco(request.user, "similar_items"):
        return Status(200, NO_DATA)
    item = Item.get_by_url(item_uuid)
    if not item or item.is_deleted:
        return Status(404, {"message": "Item not found"})
    target = item.merged_to_item or item
    items = similar_items(target, request.user, limit=min(max(limit, 1), 50))
    _prepare_reco_items(request, items)
    return Status(200, {"data": items, "pages": 1 if items else 0, "count": len(items)})


class RecommendationSource(str, Enum):
    Self = "self"
    Following = "following"


_SOURCE_RECO_KINDS = {
    RecommendationSource.Self: ("for_you",),
    RecommendationSource.Following: ("from_circles",),
    None: ("for_you", "from_circles"),
}


@api.get(
    "/me/recommendations",
    response={200: PersonalRecommendationResult, 401: Result},
    summary="Personalised recommendations for the current user",
    tags=["recommendation"],
)
def me_recommendations(
    request, limit: int = 30, source: RecommendationSource | None = None
):
    """
    `source` keeps one source only, before `limit` is applied: `self` for the
    current user's own For you list, `following` for items recently marked by
    people the user follows. Without it the two are interleaved.
    """
    if not request.user.is_authenticated:
        return Status(401, {"message": "Login required"})
    if not any(can_show_reco(request.user, k) for k in _SOURCE_RECO_KINDS[source]):
        return Status(200, NO_DATA)
    limit = min(max(limit, 1), 60)
    if source == RecommendationSource.Self:
        items = for_you(request.user, limit=limit)
    elif source == RecommendationSource.Following:
        items = from_your_circles(request.user, limit=limit)
    else:
        items = blended_for_discover(request.user, limit=limit)
    _prepare_reco_items(request, items)
    seeds = {
        i.uuid: [s.uuid for s in i.reco_seed_items] for i in items if i.reco_seed_items
    }
    return Status(
        200,
        {
            "data": items,
            "pages": 1 if items else 0,
            "count": len(items),
            "seeds": seeds,
        },
    )


class DismissedItemSchema(Schema):
    item: ItemSchema
    created_time: datetime


class DismissalPageNumberPagination(PageNumberPagination):
    def paginate_queryset(
        self,
        queryset: QuerySet,
        pagination: PageNumberPagination.Input,
        request: HttpRequest,
        **params: Any,
    ):
        val = super().paginate_queryset(queryset, pagination, request, **params)
        val["data"] = list(val["data"])
        _prepare_reco_items(request, [d.item for d in val["data"]])
        return val


@api.get(
    "/me/recommendations/dismissed",
    response={200: list[DismissedItemSchema], 401: Result},
    summary="Items the current user dismissed from recommendations",
    tags=["recommendation"],
)
@paginate(DismissalPageNumberPagination)
def list_dismissed_recommendations(request):
    """
    Most recently dismissed first, wherever they were dismissed. `created_time`
    is when the item was dismissed.
    """
    return (
        RecommendationDismissal.objects.filter(user=request.user)
        .order_by("-created_time", "-pk")
        .prefetch_related("item")
    )


@api.post(
    "/me/recommendations/{item_uuid}/dismiss",
    response={200: Result, 401: Result, 404: Result},
    summary="Stop recommending an item to the current user",
    tags=["recommendation"],
)
def dismiss_recommendation_api(request, item_uuid: str):
    """Hide an item from all of the current user's recommendations.

    Repeating the call is harmless. A merged item is stored as the item it
    was merged into.
    """
    item = Item.get_by_url(item_uuid)
    if not item or item.is_deleted:
        return Status(404, {"message": "Item not found"})
    dismiss_item(request.user, item)
    return OK


@api.delete(
    "/me/recommendations/{item_uuid}/dismiss",
    response={200: Result, 401: Result, 404: Result},
    summary="Allow a dismissed item to be recommended again",
    tags=["recommendation"],
)
def restore_recommendation_api(request, item_uuid: str):
    item = Item.get_by_url(item_uuid)
    if not item:
        return Status(404, {"message": "Item not found"})
    restore_item(request.user, item)
    return OK
