from django.urls import path, re_path
from django.views.generic import RedirectView

from .models import *
from .views import *
from .views_debug import scraper_debug_api, scraper_debug_page

app_name = "catalog"


def _get_all_url_paths():
    paths = ["item"]
    for cls in Item.__subclasses__():
        p = getattr(cls, "url_path", None)
        if p:
            paths.append(p)
        for attr in ("url_path_person", "url_path_organization"):
            p = getattr(cls, attr, None)
            if p:
                paths.append(p)
    res = "|".join(paths)
    return res


urlpatterns = [
    path("place/nearby", place_nearby, name="place_nearby"),
    path("place/nearby/results", place_nearby_results, name="place_nearby_results"),
    re_path(
        r"^place/(?P<item_uuid>[A-Za-z0-9]{21,22})/nearby$",
        place_nearby_of,
        name="place_nearby_of",
    ),
    re_path(
        r"^place/(?P<item_uuid>[A-Za-z0-9]{21,22})/nearby/section$",
        place_nearby_section,
        name="place_nearby_section",
    ),
    re_path(
        r"^item/(?P<item_uid>[0-9a-fA-F]{8}\b-[0-9a-fA-F]{4}\b-[0-9a-fA-F]{4}\b-[0-9a-fA-F]{4}\b-[0-9a-fA-F]{12})$",
        retrieve_by_uuid,
        name="retrieve_by_uuid",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/embed$",
        embed,
        name="embed",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})$",
        retrieve,
        name="retrieve",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/$",
        retrieve_redirect,
        name="retrieve_redirect",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/works/(?P<role>[a-z_]+)$",
        people_works,
        name="people_works",
    ),
    path("podcast/<str:item_uuid>/episodes", episode_data, name="episode_data"),
    path("catalog/search_people", search_people, name="search_people"),
    path("catalog/create/<str:item_model>", create, name="create"),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/history$",
        history,
        name="history",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + ")/(?P<item_uuid>[A-Za-z0-9]{21,22})/edit$",
        edit,
        name="edit",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/pick_cover$",
        pick_cover,
        name="pick_cover",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/credits$",
        item_credits,
        name="item_credits",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/credits/add$",
        add_credit,
        name="add_credit",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/credits/(?P<credit_id>\d+)/remove$",
        remove_credit,
        name="remove_credit",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/credits/(?P<credit_id>\d+)/update$",
        update_credit,
        name="update_credit",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/delete$",
        delete,
        name="delete",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/undelete$",
        undelete,
        name="undelete",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/assign_parent$",
        assign_parent,
        name="assign_parent",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/remove_unused_seasons$",
        remove_unused_seasons,
        name="remove_unused_seasons",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/fetch_tvepisodes$",
        fetch_tvepisodes,
        name="fetch_tvepisodes",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/fetch_people_works$",
        fetch_people_works,
        name="fetch_people_works",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/suggest$",
        suggest,
        name="suggest",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/protect$",
        protect,
        name="protect",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/verify$",
        verify_creator,
        name="verify_creator",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/verify/start$",
        verify_creator_start,
        name="verify_creator_start",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/verify/status$",
        verify_creator_status,
        name="verify_creator_status",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/verify/manual$",
        verify_creator_manual,
        name="verify_creator_manual",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/verify/remove$",
        unverify_creator,
        name="unverify_creator",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/verified_works$",
        user_verified_works,
        name="user_verified_works",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/merge$",
        merge,
        name="merge",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/link_edition$",
        link_edition,
        name="link_edition",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/unlink_works$",
        unlink_works,
        name="unlink_works",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/recast$",
        recast,
        name="recast",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/comments_by_episode$",
        comments_by_episode,
        name="comments_by_episode",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/comments$",
        comments,
        name="comments",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/reviews",
        reviews,
        name="reviews",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/notes",
        notes,
        name="notes",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/checkins",
        checkins,
        name="checkins",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/similar$",
        similar,
        name="similar",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/wikidata/(?P<wikidata_id>\w+)/",
        wikipedia_pages,
        name="wikipedia_pages",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/review_list",
        review_list,
        name="review_list",
    ),
    re_path(
        r"^(?P<item_path>"
        + _get_all_url_paths()
        + r")/(?P<item_uuid>[A-Za-z0-9]{21,22})/marks(?:/(?P<following_only>\w+))?",
        mark_list,
        name="mark_list",
    ),
    path("search/", RedirectView.as_view(url="/search", query_string=True)),
    path("search/external", external_search, name="external_search"),
    path("fetch_refresh/<str:job_id>", fetch_refresh, name="fetch_refresh"),
    path("fetch", fetch_url, name="fetch_url"),
    path("refetch", refetch, name="refetch"),
    path("unlink", unlink, name="unlink"),
    path(
        "discover/popular-posts/",
        discover_popular_posts,
        name="discover_popular_posts",
    ),
    path(
        "discover/original-podcasts/",
        discover_original_podcasts,
        name="discover_original_podcasts",
    ),
    path(
        "discover/collections/",
        discover_collections,
        name="discover_collections",
    ),
    path(
        "discover/for-you/",
        discover_reco,
        {"kind": "for_you"},
        name="discover_for_you",
    ),
    path(
        "discover/following/",
        discover_reco,
        {"kind": "from_circles"},
        name="discover_from_circles",
    ),
    path(
        "discover/personal/",
        discover_personal,
        name="discover_personal",
    ),
    path(
        "discover/<str:category>/",
        discover_category,
        name="discover_category",
    ),
    path("discover/", discover, name="discover"),
    path(
        "recommendations/hidden",
        hidden_recommendations,
        name="hidden_recommendations",
    ),
    path(
        "recommendations/<str:item_uuid>/dismiss",
        dismiss_recommendation,
        name="dismiss_recommendation",
    ),
    path(
        "recommendations/<str:item_uuid>/restore",
        restore_recommendation,
        name="restore_recommendation",
    ),
    # Debug views: DEBUG=True allows anyone, otherwise requires superuser
    path("debug/scraper/", scraper_debug_page, name="debug_scraper"),
    path("debug/scraper/api/", scraper_debug_api, name="debug_scrape_api"),
]
