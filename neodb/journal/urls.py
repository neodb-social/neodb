from django.urls import path, re_path

from catalog.models import item_categories

from .models import ShelfType
from .views import *

app_name = "journal"


def _get_all_categories():
    res = "|".join(item_categories().keys())
    return res


def _get_all_shelf_types():
    return "|".join(ShelfType.values)


urlpatterns = [
    path("wish/<str:item_uuid>", wish, name="wish"),
    path("follow/<str:item_uuid>", follow, name="follow"),
    path("mark/<str:item_uuid>", mark, name="mark"),
    path("cover_marks", cover_marks, name="cover_marks"),
    path("item/<str:item_uuid>/progress", book_progress, name="book_progress"),
    path("comment/<str:item_uuid>", comment, name="comment"),
    path(
        "comment/translate/<str:comment_uuid>",
        comment_translate,
        name="comment_translate",
    ),
    path("item/<str:item_uuid>/note", note_edit, name="note"),
    path("item/<str:item_uuid>/note/<str:note_uuid>", note_edit, name="note"),
    path("note/delete/<str:piece_uuid>", piece_delete, name="note_delete"),
    path("item/<str:item_uuid>/checkin", checkin_edit, name="checkin"),
    path(
        "item/<str:item_uuid>/checkin/<str:checkin_uuid>",
        checkin_edit,
        name="checkin",
    ),
    path("checkin/delete/<str:piece_uuid>", piece_delete, name="checkin_delete"),
    path("checkin/place/search", place_search, name="place_search"),
    path("checkin/place/pick", place_pick, name="place_pick"),
    path("checkin/place/near", place_near, name="place_near"),
    re_path(
        r"^checkin/(?P<checkin_uuid>[A-Za-z0-9]{21,22})$",
        checkin_retrieve,
        name="checkin_retrieve",
    ),
    re_path(
        r"^p/(?P<piece_uuid>[A-Za-z0-9]{21,22})$", piece_retrieve, name="piece_retrieve"
    ),
    path("piece/<str:piece_uuid>/replies", piece_replies, name="piece_replies"),
    path("@<str:handle>/posts/<int:post_pk>/", post_view, name="post_view"),
    path("post/<int:post_id>/translate", post_translate, name="post_translate"),
    path("post/<int:post_id>/vote", post_vote, name="post_vote"),
    path("post/<int:post_id>/flag", post_flag, name="post_flag"),
    path("post/<int:post_id>/replies", post_replies, name="post_replies"),
    path("post/<int:post_id>/delete", post_delete, name="post_delete"),
    path(
        "post/<int:post_id>/make_private",
        post_make_private,
        name="post_make_private",
    ),
    path("post/<int:post_id>/edit", post_edit, name="post_edit"),
    path("post/<int:post_id>/reply", post_reply, name="post_reply"),
    path("post/<int:post_id>/quote", post_quote, name="post_quote"),
    path("post/<int:post_id>/boost", post_boost, name="post_boost"),
    path("post/<int:post_id>/pin", post_pin, name="post_pin"),
    path("post/<int:post_id>/like", post_like, name="post_like"),
    path("post/<int:post_id>/unlike", post_unlike, name="post_unlike"),
    path("post/<int:post_id>/rsvp", post_rsvp, name="post_rsvp"),
    path("post/compose", post_compose, name="post_compose"),
    path("mark_log/<str:item_uuid>/<int:log_id>", mark_log, name="mark_log"),
    path(
        "add_to_collection/<str:item_uuid>", add_to_collection, name="add_to_collection"
    ),
    path(
        "save_as_dynamic_collection",
        save_as_dynamic_collection,
        name="save_as_dynamic_collection",
    ),
    path("event/compose", event_edit, name="event_compose"),
    path("event/mine", my_events, name="my_events"),
    path("event/calendar_link", calendar_link, name="calendar_link"),
    re_path(
        r"^calendar/(?P<token>[A-Za-z0-9_\-]{1,64})\.ics$",
        private_events_ics,
        name="private_events_ics",
    ),
    path("event/edit/<str:event_uuid>", event_edit, name="event_edit"),
    path("event/cancel/<str:event_uuid>", event_cancel, name="event_cancel"),
    path("event/delete/<str:piece_uuid>", piece_delete, name="event_delete"),
    re_path(
        r"^event/(?P<event_uuid>[A-Za-z0-9]{21,22})$",
        event_retrieve,
        name="event_retrieve",
    ),
    re_path(
        r"^event/(?P<event_uuid>[A-Za-z0-9]{21,22})\.ics$",
        event_ics,
        name="event_ics",
    ),
    re_path(
        r"^event/(?P<event_uuid>[A-Za-z0-9]{21,22})/atmosphere$",
        event_atmosphere,
        name="event_atmosphere",
    ),
    re_path(
        r"^event/place/(?P<place_uuid>[A-Za-z0-9]{21,22})\.ics$",
        place_events_ics,
        name="place_events_ics",
    ),
    path("article/compose", article_edit, name="article_compose"),
    path("article/edit/<str:article_uuid>", article_edit, name="article_edit"),
    path("article/delete/<str:piece_uuid>", piece_delete, name="article_delete"),
    path(
        "article/translate/<str:article_uuid>",
        article_translate,
        name="article_translate",
    ),
    re_path(
        r"^article/(?P<article_uuid>[A-Za-z0-9]{21,22})$",
        article_retrieve,
        name="article_retrieve",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/articles/$",
        user_article_list,
        name="user_article_list",
    ),
    path("review/<str:review_uuid>", review_retrieve, name="review_retrieve"),
    path(
        "review/translate/<str:review_uuid>", review_translate, name="review_translate"
    ),
    path("upload_image/", upload_image, name="upload_image"),
    path("review/create/<str:item_uuid>/", review_edit, name="review_create"),
    path(
        "review/edit/<str:item_uuid>/<str:review_uuid>", review_edit, name="review_edit"
    ),
    path("review/delete/<str:piece_uuid>", piece_delete, name="review_delete"),
    re_path(
        r"^collection/(?P<collection_uuid>[A-Za-z0-9]{21,22})$",
        collection_retrieve,
        name="collection_retrieve",
    ),
    re_path(
        r"^collection/(?P<collection_uuid>[A-Za-z0-9]{21,22})/items$",
        collection_ap_items,
        name="collection_ap_items",
    ),
    re_path(
        r"^collection/(?P<collection_uuid>[A-Za-z0-9]{21,22})/$",
        collection_retrieve_redirect,
        name="collection_retrieve_redirect",
    ),
    # Aliases of the three canonical piece pages under the owner's profile
    # path. standard.site forms a document's canonical URL by joining the
    # publication ``url`` (the owner's profile) with the document ``path``,
    # so these are the URLs that join has to resolve to; the pages keep
    # pointing ``rel=canonical`` at the ``/<type>/<uuid>`` form. The views
    # 404 when the handle does not own the piece, otherwise a document
    # could claim another identity's publication.
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/article/(?P<article_uuid>[A-Za-z0-9]{21,22})$",
        article_retrieve,
        name="user_article_retrieve",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/review/(?P<review_uuid>[A-Za-z0-9]{21,22})$",
        review_retrieve,
        name="user_review_retrieve",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/collection/(?P<collection_uuid>[A-Za-z0-9]{21,22})$",
        collection_retrieve,
        name="user_collection_retrieve",
    ),
    path("collection/create/", collection_edit, name="collection_create"),
    path(
        "collection/edit/<str:collection_uuid>", collection_edit, name="collection_edit"
    ),
    path("collection/delete/<str:piece_uuid>", piece_delete, name="collection_delete"),
    path(
        "collection/share/<str:collection_uuid>",
        collection_share,
        name="collection_share",
    ),
    path(
        "collection/<str:collection_uuid>/edit_items",
        collection_edit_items,
        name="collection_edit_items",
    ),
    path(
        "collection/<str:collection_uuid>/profile_items",
        profile_collection_items,
        name="profile_collection_items",
    ),
    path(
        "users/<str:user_name>/profile/created_collections",
        profile_created_collections,
        name="profile_created_collections",
    ),
    path(
        "users/<str:user_name>/profile/liked_collections",
        profile_liked_collections,
        name="profile_liked_collections",
    ),
    path(
        "users/<str:user_name>/profile/articles",
        profile_articles,
        name="profile_articles",
    ),
    path(
        "users/<str:user_name>/profile/<str:category>/<str:shelf_type>/items",
        profile_shelf_items,
        name="profile_shelf_items",
    ),
    path(
        "users/<str:handle>/shelf/<str:shelf_type>",
        shelf_ap_retrieve,
        name="shelf_ap_retrieve",
    ),
    path(
        "users/<str:handle>/shelf/<str:shelf_type>/items",
        shelf_ap_items,
        name="shelf_ap_items",
    ),
    path(
        "collection/<str:collection_uuid>/append_item",
        collection_append_item,
        name="collection_append_item",
    ),
    path(
        "collection/<str:collection_uuid>/remove_item/<str:item_uuid>",
        collection_remove_item,
        name="collection_remove_item",
    ),
    path(
        "collection/<str:collection_uuid>/collection_update_member_order",
        collection_update_member_order,
        name="collection_update_member_order",
    ),
    path(
        "collection/<str:collection_uuid>/update_item_note/<str:item_uuid>",
        collection_update_item_note,
        name="collection_update_item_note",
    ),
    path(
        "collection/<str:collection_uuid>/add_featured",
        collection_add_featured,
        name="collection_add_featured",
    ),
    path(
        "collection/<str:collection_uuid>/remove_featured",
        collection_remove_featured,
        name="collection_remove_featured",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/(?P<shelf_type>"
        + _get_all_shelf_types()
        + ")/(?P<item_category>"
        + _get_all_categories()
        + ")/$",
        user_mark_list,
        name="user_mark_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/reviewed/(?P<item_category>"
        + _get_all_categories()
        + ")/$",
        user_review_list,
        name="user_review_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/tags/(?P<tag_title>.+)/$",
        user_tag_member_list,
        name="user_tag_member_list",
    ),
    path(
        "tag/edit",
        user_tag_edit,
        name="user_tag_edit",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/collections/$",
        user_collection_list,
        name="user_collection_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/like/collections/$",
        user_liked_collection_list,
        name="user_liked_collection_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/posts/$",
        user_post_list,
        name="user_post_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/posts/(?P<tab>boosts|likes|bookmarks)/$",
        user_post_list,
        name="user_post_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/tags/$",
        user_tag_list,
        name="user_tag_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/(?P<list_type>following|followers|mutuals|groups)/$",
        user_follow_list,
        name="user_follow_list",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/$", profile, name="user_profile"
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/\.well-known/site\.standard\.publication$",
        standard_site_publication,
        name="standard_site_publication",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/calendar_data$",
        user_calendar_data,
        name="user_calendar_data",
    ),
    re_path(
        r"^users/(?P<user_name>[~A-Za-z0-9_\-.@]+)/profile/posts$",
        profile_posts_data,
        name="profile_posts_data",
    ),
    path("users/<str:username>/feed/reviews/", ReviewFeed(), name="review_feed"),
    path("users/<str:username>/feed/articles/", ArticleFeed(), name="article_feed"),
    path(
        "users/<str:user_name>/feed/events.ics",
        user_events_ics,
        name="user_events_ics",
    ),
    path("wrapped/", wrapped_year, name="wrapped_current_year"),
    path("wrapped/<int:year>/", wrapped_year, name="wrapped"),
    path("wrapped/<int:year>/generate", wrapped_generate, name="wrapped_generate"),
    path("wrapped/<int:year>/delete", wrapped_delete, name="wrapped_delete"),
    path("wrapped/<int:year>/refresh", wrapped_refresh, name="wrapped_refresh"),
    path("wrapped/<int:year>/status", wrapped_status, name="wrapped_status"),
    path("wrapped/<int:year>/save", wrapped_save, name="wrapped_save"),
    path("wrapped/<int:year>/share", wrapped_share, name="wrapped_share"),
    path("wrapped/lookup", wrapped_lookup, name="wrapped_lookup"),
    path("wrapped/<int:year>/words", wrapped_words, name="wrapped_words"),
    path("wrapped/cover/<path:name>", wrapped_cover, name="wrapped_cover"),
    path("wrapped/avatar/<int:identity_id>", wrapped_avatar, name="wrapped_avatar"),
    path(
        "users/<str:user_name>/wrapped/<int:year>/", wrapped_page, name="wrapped_page"
    ),
]
