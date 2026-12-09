from django.urls import path

from .views import *

app_name = "users"
urlpatterns = [
    path("login", login, name="login"),
    path("login/proof", login_proof, name="login_proof"),
    path("register", register, name="register"),
    path("captcha", registration_captcha, name="captcha"),
    path(
        "captcha/tile/<str:token>",
        registration_captcha_tile,
        name="captcha_tile",
    ),
    path("fetch_refresh", fetch_refresh, name="fetch_refresh"),
    path("data", data, name="data"),
    path("info", account_info, name="info"),
    path("profile", account_profile, name="profile"),
    path("relations/<str:typ>/", account_relations, name="relations"),
    path("task/<str:task_type>/status", user_task_status, name="user_task_status"),
    path(
        "task/<str:task_type>/download", user_task_download, name="user_task_download"
    ),
    path("data/import/goodreads", import_goodreads, name="import_goodreads"),
    path("data/import/rym", import_rym_upload, name="import_rym_upload"),
    path("data/import/rym/preview", rym_preview, name="rym_preview"),
    path("data/import/rym/row/<int:i>", rym_save_row, name="rym_save_row"),
    path("data/import/rym/confirm", rym_confirm, name="rym_confirm"),
    path("data/import/rym/cancel", rym_cancel, name="rym_cancel"),
    path("data/import/rym/download", rym_download, name="rym_download"),
    path("data/import/storygraph", import_storygraph, name="import_storygraph"),
    path(
        "data/import/storygraph/preview", storygraph_preview, name="storygraph_preview"
    ),
    path(
        "data/import/storygraph/row/<int:i>",
        storygraph_save_row,
        name="storygraph_save_row",
    ),
    path(
        "data/import/storygraph/confirm", storygraph_confirm, name="storygraph_confirm"
    ),
    path("data/import/storygraph/cancel", storygraph_cancel, name="storygraph_cancel"),
    path(
        "data/import/storygraph/download",
        storygraph_download,
        name="storygraph_download",
    ),
    path("data/import/hardcover", import_hardcover, name="import_hardcover"),
    path("data/import/hardcover/preview", hardcover_preview, name="hardcover_preview"),
    path(
        "data/import/hardcover/row/<int:i>",
        hardcover_save_row,
        name="hardcover_save_row",
    ),
    path("data/import/hardcover/confirm", hardcover_confirm, name="hardcover_confirm"),
    path("data/import/hardcover/cancel", hardcover_cancel, name="hardcover_cancel"),
    path(
        "data/import/hardcover/download",
        hardcover_download,
        name="hardcover_download",
    ),
    path("data/import/douban", import_douban, name="import_douban"),
    path("data/import/letterboxd", import_letterboxd, name="import_letterboxd"),
    path("data/import/trakt", import_trakt, name="import_trakt"),
    path("data/import/opml", import_opml, name="import_opml"),
    path("data/import/steam", import_steam, name="import_steam"),
    path(
        "data/import/steam/openid/start",
        steam_openid_start,
        name="steam_openid_start",
    ),
    path(
        "data/import/steam/openid/callback",
        steam_openid_callback,
        name="steam_openid_callback",
    ),
    path("data/import/steam/config", steam_import_page, name="steam_import_page"),
    path("data/import/neodb", import_neodb, name="import_neodb"),
    path("data/import/wordpress", import_wordpress, name="import_wordpress"),
    path("data/import/twitter", import_twitter, name="import_twitter"),
    path("data/import/mastodon", import_mastodon, name="import_mastodon"),
    path("data/import/swarm", import_swarm, name="import_swarm"),
    path("data/import/anchor", import_anchor, name="import_anchor"),
    path(
        "data/import/swarm/cancel",
        checkin_import_cancel,
        {"key": "swarm"},
        name="import_swarm_cancel",
    ),
    path(
        "data/import/anchor/cancel",
        checkin_import_cancel,
        {"key": "anchor"},
        name="import_anchor_cancel",
    ),
    path("data/export/reviews", export_reviews, name="export_reviews"),
    path("data/export/marks", export_marks, name="export_marks"),
    path("data/export/csv", export_csv, name="export_csv"),
    path("data/export/ndjson", export_ndjson, name="export_ndjson"),
    path("data/export/wordpress", export_wordpress, name="export_wordpress"),
    path("data/make_private", make_posts_private, name="make_posts_private"),
    path(
        "data/make_private/stop",
        make_posts_private_stop,
        name="make_posts_private_stop",
    ),
    path("crossposts", crossposts, name="crossposts"),
    path(
        "crossposts/<int:retry_id>/retry",
        crosspost_retry,
        name="crosspost_retry",
    ),
    path(
        "crossposts/<int:retry_id>/dismiss",
        crosspost_dismiss,
        name="crosspost_dismiss",
    ),
    path(
        "crossposts/<int:retry_id>/status",
        crosspost_status,
        name="crosspost_status",
    ),
    path("data/sync_mastodon", sync_mastodon, name="sync_mastodon"),
    path(
        "data/sync_mastodon_preference",
        sync_mastodon_preference,
        name="sync_mastodon_preference",
    ),
    path("data/clear_data", clear_data, name="clear_data"),
    path("data/logout_everywhere", logout_everywhere, name="logout_everywhere"),
    path("preferences", preferences, name="preferences"),
    path(
        "preferences/apps/create", authorized_app_create, name="authorized_app_create"
    ),
    path(
        "preferences/apps/revoke", authorized_app_revoke, name="authorized_app_revoke"
    ),
    path("preferences/migrate_in", migrate_in, name="migrate_in"),
    path("preferences/migrate_out", migrate_out, name="migrate_out"),
    path("data/social_graph/import", import_social_graph, name="import_social_graph"),
    path(
        "data/social_graph/export/<str:export_type>",
        export_social_graph_csv,
        name="export_social_graph_csv",
    ),
    path(
        "passkey/register/options",
        passkey_register_options,
        name="passkey_register_options",
    ),
    path(
        "passkey/register/verify",
        passkey_register_verify,
        name="passkey_register_verify",
    ),
    path(
        "passkey/login/options",
        passkey_login_options,
        name="passkey_login_options",
    ),
    path(
        "passkey/login/verify",
        passkey_login_verify,
        name="passkey_login_verify",
    ),
    path("passkey/delete", passkey_delete, name="passkey_delete"),
    path("passkey/rename", passkey_rename, name="passkey_rename"),
    path("logout", logout, name="logout"),
    path("layout", set_layout, name="set_layout"),
    path("follow/<str:user_name>", follow, name="follow"),
    path("unfollow/<str:user_name>", unfollow, name="unfollow"),
    path(
        "accept_follow_request/<str:user_name>",
        accept_follow_request,
        name="accept_follow_request",
    ),
    path(
        "reject_follow_request/<str:user_name>",
        reject_follow_request,
        name="reject_follow_request",
    ),
    path("mute/<str:user_name>", mute, name="mute"),
    path("unmute/<str:user_name>", unmute, name="unmute"),
    path("block/<str:user_name>", block, name="block"),
    path("unblock/<str:user_name>", unblock, name="unblock"),
    path(
        "mark_announcements_read/",
        mark_announcements_read,
        name="mark_announcements_read",
    ),
    path(
        "announcements/",
        announcements,
        name="announcements",
    ),
    path("notice/<str:notice>/close", close_notice_view, name="close_notice"),
]
