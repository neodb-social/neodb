from typing import Any

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render

from catalog.models import Item
from common.models.misc import int_
from common.utils import AuthedHttpRequest, PageLinksGenerator

from ..models import Article
from ..search import JournalIndex, JournalQueryParser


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
