from typing import Any

from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render

from catalog.models import Item
from common.models import SiteConfig
from common.models.misc import int_
from common.utils import (
    AuthedHttpRequest,
    PageLinksGenerator,
    get_page_size_from_request,
)
from takahe.utils import Takahe

from ..models import Article, Collection
from ..search import JournalIndex, JournalQueryParser, search_collections


@login_required
def search(request: AuthedHttpRequest, scope: str = "library") -> HttpResponse:
    """Search the viewer's own library (pieces of an item) or articles."""
    page = int_(request.GET.get("page"), 1)
    query = request.GET.get("q", default="")
    identity = request.user.identity
    q = JournalQueryParser(query, page)
    q.filter_by_owner(identity)
    q.filter_by_scope(scope)
    context: dict[str, Any] = {"items": [], "articles": [], "search_scope": scope}
    index = JournalIndex.instance()
    if q:
        r = index.search(q)
        if scope == "article":
            context["articles"] = [p for p in r.pieces if isinstance(p, Article)]
        else:
            context["items"] = r.items
            Item.prefetch_latest_episodes(r.items)
        context["pagination"] = PageLinksGenerator(r.page, r.pages, request.GET)
        if not r.error:
            # the counts wait on the same backend; skip them when it failed
            context["scope_counts"] = index.count_by_scope(
                query, identity, {scope: r.total}
            )
    return render(request, "search_journal.html", context)


def collection_search(request: HttpRequest) -> HttpResponse:
    page = int_(request.GET.get("page"), 1)
    # same cap as catalog search: deep pages are for signed-in users
    page_limit = (
        0 if request.user.is_authenticated else SiteConfig.system.guest_search_max_pages
    )
    if page_limit and page > page_limit:
        return redirect_to_login(request.get_full_path())
    collections, r = search_collections(
        request.user,  # pyrefly: ignore[bad-argument-type]
        request.GET.get("q", default=""),
        page,
        get_page_size_from_request(request),
    )
    Collection.attach_cover_previews(collections)
    Takahe.prefetch_takahe_identities([c.owner for c in collections])
    for c in collections:
        c.owner_name = c.owner.display_name or ""
    search_error = r is not None and bool(r.error)
    return render(
        request,
        "search_results_collections.html",
        {
            "collections": collections,
            "pagination": PageLinksGenerator(
                page, 0 if r is None or search_error else r.pages, request.GET
            ),
            "search_error": search_error,
        },
    )
