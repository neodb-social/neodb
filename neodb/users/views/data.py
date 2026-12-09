import copy
import csv
import datetime
import logging
import math
import os
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import django_rq
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import BadRequest
from django.db.models import Min
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.http import require_http_methods

from catalog.common import SiteManager
from catalog.models import Item, SiteName
from catalog.recommendation import forget_for_user
from catalog.sites import FediverseInstance
from common.models import SiteConfig
from common.models.lang import base_language_choices
from common.sentry import record_activity
from common.storage import (
    local_media_file,
    local_media_path,
    media_exists,
    media_key,
    media_url,
    open_media,
    save_media_file,
    save_upload,
)
from common.utils import PageLinksGenerator, int_param
from journal.exporters import (
    CsvExporter,
    DoufenExporter,
    NdjsonExporter,
    WordpressExporter,
)
from journal.importers import (
    AnchorImporter,
    CsvImporter,
    DoubanImporter,
    GoodreadsImporter,
    HardcoverImporter,
    LetterboxdImporter,
    MastodonImporter,
    NdjsonImporter,
    OPMLImporter,
    RymImporter,
    SteamImporter,
    StoryGraphImporter,
    SwarmImporter,
    TraktImporter,
    TwitterImporter,
    WordpressImporter,
)
from journal.importers.checkin import MAX_LOOKUPS, place_search_on
from journal.importers.hardcover import privacy_to_visibility
from journal.jobs.make_private import MakePostsPrivate
from journal.importers.rym import update_row_in_matched_file
from journal.models import CrosspostRetry, Piece, ShelfType
from journal.models.common import VisibilityType
from takahe.models import InboxMessage
from takahe.utils import Takahe
from users.models import Task, User
from users.models.webhook import has_live_token, remove_webhook
from users.notices import notice_closed

from common.utils import AuthedHttpRequest

from .account import clear_preference_cache

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

logger = logging.getLogger(__name__)


def preferences(request):
    if not request.user.is_authenticated:
        return render(request, "users/preferences_anonymous.html")
    preference = request.user.preference
    identity = request.user.identity
    if request.method == "POST":
        identity.anonymous_viewable = bool(request.POST.get("anonymous_viewable"))
        identity.save(update_fields=["anonymous_viewable"])
        tidentity = Takahe.get_identity(identity.pk)
        tidentity.indexable = bool(request.POST.get("anonymous_viewable"))
        tidentity.save(update_fields=["indexable"])

        preference.default_visibility = int_param(request.POST, "default_visibility", 0)
        preference.mastodon_default_repost = (
            int_param(request.POST, "mastodon_default_repost", 0) == 1
        )
        preference.mastodon_boost_enabled = (
            int_param(request.POST, "mastodon_boost_enabled", 0) == 1
        )
        preference.bluesky_publish_records = (
            int_param(request.POST, "bluesky_publish_records", 0) == 1
        )
        preference.classic_homepage = int_param(request.POST, "classic_homepage", 0)
        hidden = request.POST.getlist("hidden_categories")
        categories_changed = set(hidden) != set(preference.hidden_categories)
        preference.hidden_categories = hidden
        preference.disabled_search_sources = request.POST.getlist(
            "disabled_search_sources"
        )
        preference.auto_bookmark_cats = request.POST.getlist("auto_bookmark_cats")
        preference.post_public_mode = int_param(request.POST, "post_public_mode", 0)
        preference.show_last_edit = bool(request.POST.get("show_last_edit"))
        preference.mastodon_repost_mode = int_param(
            request.POST, "mastodon_repost_mode", 0
        )
        preference.mastodon_append_tag = request.POST.get(
            "mastodon_append_tag", ""
        ).strip()
        preference.disable_recommendations = bool(
            request.POST.get("disable_recommendations")
        )
        preference.auto_note_on_reply = bool(request.POST.get("auto_note_on_reply"))
        update_fields = [
            "default_visibility",
            "post_public_mode",
            "classic_homepage",
            "mastodon_append_tag",
            "auto_bookmark_cats",
            "mastodon_repost_mode",
            "mastodon_default_repost",
            "mastodon_boost_enabled",
            "bluesky_publish_records",
            "show_last_edit",
            "hidden_categories",
            "disabled_search_sources",
            "disable_recommendations",
            "auto_note_on_reply",
        ]
        # the select is only on the page with the site option on; without it
        # a save must keep the stored list
        languages_changed = False
        if SiteConfig.system.discover_user_languages:
            valid = {code for code, _name in base_language_choices()}
            languages = [
                code
                for code in request.POST.getlist("catalog_languages")
                if code in valid
            ]
            languages_changed = languages != preference.catalog_languages
            preference.catalog_languages = languages
            update_fields.append("catalog_languages")
        preference.save(update_fields=update_fields)
        if languages_changed or categories_changed:
            forget_for_user(request.user)
        lang = request.POST.get("language")
        if lang in dict(settings.LANGUAGES).keys() and lang != request.user.language:
            request.user.language = lang
            translation.activate(lang)
            request.LANGUAGE_CODE = translation.get_language()
            request.user.save(update_fields=["language"])
        clear_preference_cache(request)
    names = {s.SITE_NAME for s in SiteManager.get_sites_for_search()}
    names.add(FediverseInstance.SITE_NAME)
    search_sources = sorted(
        [n for n in SiteName if n in names and n != SiteName.Unknown],
        key=lambda n: str(n.label),
    )
    return render(
        request,
        "users/preferences.html",
        {
            "enable_local_only": SiteConfig.system.enable_local_only,
            "search_sources": search_sources,
            "enable_recommendations": SiteConfig.system.enable_recommendations,
            "enable_catalog_languages": SiteConfig.system.discover_user_languages,
            "catalog_language_choices": base_language_choices(),
        },
    )


@dataclass(frozen=True)
class ImportSource:
    key: str
    name: str
    heading: "StrOrPromise"
    group: "StrOrPromise"
    url_name: str
    importers: tuple[type[Task], ...]
    # name of a SiteConfig.system switch that must be on for the source to show
    flag: str = ""
    # whether the tile of the source shows for a member; its page always
    # renders, and tells what is missing
    shown: Callable[[User], bool] | None = None
    # a line under the name on the tile
    note: "StrOrPromise" = ""

    def enabled(self) -> bool:
        return not self.flag or bool(getattr(SiteConfig.system, self.flag))

    def shown_to(self, user: User) -> bool:
        return self.shown is None or self.shown(user)

    def latest_task(self, user: User) -> Task | None:
        latest = None
        for cls in self.importers:
            task = cls.latest_task(user)
            if task and (latest is None or task.created_time > latest.created_time):
                latest = task
        return latest


_BOOKS = gettext_lazy("Books")
_SCREEN = gettext_lazy("Movie & TV")
_MUSIC = gettext_lazy("Music")
_GAMES = gettext_lazy("Games")
_PODCASTS = gettext_lazy("Podcasts")
_PLACES = gettext_lazy("Places")
_ALL = gettext_lazy("All categories")
_POSTS = gettext_lazy("Import posts and articles")
_ANCHOR_CLOSED = gettext_lazy(
    "Anchor has closed; this reads the check-ins that remain in your ATProto repository."
)

IMPORT_SOURCES = (
    ImportSource(
        "goodreads",
        "Goodreads",
        gettext_lazy("Import from Goodreads"),
        _BOOKS,
        "users:import_goodreads",
        (GoodreadsImporter,),
    ),
    ImportSource(
        "storygraph",
        "StoryGraph",
        gettext_lazy("Import from StoryGraph"),
        _BOOKS,
        "users:import_storygraph",
        (StoryGraphImporter,),
    ),
    ImportSource(
        "hardcover",
        "Hardcover",
        gettext_lazy("Import from Hardcover"),
        _BOOKS,
        "users:import_hardcover",
        (HardcoverImporter,),
    ),
    ImportSource(
        "letterboxd",
        "Letterboxd",
        gettext_lazy("Import from Letterboxd"),
        _SCREEN,
        "users:import_letterboxd",
        (LetterboxdImporter,),
    ),
    ImportSource(
        "trakt",
        "Trakt",
        gettext_lazy("Import from Trakt"),
        _SCREEN,
        "users:import_trakt",
        (TraktImporter,),
    ),
    ImportSource(
        "rym",
        "RateYourMusic",
        gettext_lazy("Import from RateYourMusic"),
        _MUSIC,
        "users:import_rym_upload",
        (RymImporter,),
    ),
    ImportSource(
        "steam",
        "Steam",
        gettext_lazy("Import from Steam wishlist / library"),
        _GAMES,
        "users:import_steam",
        (SteamImporter,),
    ),
    ImportSource(
        "opml",
        "OPML",
        gettext_lazy("Import podcast subscriptions"),
        _PODCASTS,
        "users:import_opml",
        (OPMLImporter,),
    ),
    ImportSource(
        "swarm",
        "Swarm",
        gettext_lazy("Import check-ins from Foursquare Swarm"),
        _PLACES,
        "users:import_swarm",
        (SwarmImporter,),
    ),
    ImportSource(
        "anchor",
        "Anchor",
        gettext_lazy("Import check-ins from Anchor"),
        _PLACES,
        "users:import_anchor",
        (AnchorImporter,),
        shown=lambda user: user.bluesky is not None,
        note=_ANCHOR_CLOSED,
    ),
    ImportSource(
        "neodb",
        "NeoDB",
        gettext_lazy("Import NeoDB archive"),
        _ALL,
        "users:import_neodb",
        (NdjsonImporter, CsvImporter),
    ),
    ImportSource(
        "douban",
        "Douban",
        gettext_lazy("Import marks and reviews from Doufen / NiceDB"),
        _ALL,
        "users:import_douban",
        (DoubanImporter,),
    ),
    ImportSource(
        "wordpress",
        "WordPress",
        gettext_lazy("Import articles from WordPress"),
        _POSTS,
        "users:import_wordpress",
        (WordpressImporter,),
    ),
    ImportSource(
        "mastodon",
        "Mastodon",
        gettext_lazy("Import Mastodon archive"),
        _POSTS,
        "users:import_mastodon",
        (MastodonImporter,),
        "enable_import_mastodon",
    ),
    ImportSource(
        "twitter",
        "X / Twitter",
        gettext_lazy("Import Twitter / X archive"),
        _POSTS,
        "users:import_twitter",
        (TwitterImporter,),
        "enable_import_twitter",
    ),
)
IMPORT_SOURCE_MAP = {s.key: s for s in IMPORT_SOURCES}

EXPORTS = (
    (NdjsonExporter, "NDJSON"),
    (CsvExporter, "CSV"),
    (WordpressExporter, "WordPress"),
)
RECENT_ACTIVITY_LIMIT = 5
# matches _neodb_import_in_progress: a task untouched for this long is
# taken as one whose worker died
IMPORT_STALE_AFTER = datetime.timedelta(hours=1)


def _running_import(user: User) -> Task | None:
    # every active task counts, not just the latest of each type: an older
    # import can still be running behind a newer one that already finished
    return (
        Task.objects.filter(
            user=user,
            type__in=[
                cls._meta.label_lower for s in IMPORT_SOURCES for cls in s.importers
            ],
            state__in=[Task.States.pending, Task.States.started],
            edited_time__gt=timezone.now() - IMPORT_STALE_AFTER,
        )
        .order_by("-created_time")
        .first()
    )


def _import_page(
    request: AuthedHttpRequest, key: str, extra: dict[str, Any] | None = None
) -> HttpResponse:
    source = IMPORT_SOURCE_MAP[key]
    if not source.enabled():
        return redirect(reverse("users:data"))
    return render(
        request,
        f"users/import/{key}.html",
        {
            "source": source,
            "task": source.latest_task(request.user),
            "running_import": _running_import(request.user),
            **(extra or {}),
        },
    )


@login_required
def data(request):
    current_year = datetime.date.today().year
    queryset = request.user.identity.shelf_manager.get_shelf(
        ShelfType.COMPLETE
    ).members.all()
    start_date = queryset.aggregate(Min("created_time"))["created_time__min"]
    start_year = start_date.year if start_date else current_year
    years = list(range(current_year, start_year - 1, -1))

    sources = [s for s in IMPORT_SOURCES if s.enabled() and s.shown_to(request.user)]
    source_tasks = {s.key: s.latest_task(request.user) for s in sources}
    import_groups: "dict[StrOrPromise, list[tuple[ImportSource, Task | None]]]" = {}
    for s in sources:
        import_groups.setdefault(s.group, []).append((s, source_tasks[s.key]))
    post_sources = import_groups.pop(_POSTS, [])

    export_tasks = {cls: cls.latest_task(request.user) for cls, _name in EXPORTS}
    activity = [
        (s.name, reverse(s.url_name), True, task)
        for s in sources
        if (task := source_tasks[s.key])
    ] + [
        (name, reverse("users:data") + "#export", False, task)
        for cls, name in EXPORTS
        if (task := export_tasks[cls])
    ]
    activity.sort(key=lambda row: row[3].created_time, reverse=True)

    return render(
        request,
        "users/data.html",
        {
            "activity": activity[:RECENT_ACTIVITY_LIMIT],
            "import_groups": import_groups.items(),
            "post_sources": post_sources,
            "csv_export_task": export_tasks[CsvExporter],
            "ndjson_export_task": export_tasks[NdjsonExporter],
            "wordpress_export_task": export_tasks[WordpressExporter],
            **_make_private_context(request.user),
            "years": years,
        },
    )


def _make_private_context(user: User) -> dict:
    return {"make_private_task": MakePostsPrivate.latest_task(user)}


def _make_private_section(request: AuthedHttpRequest) -> HttpResponse:
    if request.headers.get("HX-Request"):
        return render(
            request,
            "users/_make_private_section.html",
            _make_private_context(request.user),
        )
    return redirect(reverse("users:data") + "#make-private")


@login_required
@require_http_methods(["POST"])
def make_posts_private(request: AuthedHttpRequest) -> HttpResponse:
    scope = request.POST.get("scope", "")
    if scope not in MakePostsPrivate.SCOPES:
        raise BadRequest(_("Invalid parameter"))
    if not MakePostsPrivate.running(request.user):
        MakePostsPrivate.start(request.user, scope)
    return _make_private_section(request)


@login_required
@require_http_methods(["POST"])
def make_posts_private_stop(request: AuthedHttpRequest) -> HttpResponse:
    task = MakePostsPrivate.running(request.user)
    if task:
        task.stop()
    return _make_private_section(request)


@login_required
def user_task_status(request, task_type: str):
    match task_type:
        case "journal.csvimporter":
            task_cls = CsvImporter
        case "journal.ndjsonimporter":
            task_cls = NdjsonImporter
        case "journal.csvexporter":
            task_cls = CsvExporter
        case "journal.ndjsonexporter":
            task_cls = NdjsonExporter
        case "journal.letterboxdimporter":
            task_cls = LetterboxdImporter
        case "journal.goodreadsimporter":
            task_cls = GoodreadsImporter
        case "journal.storygraphimporter":
            task_cls = StoryGraphImporter
        case "journal.hardcoverimporter":
            task_cls = HardcoverImporter
        case "journal.opmlimporter":
            task_cls = OPMLImporter
        case "journal.doubanimporter":
            task_cls = DoubanImporter
        case "journal.steamimporter":
            task_cls = SteamImporter
        case "journal.traktimporter":
            task_cls = TraktImporter
        case "journal.rymimporter":
            task_cls = RymImporter
        case "journal.wordpressimporter":
            task_cls = WordpressImporter
        case "journal.twitterimporter":
            task_cls = TwitterImporter
        case "journal.mastodonimporter":
            task_cls = MastodonImporter
        case "journal.swarmimporter":
            task_cls = SwarmImporter
        case "journal.anchorimporter":
            task_cls = AnchorImporter
        case "journal.wordpressexporter":
            task_cls = WordpressExporter
        case "journal.makepostsprivate":
            task_cls = MakePostsPrivate
        case _:
            return redirect(reverse("users:data"))
    task = task_cls.latest_task(request.user)
    if request.GET.get("compact"):
        return render(
            request, "users/user_task_status.html", {"task": task, "compact": True}
        )
    if task_cls is MakePostsPrivate and not (
        isinstance(task, MakePostsPrivate) and task.is_running
    ):
        # finished or stopped: bring the form back in place of the stop button
        response = _make_private_section(request)
        response["HX-Retarget"] = "#make-private-section"
        response["HX-Reswap"] = "innerHTML"
        return response
    if (
        task_cls in CHECKIN_IMPORTERS
        and task
        and task.state not in (Task.States.pending, Task.States.started)
    ):
        # ended: the form comes back in place of the cancel button
        key = "swarm" if task_cls is SwarmImporter else "anchor"
        response = _checkin_import_page(request, key)
        response["HX-Retarget"] = "#checkin-import"
        response["HX-Reselect"] = "#checkin-import"
        response["HX-Reswap"] = "outerHTML"
        return response
    if (
        task
        and task.state == Task.States.complete
        and task.metadata.get("phase") in ("preview", "done")
    ):
        # Matching or importing just finished — swap the whole section
        # so the cancel button is replaced by the Review/Download/upload UI.
        # The poller lives in the status div, so retarget the swap to the
        # section container to avoid nesting a section inside the old one.
        if task_cls is RymImporter:
            response = render(request, "users/_rym_section.html", {"rym_task": task})
            response["HX-Retarget"] = "#rym"
            response["HX-Reswap"] = "innerHTML"
            return response
        if task_cls is StoryGraphImporter:
            response = render(
                request,
                "users/_storygraph_section.html",
                {"storygraph_task": task},
            )
            response["HX-Retarget"] = "#storygraph"
            response["HX-Reswap"] = "innerHTML"
            return response
        if task_cls is HardcoverImporter:
            response = render(
                request,
                "users/_hardcover_section.html",
                {"hardcover_task": task},
            )
            response["HX-Retarget"] = "#hardcover"
            response["HX-Reswap"] = "innerHTML"
            return response
    return render(request, "users/user_task_status.html", {"task": task})


def _download_response(path: str, content_type: str, filename: str) -> HttpResponse:
    """Serve a stored file as a download.

    nginx serves the local media tree, so it does the sending there; a remote
    backend serves the object itself, and the browser is sent to it. The key
    ends with ``filename`` so that redirected download is named too.
    """
    if local_media_path(path) is None:
        return redirect(media_url(path))
    response = HttpResponse()
    response["X-Accel-Redirect"] = settings.MEDIA_URL + media_key(path)
    response["Content-Type"] = content_type
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def user_task_download(request, task_type: str):
    # WXR is served as a bare .xml: WordPress's importer takes the XML file
    # directly, so zipping it would only make the user unpack it first.
    match task_type:
        case "journal.csvexporter":
            task_cls = CsvExporter
            extension, content_type = "zip", "application/zip"
        case "journal.ndjsonexporter":
            task_cls = NdjsonExporter
            extension, content_type = "zip", "application/zip"
        case "journal.wordpressexporter":
            task_cls = WordpressExporter
            extension, content_type = "xml", "application/xml"
        case _:
            return redirect(reverse("users:data"))
    task = task_cls.latest_task(request.user)
    if not task or task.state != Task.States.complete or not task.metadata.get("file"):
        messages.add_message(request, messages.ERROR, _("Export file not available."))
        return redirect(reverse("users:data"))
    return _download_response(
        task.metadata["file"], content_type, f"{task.filename}.{extension}"
    )


@login_required
def export_reviews(request):
    if request.method != "POST":
        return redirect(reverse("users:data"))
    return render(request, "users/data.html")


@login_required
def export_marks(request):
    # TODO: deprecated
    if request.method == "POST":
        DoufenExporter.create(request.user).enqueue()
        record_activity("export", "web")
        messages.add_message(request, messages.INFO, _("Generating exports."))
        return redirect(reverse("users:data"))
    else:
        task = DoufenExporter.latest_task(request.user)
        if not task or task.state != Task.States.complete:
            messages.add_message(
                request, messages.ERROR, _("Export file not available.")
            )
            return redirect(reverse("users:data"))
        try:
            with open_media(task.metadata["file"]) as fh:
                response = HttpResponse(
                    fh.read(), content_type="application/vnd.ms-excel"
                )
                response["Content-Disposition"] = 'attachment;filename="marks.xlsx"'
                return response
        except Exception:
            messages.add_message(
                request, messages.ERROR, _("Export file expired. Please export again.")
            )
            return redirect(reverse("users:data"))


@login_required
def export_csv(request):
    if request.method == "POST":
        task = CsvExporter.latest_task(request.user)
        if (
            task
            and task.state not in [Task.States.complete, Task.States.failed]
            and task.created_time > (timezone.now() - datetime.timedelta(hours=1))
        ):
            messages.add_message(
                request, messages.INFO, _("Recent export still in progress.")
            )
            return redirect(reverse("users:data"))
        CsvExporter.create(request.user).enqueue()
        record_activity("export", "web")
        return redirect(
            reverse("users:user_task_status", args=("journal.csvexporter",))
        )
    return redirect(reverse("users:data"))


@login_required
def export_ndjson(request):
    if request.method == "POST":
        task = NdjsonExporter.latest_task(request.user)
        if (
            task
            and task.state not in [Task.States.complete, Task.States.failed]
            and task.created_time > (timezone.now() - datetime.timedelta(hours=1))
        ):
            messages.add_message(
                request, messages.INFO, _("Recent export still in progress.")
            )
            return redirect(reverse("users:data"))
        NdjsonExporter.create(request.user).enqueue()
        record_activity("export", "web")
        return redirect(
            reverse("users:user_task_status", args=("journal.ndjsonexporter",))
        )
    return redirect(reverse("users:data"))


@login_required
def export_wordpress(request):
    if request.method == "POST":
        task = WordpressExporter.latest_task(request.user)
        if (
            task
            and task.state not in [Task.States.complete, Task.States.failed]
            and task.created_time > (timezone.now() - datetime.timedelta(hours=1))
        ):
            messages.add_message(
                request, messages.INFO, _("Recent export still in progress.")
            )
            return redirect(reverse("users:data"))
        WordpressExporter.create(request.user).enqueue()
        record_activity("export", "web")
        return redirect(
            reverse("users:user_task_status", args=("journal.wordpressexporter",))
        )
    return redirect(reverse("users:data"))


@login_required
def import_wordpress(request):
    if request.method != "POST":
        return _import_page(request, "wordpress")
    if not WordpressImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.xml")
    task = WordpressImporter.create(
        request.user,
        visibility=int_param(request.POST, "visibility", 0),
        file=f,
    )
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


@login_required
def import_twitter(request):
    if request.method != "POST":
        return _import_page(request, "twitter")
    upload = request.FILES.get("file")
    if not TwitterImporter.validate_file(upload):
        raise BadRequest(_("Invalid file."))
    ext = ".zip" if zipfile.is_zipfile(upload) else ".js"
    upload.seek(0)
    f = save_upload(upload, settings.SYNC_FILE_PATH_ROOT, "x" + ext)
    task = TwitterImporter.create(
        request.user,
        visibility=int_param(request.POST, "visibility", 0),
        file=f,
    )
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


@login_required
def import_mastodon(request):
    if request.method != "POST":
        return _import_page(request, "mastodon")
    upload = request.FILES.get("file")
    if not MastodonImporter.validate_file(upload):
        raise BadRequest(_("Invalid file."))
    ext = ".zip" if zipfile.is_zipfile(upload) else ".json"
    upload.seek(0)
    f = save_upload(upload, settings.SYNC_FILE_PATH_ROOT, "mastodon" + ext)
    task = MastodonImporter.create(request.user, file=f)
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


CHECKIN_IMPORT_SOURCES = ("swarm", "anchor")
CHECKIN_IMPORTERS = (SwarmImporter, AnchorImporter)


def _running_checkin_import(user: User) -> Task | None:
    """The import of check-ins of either kind that is waiting or running for
    ``user``; one at a time runs, as the worker takes a lock of the member."""
    return (
        Task.objects.filter(
            user=user,
            type__in=[cls._meta.label_lower for cls in CHECKIN_IMPORTERS],
            state__in=[Task.States.pending, Task.States.started],
            edited_time__gt=timezone.now() - IMPORT_STALE_AFTER,
        )
        .order_by("-created_time")
        .first()
    )


def _checkin_import_page(request: AuthedHttpRequest, key: str) -> HttpResponse:
    return _import_page(
        request,
        key,
        {
            "place_search_on": place_search_on(),
            "max_lookups": MAX_LOOKUPS,
            "bluesky": request.user.bluesky,
            "default_visibility": VisibilityType.Private,
            "checkin_running": _running_checkin_import(request.user),
        },
    )


def _refuse_second_checkin_import(request: AuthedHttpRequest) -> None:
    if _running_checkin_import(request.user):
        raise BadRequest(
            _("An import of check-ins is running. Import again when it has ended.")
        )


def _checkin_import_visibility(request: AuthedHttpRequest) -> int:
    try:
        return VisibilityType(
            int_param(request.POST, "visibility", VisibilityType.Private)
        )
    except ValueError:
        raise BadRequest(_("Invalid parameter"))


@login_required
def import_swarm(request):
    if request.method != "POST":
        return _checkin_import_page(request, "swarm")
    _refuse_second_checkin_import(request)
    upload = request.FILES.get("file")
    if not SwarmImporter.validate_file(upload):
        raise BadRequest(_("Invalid file."))
    visibility = _checkin_import_visibility(request)
    ext = ".zip" if zipfile.is_zipfile(upload) else ".json"
    upload.seek(0)
    f = save_upload(upload, settings.SYNC_FILE_PATH_ROOT, "swarm" + ext)
    task = SwarmImporter.create(request.user, visibility=visibility, file=f)
    task.enqueue()
    record_activity("import", "web")
    # the page again, whose import section the form swaps in, with the
    # status and the cancel button
    return redirect(reverse("users:import_swarm"))


@login_required
def import_anchor(request):
    if request.method != "POST":
        return _checkin_import_page(request, "anchor")
    account = request.user.bluesky
    if account is None:
        raise BadRequest(_("Link an ATProto account first."))
    _refuse_second_checkin_import(request)
    visibility = _checkin_import_visibility(request)
    # the DID of the linked account, never one typed in
    task = AnchorImporter.create(request.user, visibility=visibility, did=account.uid)
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:import_anchor"))


@login_required
@require_http_methods(["POST"])
def checkin_import_cancel(request, key: str):
    if key not in CHECKIN_IMPORT_SOURCES:
        raise BadRequest(_("Invalid parameter"))
    source = IMPORT_SOURCE_MAP[key]
    task = source.latest_task(request.user)
    if task and task.state in (Task.States.pending, Task.States.started):
        pending = task.state == Task.States.pending
        task.metadata["phase"] = "cancelled"
        task.state = Task.States.failed
        task.message = _("Cancelled.")
        task.save(update_fields=["metadata", "state", "message"])
        if pending:
            # the job never runs now, so it never drops the upload
            task.cancel()
            task.delete_files()
    return redirect(reverse(source.url_name))


@login_required
def sync_mastodon(request):
    if request.method == "POST":
        request.user.sync_accounts_later()
        messages.add_message(request, messages.INFO, _("Sync in progress."))
    return redirect(reverse("users:info"))


@login_required
def sync_mastodon_preference(request):
    if request.method == "POST":
        request.user.preference.mastodon_skip_userinfo = (
            request.POST.get("mastodon_sync_userinfo", "") == ""
        )
        request.user.preference.mastodon_skip_relationship = (
            request.POST.get("mastodon_sync_relationship", "") == ""
        )
        request.user.preference.save()
        messages.add_message(request, messages.INFO, _("Settings saved."))
    return redirect(reverse("users:info"))


# retries stuck in "retrying" longer than this are flipped back to failed
_CROSSPOST_RETRY_TIMEOUT = datetime.timedelta(minutes=10)


def _crosspost_reauth_url(user, platform: str) -> str | None:
    if platform == "mastodon" and user.mastodon:
        return user.mastodon.get_reauthorize_url()
    if platform == "bluesky" and user.bluesky:
        return user.bluesky.get_reauthorize_url()
    return None


def _prepare_crosspost_row(user, retry: CrosspostRetry):
    retry.reauth_url = _crosspost_reauth_url(user, retry.platform)
    retry.platform_name = (
        "Misskey"
        if retry.platform == "mastodon" and user.mastodon and user.mastodon.is_misskey
        else retry.platform.title()
    )


def _render_crosspost_row(request, retry: CrosspostRetry):
    _prepare_crosspost_row(request.user, retry)
    return render(request, "users/_crosspost_row.html", {"retry": retry})


@login_required
def crossposts(request):
    retries = list(
        CrosspostRetry.objects.filter(user=request.user).order_by("-created_time")[:50]
    )
    # batch-resolve polymorphic pieces and their items to avoid per-row queries
    pieces = {
        p.pk: p for p in Piece.objects.filter(pk__in={r.piece_id for r in retries})
    }
    item_ids = {
        item_id for p in pieces.values() if (item_id := getattr(p, "item_id", None))
    }
    items = {i.pk: i for i in Item.objects.filter(pk__in=item_ids)}
    for retry in retries:
        piece = pieces.get(retry.piece_id)
        if piece:
            retry.piece = piece
            item_id = getattr(piece, "item_id", None)
            if item_id in items:
                setattr(piece, "item", items[item_id])
        _prepare_crosspost_row(request.user, retry)
    return render(
        request,
        "users/crossposts.html",
        {
            "retries": retries,
            "passkey_closed": notice_closed(request.user, "passkey"),
        },
    )


@login_required
@require_http_methods(["POST"])
def crosspost_retry(request, retry_id: int):
    retry = get_object_or_404(CrosspostRetry, pk=retry_id, user=request.user)
    if retry.state != CrosspostRetry.State.retrying:
        piece = retry.piece
        # pre-flight checks: the sync methods return early in these cases
        # without recording success or failure, which would leave the row
        # stuck in "retrying"
        if not getattr(request.user, retry.platform, None):
            retry.message = _("Account no longer linked.")
            retry.save(update_fields=["message", "edited_time"])
        elif retry.platform in ("threads", "bluesky") and piece.visibility != 0:
            retry.message = _("Content is no longer public.")
            retry.save(update_fields=["message", "edited_time"])
        else:
            retry.state = CrosspostRetry.State.retrying
            retry.message = ""
            retry.save(update_fields=["state", "message", "edited_time"])
            piece.sync_to_social_accounts(0, [retry.platform])
    return _render_crosspost_row(request, retry)


@login_required
@require_http_methods(["POST"])
def crosspost_dismiss(request, retry_id: int):
    CrosspostRetry.objects.filter(pk=retry_id, user=request.user).delete()
    return HttpResponse()


@login_required
def crosspost_status(request, retry_id: int):
    retry = CrosspostRetry.objects.filter(pk=retry_id, user=request.user).first()
    if not retry:
        # row deleted by a successful retry
        return render(request, "users/_crosspost_row.html", {"done": True})
    if (
        retry.state == CrosspostRetry.State.retrying
        and timezone.now() - retry.edited_time > _CROSSPOST_RETRY_TIMEOUT
    ):
        retry.state = CrosspostRetry.State.failed
        retry.message = _("Retry did not complete, please try again.")
        retry.save(update_fields=["state", "message", "edited_time"])
    return _render_crosspost_row(request, retry)


@login_required
def import_goodreads(request):
    if request.method != "POST":
        return _import_page(request, "goodreads")
    if not GoodreadsImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.csv")
    task = GoodreadsImporter.create(
        request.user,
        visibility=int_param(request.POST, "visibility", 0),
        file=f,
    )
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


def _matched_file_from_upload(path: str) -> str | None:
    """Store a copy of an already matched upload, if it is one.

    An export re-uploaded after a round trip carries a ``link`` column, which
    means phase 1 has nothing left to match. Returns the copy's storage key,
    or None when the upload still needs matching.
    """
    with local_media_file(path) as local_path:
        with open(local_path, encoding="utf-8-sig", newline="") as fp:
            try:
                headers = next(csv.reader(fp))
            except StopIteration:
                return None
        if "link" not in [h.strip() for h in headers]:
            return None
        matched = os.path.splitext(path)[0] + "-matched.csv"
        save_media_file(local_path, matched)
        return matched


def _rym_active_task(user):
    task = RymImporter.latest_task(user)
    if not task:
        return None
    if task.metadata.get("phase") not in ("matching", "preview", "importing", "done"):
        return None
    return task


@login_required
def import_rym_upload(request):
    if request.method != "POST":
        return _import_page(request, "rym")
    if not RymImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    # record once at import start; the confirm step re-enqueues the same task.
    record_activity("import", "web")
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.csv")
    uploaded_name = getattr(request.FILES["file"], "name", "rym_export.csv")
    # detect 'link' column for round-trip
    matched = _matched_file_from_upload(f)
    if matched:
        # already matched; skip phase 1
        task = RymImporter.create(
            request.user,
            phase="preview",
            file=f,
            matched_file=matched,
            filename_hint=uploaded_name,
            had_link_column=True,
        )
        task.state = Task.States.complete
        task.message = _("Loaded from uploaded matched file.")
        task.save(update_fields=["state", "message"])
        if request.headers.get("HX-Request"):
            return render(request, "users/_rym_section.html", {"rym_task": task})
        return redirect(reverse("users:import_rym_upload"))
    task = RymImporter.create(
        request.user,
        phase="matching",
        file=f,
        filename_hint=uploaded_name,
    )
    task.enqueue()
    if request.headers.get("HX-Request"):
        # Replace the section in place so the page doesn't reload during upload.
        return render(request, "users/_rym_section.html", {"rym_task": task})
    return redirect(reverse("users:import_rym_upload"))


@login_required
@require_http_methods(["POST"])
def rym_cancel(request):
    task = RymImporter.latest_task(request.user)
    if task and task.metadata.get("phase") in ("matching", "preview", "importing"):
        task.metadata["phase"] = "cancelled"
        task.state = Task.States.failed
        task.message = _("Cancelled.")
        task.save(update_fields=["metadata", "state", "message"])
        # Best-effort: drop the job if still queued. A running worker
        # picks up phase=cancelled on its next progress save and bails;
        # the not-yet-enqueued case (had_link round-trip) is skipped.
        if task.pk:
            try:
                django_rq.get_queue(task.TaskQueue).remove(task.job_id)
            except Exception as e:
                logger.warning(f"RYM cancel: failed to remove job: {e}")
    if request.headers.get("HX-Request"):
        return render(request, "users/_rym_section.html", {"rym_task": None})
    return redirect(reverse("users:import_rym_upload"))


@login_required
def rym_preview(request):
    task = _rym_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        messages.add_message(
            request, messages.ERROR, _("No RateYourMusic import to preview.")
        )
        return redirect(reverse("users:data"))
    if task.metadata.get("phase") == "done":
        # import already applied; preview/matched-CSV are no longer relevant
        return redirect(reverse("users:import_rym_upload"))
    path = task.metadata["matched_file"]
    if not media_exists(path):
        messages.add_message(request, messages.ERROR, _("Matched file missing."))
        return redirect(reverse("users:data"))
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except TypeError, ValueError:
        page = 1
    page_size = 100
    with local_media_file(path) as local_path:
        with open(local_path, encoding="utf-8-sig", newline="") as fp:
            reader = csv.DictReader(fp)
            all_rows = list(reader)
    total = len(all_rows)
    num_pages = max(1, -(-total // page_size))
    page = min(page, num_pages)
    start = (page - 1) * page_size
    end = start + page_size
    rows = [
        _rym_row_for_template(start + i, raw)
        for i, raw in enumerate(all_rows[start:end])
    ]
    return render(
        request,
        "users/rym_import.html",
        {
            "task": task,
            "rows": rows,
            "total": total,
            "pagination": PageLinksGenerator(page, num_pages, request.GET),
            "shelf_choices": ShelfType.choices,
        },
    )


def _rym_row_for_template(index: int, raw: dict) -> dict:
    first = (raw.get("First Name localized") or raw.get("First Name") or "").strip()
    last = (raw.get("Last Name localized") or raw.get("Last Name") or "").strip()
    artist_display = f"{first} {last}".strip()
    review_title = (raw.get("Review Title") or "").strip()
    review_body = (raw.get("Review") or "").strip()
    source = review_title or review_body
    excerpt = (source[:14] + "…") if len(source) > 15 else source
    return {
        "index": index,
        "title": raw.get("Title", ""),
        "year": raw.get("Release_Date", ""),
        "artist_display": artist_display,
        "link": raw.get("link", ""),
        "match_source": raw.get("match_source", ""),
        "shelf": raw.get("shelf", ""),
        "collect_date": raw.get("collect_date", ""),
        "rating": raw.get("Rating", ""),
        "review_excerpt": excerpt,
    }


@login_required
@require_http_methods(["POST"])
def rym_save_row(request, i: int):
    task = _rym_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        raise BadRequest("no matched file")
    if task.metadata.get("phase") not in ("preview",):
        raise BadRequest("cannot edit in current phase")
    updates = {
        "link": (request.POST.get("link") or "").strip(),
        "shelf": (request.POST.get("shelf") or "").strip(),
        "collect_date": (request.POST.get("collect_date") or "").strip(),
    }
    row = update_row_in_matched_file(task.metadata["matched_file"], i, updates)
    if row is None:
        raise BadRequest("row index out of range")
    return render(
        request,
        "users/_rym_row.html",
        {
            "row": _rym_row_for_template(i, row),
            "shelf_choices": ShelfType.choices,
            "task": task,
        },
    )


@login_required
@require_http_methods(["POST"])
def rym_confirm(request):
    task = _rym_active_task(request.user)
    if not task or task.metadata.get("phase") != "preview":
        return redirect(reverse("users:data"))
    task.metadata["visibility"] = int_param(request.POST, "visibility", 0)
    task.metadata["phase"] = "importing"
    task.metadata["processed"] = 0
    task.metadata["imported"] = 0
    task.metadata["skipped"] = 0
    task.metadata["failed"] = 0
    task.metadata["failed_urls"] = []
    task.state = Task.States.pending
    task.message = _("Starting import...")
    task.save(update_fields=["metadata", "state", "message"])
    task.enqueue()
    return redirect(reverse("users:import_rym_upload"))


@login_required
def rym_download(request):
    task = _rym_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        messages.add_message(request, messages.ERROR, _("No matched file available."))
        return redirect(reverse("users:data"))
    path = task.metadata["matched_file"]
    if not media_exists(path):
        messages.add_message(request, messages.ERROR, _("Matched file missing."))
        return redirect(reverse("users:data"))
    hint = task.metadata.get("filename_hint") or "rym_export.csv"
    stem, _ext = os.path.splitext(hint)
    return _download_response(path, "text/csv", f"{stem}-matched.csv")


def _storygraph_active_task(user):
    task = StoryGraphImporter.latest_task(user)
    if not task:
        return None
    if task.metadata.get("phase") not in ("matching", "preview", "importing", "done"):
        return None
    return task


@login_required
def import_storygraph(request):
    if request.method != "POST":
        return _import_page(request, "storygraph")
    if not StoryGraphImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    # record once at import start; the confirm step re-enqueues the same task.
    record_activity("import", "web")
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.csv")
    uploaded_name = getattr(request.FILES["file"], "name", "storygraph_export.csv")
    # detect 'link' column for round-trip
    matched = _matched_file_from_upload(f)
    if matched:
        # already matched; skip phase 1
        task = StoryGraphImporter.create(
            request.user,
            phase="preview",
            file=f,
            matched_file=matched,
            filename_hint=uploaded_name,
            had_link_column=True,
        )
        task.state = Task.States.complete
        task.message = _("Loaded from uploaded matched file.")
        task.save(update_fields=["state", "message"])
        if request.headers.get("HX-Request"):
            return render(
                request, "users/_storygraph_section.html", {"storygraph_task": task}
            )
        return redirect(reverse("users:import_storygraph"))
    task = StoryGraphImporter.create(
        request.user,
        phase="matching",
        file=f,
        filename_hint=uploaded_name,
    )
    task.enqueue()
    if request.headers.get("HX-Request"):
        # Replace the section in place so the page doesn't reload during upload.
        return render(
            request, "users/_storygraph_section.html", {"storygraph_task": task}
        )
    return redirect(reverse("users:import_storygraph"))


@login_required
@require_http_methods(["POST"])
def storygraph_cancel(request):
    task = StoryGraphImporter.latest_task(request.user)
    if task and task.metadata.get("phase") in ("matching", "preview", "importing"):
        task.metadata["phase"] = "cancelled"
        task.state = Task.States.failed
        task.message = _("Cancelled.")
        task.save(update_fields=["metadata", "state", "message"])
        # Best-effort: drop the job if still queued. A running worker
        # picks up phase=cancelled on its next progress save and bails;
        # the not-yet-enqueued case (had_link round-trip) is skipped.
        if task.pk:
            try:
                django_rq.get_queue(task.TaskQueue).remove(task.job_id)
            except Exception as e:
                logger.warning(f"StoryGraph cancel: failed to remove job: {e}")
    if request.headers.get("HX-Request"):
        return render(
            request, "users/_storygraph_section.html", {"storygraph_task": None}
        )
    return redirect(reverse("users:import_storygraph"))


@login_required
def storygraph_preview(request):
    task = _storygraph_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        messages.add_message(
            request, messages.ERROR, _("No StoryGraph import to preview.")
        )
        return redirect(reverse("users:data"))
    if task.metadata.get("phase") == "done":
        # import already applied; preview/matched-CSV are no longer relevant
        return redirect(reverse("users:import_storygraph"))
    path = task.metadata["matched_file"]
    if not media_exists(path):
        messages.add_message(request, messages.ERROR, _("Matched file missing."))
        return redirect(reverse("users:data"))
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except TypeError, ValueError:
        page = 1
    page_size = 100
    with local_media_file(path) as local_path:
        with open(local_path, encoding="utf-8-sig", newline="") as fp:
            reader = csv.DictReader(fp)
            all_rows = list(reader)
    total = len(all_rows)
    num_pages = max(1, -(-total // page_size))
    page = min(page, num_pages)
    start = (page - 1) * page_size
    end = start + page_size
    rows = [
        _storygraph_row_for_template(start + i, raw)
        for i, raw in enumerate(all_rows[start:end])
    ]
    return render(
        request,
        "users/storygraph_import.html",
        {
            "task": task,
            "rows": rows,
            "total": total,
            "pagination": PageLinksGenerator(page, num_pages, request.GET),
            "shelf_choices": ShelfType.choices,
        },
    )


def _storygraph_row_for_template(index: int, raw: dict) -> dict:
    review = (raw.get("Review") or "").strip()
    excerpt = (review[:14] + "…") if len(review) > 15 else review
    return {
        "index": index,
        "title": raw.get("Title", ""),
        "authors": raw.get("Authors", ""),
        "isbn_uid": raw.get("ISBN/UID", ""),
        "link": raw.get("link", ""),
        "match_source": raw.get("match_source", ""),
        "shelf": raw.get("shelf", ""),
        "collect_date": raw.get("collect_date", ""),
        "rating": raw.get("Star Rating", ""),
        "review_excerpt": excerpt,
    }


@login_required
@require_http_methods(["POST"])
def storygraph_save_row(request, i: int):
    task = _storygraph_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        raise BadRequest("no matched file")
    if task.metadata.get("phase") not in ("preview",):
        raise BadRequest("cannot edit in current phase")
    updates = {
        "link": (request.POST.get("link") or "").strip(),
        "shelf": (request.POST.get("shelf") or "").strip(),
        "collect_date": (request.POST.get("collect_date") or "").strip(),
    }
    row = update_row_in_matched_file(task.metadata["matched_file"], i, updates)
    if row is None:
        raise BadRequest("row index out of range")
    return render(
        request,
        "users/_storygraph_row.html",
        {
            "row": _storygraph_row_for_template(i, row),
            "shelf_choices": ShelfType.choices,
            "task": task,
        },
    )


@login_required
@require_http_methods(["POST"])
def storygraph_confirm(request):
    task = _storygraph_active_task(request.user)
    if not task or task.metadata.get("phase") != "preview":
        return redirect(reverse("users:data"))
    task.metadata["visibility"] = int_param(request.POST, "visibility", 0)
    task.metadata["phase"] = "importing"
    task.metadata["processed"] = 0
    task.metadata["imported"] = 0
    task.metadata["skipped"] = 0
    task.metadata["failed"] = 0
    task.metadata["failed_items"] = []
    task.state = Task.States.pending
    task.message = _("Starting import...")
    task.save(update_fields=["metadata", "state", "message"])
    task.enqueue()
    return redirect(reverse("users:import_storygraph"))


@login_required
def storygraph_download(request):
    task = _storygraph_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        messages.add_message(request, messages.ERROR, _("No matched file available."))
        return redirect(reverse("users:data"))
    path = task.metadata["matched_file"]
    if not media_exists(path):
        messages.add_message(request, messages.ERROR, _("Matched file missing."))
        return redirect(reverse("users:data"))
    hint = task.metadata.get("filename_hint") or "storygraph_export.csv"
    stem, _ext = os.path.splitext(hint)
    return _download_response(path, "text/csv", f"{stem}-matched.csv")


def _hardcover_active_task(user):
    task = HardcoverImporter.latest_task(user)
    if not task:
        return None
    if task.metadata.get("phase") not in ("matching", "preview", "importing", "done"):
        return None
    return task


@login_required
def import_hardcover(request):
    if request.method != "POST":
        return _import_page(request, "hardcover")
    if not HardcoverImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    # record once at import start; the confirm step re-enqueues the same task.
    record_activity("import", "web")
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.csv")
    uploaded_name = getattr(request.FILES["file"], "name", "hardcover_export.csv")
    matched = _matched_file_from_upload(f)
    if matched:
        # already matched; skip phase 1
        task = HardcoverImporter.create(
            request.user,
            phase="preview",
            file=f,
            matched_file=matched,
            filename_hint=uploaded_name,
            had_link_column=True,
        )
        task.state = Task.States.complete
        task.message = _("Loaded from uploaded matched file.")
        task.save(update_fields=["state", "message"])
        if request.headers.get("HX-Request"):
            return render(
                request, "users/_hardcover_section.html", {"hardcover_task": task}
            )
        return redirect(reverse("users:import_hardcover"))
    task = HardcoverImporter.create(
        request.user,
        phase="matching",
        file=f,
        filename_hint=uploaded_name,
    )
    task.enqueue()
    if request.headers.get("HX-Request"):
        return render(
            request, "users/_hardcover_section.html", {"hardcover_task": task}
        )
    return redirect(reverse("users:import_hardcover"))


@login_required
@require_http_methods(["POST"])
def hardcover_cancel(request):
    task = HardcoverImporter.latest_task(request.user)
    if task and task.metadata.get("phase") in ("matching", "preview", "importing"):
        task.metadata["phase"] = "cancelled"
        task.state = Task.States.failed
        task.message = _("Cancelled.")
        task.save(update_fields=["metadata", "state", "message"])
        if task.pk:
            try:
                django_rq.get_queue(task.TaskQueue).remove(task.job_id)
            except Exception as e:
                logger.warning(f"Hardcover cancel: failed to remove job: {e}")
    if request.headers.get("HX-Request"):
        return render(
            request, "users/_hardcover_section.html", {"hardcover_task": None}
        )
    return redirect(reverse("users:import_hardcover"))


@login_required
def hardcover_preview(request):
    task = _hardcover_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        messages.add_message(
            request, messages.ERROR, _("No Hardcover import to preview.")
        )
        return redirect(reverse("users:data"))
    if task.metadata.get("phase") == "done":
        return redirect(reverse("users:import_hardcover"))
    path = task.metadata["matched_file"]
    if not media_exists(path):
        messages.add_message(request, messages.ERROR, _("Matched file missing."))
        return redirect(reverse("users:data"))
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except TypeError, ValueError:
        page = 1
    page_size = 100
    with local_media_file(path) as local_path:
        with open(local_path, encoding="utf-8-sig", newline="") as fp:
            reader = csv.DictReader(fp)
            all_rows = list(reader)
    total = len(all_rows)
    num_pages = max(1, -(-total // page_size))
    page = min(page, num_pages)
    start = (page - 1) * page_size
    end = start + page_size
    rows = [
        _hardcover_row_for_template(start + i, raw)
        for i, raw in enumerate(all_rows[start:end])
    ]
    return render(
        request,
        "users/hardcover_import.html",
        {
            "task": task,
            "rows": rows,
            "total": total,
            "pagination": PageLinksGenerator(page, num_pages, request.GET),
            "shelf_choices": ShelfType.choices,
        },
    )


def _hardcover_row_for_template(index: int, raw: dict) -> dict:
    # DictReader fills the missing cells of a short row with None
    cell = {k: (v or "").strip() for k, v in raw.items() if k}
    ids = [cell.get(c, "") for c in ("ISBN 13", "ISBN 10", "ASIN")]
    return {
        "index": index,
        "title": cell.get("Title", ""),
        "authors": cell.get("Author", ""),
        "ids": " / ".join(dict.fromkeys(i for i in ids if i)),
        "link": cell.get("link", ""),
        "match_source": cell.get("match_source", ""),
        "shelf": cell.get("shelf", ""),
        "collect_date": cell.get("collect_date", ""),
        "visibility": VisibilityType(privacy_to_visibility(raw.get("Privacy"))).label,
    }


@login_required
@require_http_methods(["POST"])
def hardcover_save_row(request, i: int):
    task = _hardcover_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        raise BadRequest("no matched file")
    if task.metadata.get("phase") not in ("preview",):
        raise BadRequest("cannot edit in current phase")
    updates = {
        "link": (request.POST.get("link") or "").strip(),
        "shelf": (request.POST.get("shelf") or "").strip(),
        "collect_date": (request.POST.get("collect_date") or "").strip(),
    }
    row = update_row_in_matched_file(task.metadata["matched_file"], i, updates)
    if row is None:
        raise BadRequest("row index out of range")
    return render(
        request,
        "users/_hardcover_row.html",
        {
            "row": _hardcover_row_for_template(i, row),
            "shelf_choices": ShelfType.choices,
            "task": task,
        },
    )


@login_required
@require_http_methods(["POST"])
def hardcover_confirm(request):
    task = _hardcover_active_task(request.user)
    if not task or task.metadata.get("phase") != "preview":
        return redirect(reverse("users:data"))
    task.metadata["phase"] = "importing"
    task.metadata["processed"] = 0
    task.metadata["imported"] = 0
    task.metadata["skipped"] = 0
    task.metadata["failed"] = 0
    task.metadata["failed_items"] = []
    task.state = Task.States.pending
    task.message = _("Starting import...")
    task.save(update_fields=["metadata", "state", "message"])
    task.enqueue()
    return redirect(reverse("users:import_hardcover"))


@login_required
def hardcover_download(request):
    task = _hardcover_active_task(request.user)
    if not task or not task.metadata.get("matched_file"):
        messages.add_message(request, messages.ERROR, _("No matched file available."))
        return redirect(reverse("users:data"))
    path = task.metadata["matched_file"]
    if not media_exists(path):
        messages.add_message(request, messages.ERROR, _("Matched file missing."))
        return redirect(reverse("users:data"))
    hint = task.metadata.get("filename_hint") or "hardcover_export.csv"
    stem, _ext = os.path.splitext(hint)
    return _download_response(path, "text/csv", f"{stem}-matched.csv")


@login_required
def import_douban(request):
    if request.method != "POST":
        return _import_page(request, "douban")
    if not DoubanImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.zip")
    task = DoubanImporter.create(
        request.user,
        visibility=int_param(request.POST, "visibility", 0),
        mode=int_param(request.POST, "import_mode", 0),
        file=f,
    )
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


@login_required
def import_letterboxd(request):
    if request.method != "POST":
        return _import_page(request, "letterboxd")
    if not LetterboxdImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.zip")
    task = LetterboxdImporter.create(
        request.user,
        visibility=int_param(request.POST, "visibility", 0),
        file=f,
    )
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


@login_required
def import_trakt(request):
    if request.method != "POST":
        return _import_page(request, "trakt")
    if not TraktImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.zip")
    task = TraktImporter.create(
        request.user,
        visibility=int_param(request.POST, "visibility", 0),
        file=f,
    )
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


@login_required
def import_opml(request):
    if request.method != "POST":
        return _import_page(request, "opml")
    if not OPMLImporter.validate_file(request.FILES.get("file")):
        raise BadRequest(_("Invalid file."))
    f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.zip")
    task = OPMLImporter.create(
        request.user,
        visibility=int_param(request.POST, "visibility", 0),
        mode=int_param(request.POST, "import_mode", 0),
        file=f,
    )
    task.enqueue()
    record_activity("import", "web")
    return redirect(reverse("users:user_task_status", args=(task.type,)))


def _neodb_import_in_progress(user: User) -> bool:
    """Whether an archive import of either format is still running for user.

    Both formats write the same journal, so a CSV import racing an NDJSON one
    is as harmful as two of a kind.

    Counted from ``edited_time``, not ``created_time`` as the export guards
    do: an archive can take much longer than an hour to import. Each record
    restamps it via ``BaseImporter.progress``, so only a task whose worker
    died goes stale and stops locking the user out.
    """
    cutoff = timezone.now() - datetime.timedelta(hours=1)
    for cls in (NdjsonImporter, CsvImporter):
        task = cls.latest_task(user)
        if (
            task
            and task.state not in [Task.States.complete, Task.States.failed]
            and task.edited_time > cutoff
        ):
            return True
    return False


@login_required
def import_neodb(request):
    if request.method == "POST":
        format_type_hint = (
            request.POST.get("format_type", "").lower()
            if request.FILES.get("file")
            else ""
        )
        if format_type_hint == "csv":
            importer = CsvImporter
        elif format_type_hint == "ndjson":
            importer = NdjsonImporter
        else:
            raise BadRequest("Invalid file.")
        # two concurrent imports both read the same (owner, item) as absent
        # and both insert it, which breaks the unique constraint on
        # Rating/ShelfMember and duplicates rows for the types without one
        if _neodb_import_in_progress(request.user):
            messages.add_message(
                request, messages.INFO, _("Import in progress, please wait")
            )
            return redirect(reverse("users:data"))
        # format_type is chosen client-side, so the file itself still has to be
        # checked; otherwise a bad upload only surfaces as an opaque failure of
        # the background task
        if not importer.validate_file(request.FILES["file"]):
            raise BadRequest(_("Invalid file."))
        f = save_upload(request.FILES["file"], settings.SYNC_FILE_PATH_ROOT, "x.zip")
        task = importer.create(
            request.user,
            visibility=int_param(request.POST, "visibility", 0),
            file=f,
        )
        task.enqueue()
        record_activity("import", "web")
        return redirect(reverse("users:user_task_status", args=(task.type,)))
    return _import_page(request, "neodb")


def _steam_threshold(value: str | None, default: int) -> int:
    """
    A number input submits the text as typed, so "24.0" and "1e2" are valid
    whole numbers. The cap keeps timedelta(days=) in range.
    """
    try:
        n = float(value or "")
    except ValueError:
        return default
    if math.isnan(n) or n < 0:
        return default
    return int(min(n, 36500))


@login_required
def import_steam(request):
    if request.method != "POST":
        return _import_page(request, "steam")

    # core metadatas
    metadata = copy.deepcopy(SteamImporter.DefaultMetadata)
    # before the session pop, so a rejected post keeps the verified steam id
    try:
        metadata["visibility"] = VisibilityType(
            int_param(request.POST, "visibility", 0)
        )
    except ValueError:
        raise BadRequest(_("Invalid parameter"))
    steam_id = (
        request.session.pop("steam_id", "") or request.POST.get("steam_id", "").strip()
    )
    metadata["steam_id"] = steam_id
    metadata["steam_api_key"] = request.POST.get("steam_api_key", "").strip()

    # config source
    source = request.POST.getlist("source[]")
    if "library" in source:
        metadata["config"]["library"].update(
            {
                "enable": True,
                "include_played_free_games": bool(
                    request.POST.get("free_filter", "played") != "no"
                ),
                "include_free_sub": bool(
                    request.POST.get("free_filter", "played") == "all"
                ),
                # defaults match the form
                "playing_thresh": _steam_threshold(
                    request.POST.get("playing_thresh"), 12
                ),
                "finish_thresh": _steam_threshold(request.POST.get("finish_thresh"), 2),
                "last_play_to_ctime": True,  # option disabled, always true
            }
        )
    if "wishlist" in source:
        metadata["config"]["wishlist"].update({"enable": True})

    # misc config
    metadata["config"].update(
        {
            "appid_blacklist": (str(request.POST.get("ignored_appids")))
            .strip()
            .replace(" ", "")
            .split(","),
            "shelf_type_whitelist": [
                ShelfType(e)
                for e in request.POST.getlist("shelf_filters[]")
                if e in ShelfType.values
            ],
            "allow_shelf_type_reversion": bool(
                request.POST.get("allow_shelf_type_reversion", "off") == "on"
            ),
        }
    )

    task = SteamImporter.create(user=request.user, **metadata)
    task.enqueue()
    record_activity("import", "web")
    # the settings page posts a plain form, so the status fragment would load
    # as a bare page
    return redirect(reverse("users:import_steam"))


# --- Authorized Apps ---


@login_required
@require_http_methods(["GET", "POST"])
def authorized_app_create(request):
    if request.method == "POST":
        name = request.POST.get("name", "").replace("\x00", "").strip()
        name = name[:500]  # takahe Application.name column
        scope = request.POST.get("scope", "read")
        if not name:
            messages.error(request, _("Name is required."))
            return redirect(reverse("users:authorized_app_create"))
        identity = request.user.identity
        takahe_user = Takahe.get_identity(identity.pk).users.first()
        if not takahe_user:
            raise BadRequest("Identity not found")
        token = Takahe.create_personal_token(identity.pk, takahe_user.pk, name, scope)
        return render(
            request,
            "users/authorized_app_created.html",
            {"new_token": token},
        )
    return render(request, "users/authorized_app_create.html")


@login_required
@require_http_methods(["POST"])
def authorized_app_revoke(request):
    if "token_id" in request.POST:
        identity = request.user.identity
        application_id = Takahe.revoke_token(
            int_param(request.POST, "token_id", 0), identity.pk
        )
        if application_id and not has_live_token(identity.pk, application_id):
            remove_webhook(request.user.pk, application_id)
        messages.info(request, _("Application access has been revoked."))
    return redirect(reverse("users:info"))


# --- Migration ---


@login_required
@require_http_methods(["GET", "POST"])
def migrate_in(request):
    identity = request.user.identity
    tidentity = Takahe.get_identity(identity.pk)
    has_moved = Takahe.identity_has_moved(identity.pk)

    if request.method == "POST":
        if has_moved:
            messages.error(request, _("Alias update not allowed for a moved account."))
            return redirect(reverse("users:migrate_in"))

        handle = request.POST.get("alias", "").strip().lstrip("@")
        if not handle:
            messages.error(request, _("No alias specified."))
            return redirect(reverse("users:migrate_in"))

        # Resolve the handle to an identity
        target = Takahe.resolve_identity_by_handle(handle)
        if not target:
            # Try fetching remotely
            Takahe.fetch_remote_identity(handle)
            messages.info(
                request,
                _("Looking up the account. Please try again in a few seconds."),
            )
            return redirect(reverse("users:migrate_in"))

        if "remove_alias" in request.POST:
            Takahe.identity_remove_alias(identity.pk, target.actor_uri)
            messages.info(
                request, _("Alias to {handle} removed.").format(handle=target.handle)
            )
        else:
            Takahe.identity_add_alias(identity.pk, target.actor_uri)
            messages.info(
                request, _("Alias to {handle} added.").format(handle=target.handle)
            )
        return redirect(reverse("users:migrate_in"))

    aliases = Takahe.identity_get_aliases(identity.pk)
    return render(
        request,
        "users/migrate_in.html",
        {
            "aliases": aliases,
            "moved": has_moved,
            "identity": tidentity,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def migrate_out(request):
    identity = request.user.identity
    tidentity = Takahe.get_identity(identity.pk)
    has_moved = Takahe.identity_has_moved(identity.pk)

    if request.method == "POST":
        if "cancel" in request.POST:
            Takahe.identity_cancel_move(identity.pk)
            messages.info(request, _("Migration cancelled."))
            return redirect(reverse("users:migrate_out"))

        handle = request.POST.get("alias", "").strip().lstrip("@")
        if not handle:
            messages.error(request, _("No target account specified."))
            return redirect(reverse("users:migrate_out"))

        target = Takahe.resolve_identity_by_handle(handle)
        if not target:
            Takahe.fetch_remote_identity(handle)
            messages.info(
                request,
                _("Looking up the account. Please try again in a few seconds."),
            )
            return redirect(reverse("users:migrate_out"))

        if target.local:
            messages.error(request, _("Cannot migrate to a local account."))
            return redirect(reverse("users:migrate_out"))

        # Refresh remote identity to get latest aliases
        Takahe.refresh_remote_identity(target.pk)
        target.refresh_from_db()

        # Verify target has this identity as alias
        if tidentity.actor_uri not in (target.aliases or []):
            messages.error(
                request,
                _("You must set up an alias in the target account first."),
            )
            return redirect(reverse("users:migrate_out"))

        Takahe.identity_start_move(identity.pk, target.actor_uri)
        messages.info(
            request, _("Start moving to {handle}.").format(handle=target.handle)
        )
        return redirect(reverse("users:migrate_out"))

    aliases = Takahe.identity_get_aliases(identity.pk)
    return render(
        request,
        "users/migrate_out.html",
        {
            "aliases": aliases,
            "moved": has_moved,
            "identity": tidentity,
        },
    )


# --- Import/Export follow+block+mute ---


def _import_social_graph_task(
    identity_pk: int, import_type: str, entries: list[dict]
) -> None:
    """Background task to process social graph CSV import."""
    for entry in entries:
        handle = entry["handle"]
        try:
            if import_type == "following":
                InboxMessage.create_internal(
                    {
                        "type": "AddFollow",
                        "source": identity_pk,
                        "target_handle": handle,
                        "boosts": entry.get("boosts", True),
                    }
                )
            elif import_type == "blocks":
                target = Takahe.resolve_identity_by_handle(handle)
                if target:
                    Takahe.block(identity_pk, target.pk)
                else:
                    Takahe.fetch_remote_identity(handle)
            elif import_type == "mutes":
                target = Takahe.resolve_identity_by_handle(handle)
                if target:
                    Takahe.mute(identity_pk, target.pk)
                else:
                    Takahe.fetch_remote_identity(handle)
        except Exception as e:
            logger.warning(f"Error importing {import_type} for {handle}: {e}")


MAX_SOCIAL_GRAPH_IMPORT_ROWS = 5000


@login_required
@require_http_methods(["POST"])
def import_social_graph(request):
    identity = request.user.identity
    import_type = request.POST.get("import_type", "following")
    csv_file = request.FILES.get("csv_file")
    if not csv_file:
        raise BadRequest(_("No file uploaded."))

    try:
        decoded_file = (line.decode("utf-8") for line in csv_file)
        reader = csv.DictReader(decoded_file)
        entries = []
        for row in reader:
            handle = row.get("Account address", "").strip().lstrip("@")
            if not handle or "@" not in handle:
                continue
            entry = {"handle": handle}
            if import_type == "following":
                show_boosts = row.get("Show boosts", "true").strip().lower()
                entry["boosts"] = show_boosts != "false"
            entries.append(entry)
    except TypeError, ValueError, KeyError:
        messages.error(request, _("The uploaded file is not a valid CSV."))
        return redirect(reverse("users:info"))

    if not entries:
        messages.error(request, _("No valid entries found in the CSV file."))
        return redirect(reverse("users:info"))
    if len(entries) > MAX_SOCIAL_GRAPH_IMPORT_ROWS:
        # every row becomes a follow or a remote lookup in the worker
        messages.error(
            request,
            _("Too many entries, at most {count} are accepted per import.").format(
                count=MAX_SOCIAL_GRAPH_IMPORT_ROWS
            ),
        )
        return redirect(reverse("users:info"))

    record_activity("import", "web")
    django_rq.get_queue("mastodon").enqueue(
        _import_social_graph_task, identity.pk, import_type, entries
    )
    messages.info(
        request,
        _(
            "Import of {count} entries received. They will be processed in the background."
        ).format(count=len(entries)),
    )
    return redirect(reverse("users:info"))


@login_required
def export_social_graph_csv(request, export_type: str):
    identity = request.user.identity
    record_activity("export", "web")

    response = HttpResponse(content_type="text/csv")

    if export_type == "following":
        response["Content-Disposition"] = 'attachment; filename="following.csv"'
        writer = csv.writer(response)
        writer.writerow(
            ["Account address", "Show boosts", "Notify on new posts", "Languages"]
        )
        from takahe.models import Follow

        for follow in Follow.objects.filter(
            source_id=identity.pk, state="accepted"
        ).select_related("target", "target__domain"):
            writer.writerow(
                [
                    follow.target.handle,
                    "true" if follow.boosts else "false",
                    "false",
                    "",
                ]
            )
    elif export_type == "followers":
        response["Content-Disposition"] = 'attachment; filename="followers.csv"'
        writer = csv.writer(response)
        writer.writerow(["Account address"])
        from takahe.models import Follow

        for follow in Follow.objects.filter(
            target_id=identity.pk, state="accepted"
        ).select_related("source", "source__domain"):
            writer.writerow([follow.source.handle])
    elif export_type == "blocks":
        response["Content-Disposition"] = 'attachment; filename="blocked_accounts.csv"'
        writer = csv.writer(response)
        writer.writerow(["Account address"])
        from takahe.models import Block

        for block in Block.objects.filter(
            source_id=identity.pk,
            mute=False,
            state__in=["new", "sent", "awaiting_expiry"],
        ).select_related("target", "target__domain"):
            writer.writerow([block.target.handle])
    elif export_type == "mutes":
        response["Content-Disposition"] = 'attachment; filename="muted_accounts.csv"'
        writer = csv.writer(response)
        writer.writerow(["Account address", "Hide notifications"])
        from takahe.models import Block

        for block in Block.objects.filter(
            source_id=identity.pk,
            mute=True,
            state__in=["new", "sent", "awaiting_expiry"],
        ).select_related("target", "target__domain"):
            writer.writerow(
                [
                    block.target.handle,
                    "true" if block.include_notifications else "false",
                ]
            )
    else:
        raise BadRequest("Invalid export type")

    return response
