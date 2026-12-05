from typing import Any, Literal

from django.db.models import prefetch_related_objects
from ninja import Schema, Status

from catalog.models import CatalogCollection, Item, ItemSchema
from common.api import INVALID_PAGE, Result, api
from journal.models import Article, Rating
from journal.models.common import prefetch_latest_posts
from journal.search import PERSONAL_SEARCH_SCOPES, JournalIndex, JournalQueryParser
from takahe.utils import Takahe

from .article import ArticleSchema
from .post import Post, _with_status_relations

PersonalSearchScope = Literal["library", "article", "post"]


class PersonalSearchCounts(Schema):
    library: int
    article: int
    post: int


class PersonalSearchResult(Schema):
    items: list[ItemSchema] = []
    articles: list[ArticleSchema] = []
    posts: list[Post] = []
    pages: int
    count: int
    counts: PersonalSearchCounts


@api.get(
    "/me/search",
    response={
        200: PersonalSearchResult,
        400: Result,
        401: Result,
        403: Result,
        503: Result,
    },
    summary="Search the current user's own library, articles or posts",
    tags=["user"],
)
def search_own(request, q: str, scope: PersonalSearchScope = "library", page: int = 1):
    """
    Search what the current user has written, as the web search does with
    "Your library", "Your articles" and "Your posts". Private and
    followers-only content of the current user is included.

    `scope` selects one of three sets that do not overlap:

    - `library`: items the user has marked, commented on, reviewed, noted or
      put in a collection, returned in `items`
    - `article`: the user's articles, returned in `articles`
    - `post`: the user's plain posts, without the posts of marks, reviews,
      notes and the like, returned in `posts` as Mastodon statuses, newest first

    `q` can hold the same filters as the web search, e.g. `tag:fiction`,
    `status:complete`, `rating:8..10`, `category:book`, `type:review`,
    `date:2024-01..2024-06` and `sort:date`.

    `count` is the number of index hits, and `pages` the number of pages
    that can be read, at most 100. A page can hold fewer entries than hits,
    as several hits about one item return the item once, and a post deleted
    after it was indexed is left out. `counts` holds the hit count of the
    same query in each scope.

    HTTP 503 is returned if the search index is not available.
    """
    if page < 1 or page > JournalQueryParser.max_pages:
        return INVALID_PAGE
    query = JournalQueryParser(q, page)
    if not query:
        return Status(400, {"message": "Invalid query"})
    identity = request.user.identity
    query.filter_by_owner(identity)
    query.filter_by_scope(scope)
    if scope == "post":
        query.sort(["created:desc"])
    index = JournalIndex.instance()
    r = index.search(query)
    counts = index.count_by_scope(q, identity, {scope: r.total}) if not r.error else {}
    if len(counts) < len(PERSONAL_SEARCH_SCOPES):
        return Status(503, {"message": "Search is not available now"})
    result: dict[str, Any] = {
        "pages": min(r.pages, JournalQueryParser.max_pages),
        "count": r.total,
        "counts": counts,
    }
    match scope:
        case "library":
            items = r.items
            Item.prefetch_parent_items(items)
            Item.prefetch_edition_works(items)
            prefetch_related_objects(items, Item.credits_prefetch())
            # ItemSchema.url of a collection reads its journal collection
            prefetch_related_objects(
                [i for i in items if isinstance(i, CatalogCollection)], "journal_item"
            )
            Rating.attach_to_items(items)
            result["items"] = items
        case "article":
            articles = [p for p in r.pieces if isinstance(p, Article)]
            prefetch_related_objects(articles, "owner")
            prefetch_latest_posts(articles)
            Takahe.prefetch_takahe_identities([a.owner for a in articles])
            result["articles"] = articles
        case "post":
            posts = _with_status_relations(r.posts)
            result["posts"] = [p.to_mastodon_json() for p in posts]
    return result
