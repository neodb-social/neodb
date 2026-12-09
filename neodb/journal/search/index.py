import json
import logging
import re
from collections.abc import Iterable
from datetime import datetime
from functools import cached_property, reduce
from random import sample
from typing import TYPE_CHECKING

import django_rq
from dateutil.relativedelta import relativedelta
from django.db.models import QuerySet
from rq import Retry

from catalog.models import Item, item_categories
from common.models import int_, uniq
from common.search import Index, QueryParser, SearchResult
from common.search.index import TYPESENSE_ERRORS, _backtick
from takahe.models import Identity as TakaheIdentity
from takahe.models import Post
from takahe.utils import Takahe
from users.models.apidentity import APIdentity

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from journal.models import Collection, Piece
    from users.models import User

# NB: ``journal.models.common`` and ``journal.models.collection`` import
# ``JournalIndex`` from this module at top level, so any top-level
# ``from journal.models import …`` here would deadlock. The handful of
# inline ``from journal.models import …`` calls below are deliberate
# circular-import workarounds, not laziness.

PERSONAL_SEARCH_SCOPES = ("library", "article", "post")
# old ``c=`` values, kept for links and bookmarks
PERSONAL_SEARCH_SCOPE_ALIASES = {"journal": "library", "timeline": "post"}

_PIECE_INDEX_QUEUE = "import"
_PIECE_INDEX_RETRY_INTERVALS = [30, 120, 300]


def _update_journal_piece_index_task(piece_ids: list[int]) -> None:
    JournalIndex.instance().replace_pieces(piece_ids)
    logger.info(f"Journal index updated for {len(piece_ids)} pieces")


class JournalQueryParser(QueryParser):
    fields = ["status", "rating", "tag", "category", "type", "date", "sort"]
    skip_backtick = ["rating", "created", "item_id", "post_id", "piece_id", "owner_id"]
    status_values = {"wishlist", "progress", "complete", "dropped"}
    type_values = {
        "shelfmember",
        "rating",
        "comment",
        "review",
        "collection",
        "note",
        "article",
        "checkin",
        "event",
    }
    sort_values = {"date": "created:desc", "rating": "rating:desc"}
    default_search_params = {
        "query_by": "content, item_title, tag",
        "per_page": 20,
        "highlight_fields": "",
        "include_fields": "post_id, piece_id, item_id, owner_id, piece_class",
    }

    def __init__(self, query: str, page: int = 1, page_size: int = 0):
        from journal.models import Tag  # circular; see header

        super().__init__(query, page, page_size)

        v = list(
            set(self.parsed_fields.get("sort", "").split(",")) & self.sort_values.keys()
        )
        if v:
            self.sort_by = [self.sort_values[v[0]]]

        v = list(
            set(self.parsed_fields.get("status", "").split(",")) & self.status_values
        )
        if v:
            self.filter_by["shelf_type"] = v

        v = list(
            set(
                self.parsed_fields.get("type", "")
                .replace("mark", "shelfmember")
                .split(",")
            )
            & self.type_values
        )
        if v:
            self.filter_by["piece_class"] = v
        # else:
        #     # hide collection by default unless specified
        #     self.filter_by["piece_class"] = ["!collection"]

        v = [
            Tag.deep_cleanup_title(i, replacement="_")
            for i in set(self.parsed_fields.get("tag", "").split(","))
            if i
        ]
        if v:
            self.filter_by["tag"] = v
            self.query_by = ["content", "item_title"]

        v = self.parsed_fields.get("rating", "").split("..")
        if len(v) == 2:
            v = list(map(int_, v))
            if all([i >= 0 and i <= 10 for i in v]):
                self.filter_by["rating"] = ["..".join(map(str, v))]
        elif len(v) == 1:
            v = int_(v[0], -1)
            if v >= 0 and v <= 10:
                self.filter_by["rating"] = [v]
        # v = self.filters.get("category", "").split(",")

        v = self.parsed_fields.get("date", "").split("..")
        if len(v) == 2:
            start = self.start_date_to_int(v[0])
            end = self.end_date_to_int(v[1])
        elif len(v) == 1:
            start, end = self.date_to_int_range(v[0])
        else:
            start, end = 0, 0
        if start and end:
            self.filter_by["created"] = [f"{start}..{end}"]

        v = [i for i in set(self.parsed_fields.get("category", "").split(",")) if i]
        if v:
            cats = {
                c.value: [ic.__name__ for ic in cl]
                for c, cl in item_categories().items()
            }
            v = list(set(v) & cats.keys())
            v = reduce(lambda a, b: a + b, [cats[i] for i in v], [])
            self.filter_by["item_class"] = v

    def start_date_to_int(self, date: str) -> int:
        try:
            if re.match(r"\d{4}-\d{1,2}-\d{1,2}", date):
                d = datetime.strptime(date, "%Y-%m-%d")
            elif re.match(r"\d{4}-\d{1,2}", date):
                d = datetime.strptime(date, "%Y-%m")
            elif re.match(r"\d{4}", date):
                d = datetime.strptime(date, "%Y")
            else:
                return 0
            return int(d.timestamp())
        except ValueError:
            return 0

    def end_date_to_int(self, date: str) -> int:
        try:
            if re.match(r"\d{4}-\d{1,2}-\d{1,2}", date):
                d = datetime.strptime(date, "%Y-%m-%d") + relativedelta(days=1)
            elif re.match(r"\d{4}-\d{1,2}", date):
                d = datetime.strptime(date, "%Y-%m") + relativedelta(months=1)
            elif re.match(r"\d{4}", date):
                d = datetime.strptime(date, "%Y") + relativedelta(years=1)
            else:
                return 0
            return int(d.timestamp()) - 1
        except ValueError:
            return 0

    def date_to_int_range(self, date: str) -> tuple[int, int]:
        try:
            if re.match(r"\d{4}-\d{1,2}-\d{1,2}", date):
                start = datetime.strptime(date, "%Y-%m-%d")
                end = start + relativedelta(days=1)
            elif re.match(r"\d{4}-\d{1,2}", date):
                start = datetime.strptime(date, "%Y-%m")
                end = start + relativedelta(months=1)
            elif re.match(r"\d{4}", date):
                start = datetime.strptime(date, "%Y")
                end = start + relativedelta(years=1)
            else:
                return 0, 0
            return int(start.timestamp()), int(end.timestamp()) - 1
        except ValueError:
            return 0, 0

    def filter_by_scope(self, scope: str):
        """Limit to one personal search scope; each doc is in at most one."""
        match scope:
            case "library":
                # a collection hit shows the collection itself, so one
                # with no members still belongs here
                self.filter_by.setdefault("_", []).append(
                    f"(item_id:>0 || piece_class:{_backtick('Collection')})"
                )
                # posts orphaned by a shelf change carry item fields too;
                # r.items would dedup them, but total and pagination must
                # not inflate
                self.exclude("piece_class", "Post")
            case "article" | "post":
                # AND with a ``type:`` filter on piece_class, not replace it
                cls = "Article" if scope == "article" else "Post"
                self.filter_by.setdefault("_", []).append(
                    f"piece_class:{_backtick(cls)}"
                )
            case _:
                raise ValueError(f"unknown search scope {scope}")

    def filter_by_owner(self, owner: APIdentity):
        self.filter("owner_id", owner.pk)

    def filter_by_viewer(self, viewer: APIdentity | None):
        restricted_ids = list(
            TakaheIdentity.objects.filter(restriction__gt=0).values_list(
                "pk", flat=True
            )
        )
        if not viewer:
            self.filter("visibility", 0)
            if restricted_ids:
                self.exclude("owner_id", restricted_ids)
            return
        following = viewer.following
        following_set = set(following)
        filters = ["visibility:0", f"owner_id:{viewer.pk}"]
        if following:
            if len(following) > 420:
                # randomly sample following to reduce query size
                # TODO: more work to properly support large following list
                following = sample(following, 420)
            following_ids = ",".join(str(pk) for pk in following)
            filters.append(f"(visibility:1 && owner_id:[{following_ids}])")
        self.filter("_", f"({' || '.join(filters)})")
        # one call: exclude() replaces the list of a field, so two calls
        # would keep only the second
        excluded = set(viewer.ignoring) | (
            set(restricted_ids) - following_set - {viewer.pk}
        )
        if excluded:
            self.exclude("owner_id", sorted(excluded))

    def filter_by_owner_viewer(self, owner: APIdentity, viewer: APIdentity | None):
        self.filter("owner_id", owner.pk)
        if not viewer:
            self.filter("visibility", 0)
        elif viewer == owner:
            pass
        elif viewer.is_following(owner):
            self.filter("visibility", [0, 1])
        else:
            self.filter("visibility", 0)


class CollectionQueryParser(JournalQueryParser):
    """Query collections of any owner, as far as the viewer may see them."""

    # the other journal fields stay in the text, so a typed ``type:`` cannot
    # replace the piece_class filter
    fields = ["category", "date", "sort"]
    # max_weight ranks a hit by its heaviest matching field before the match
    # score, so a title or description match always precedes one that only
    # matches a member item
    default_search_params = {
        "query_by": "content, item_title",
        "query_by_weights": "2,1",
        "text_match_type": "max_weight",
        "sort_by": "_text_match:desc,created:desc",
        "per_page": 20,
        "highlight_fields": "",
        "include_fields": "piece_id",
    }

    def __init__(self, query: str, page: int = 1, page_size: int = 0):
        super().__init__(query, page, page_size)
        self.filter("piece_class", "Collection")

    def is_valid(self):
        # a bare ``*`` matches every document, which is a listing, not a search
        return bool(self.q.strip("* ")) and super().is_valid()

    def filter_by_viewer(
        self, viewer: APIdentity | None, following: list[int] | None = None
    ):
        """Mirror ``q_piece_visible_to_user`` for collections.

        The owner lists are narrowed to accounts that own a collection the
        filter can act on, which keeps the filter short for any follow count.
        ``following``: the viewer's follow ids, when the caller already has them.
        """
        from journal.models import Collection  # circular; see header

        restricted = set(
            TakaheIdentity.objects.filter(restriction__gt=0).values_list(
                "pk", flat=True
            )
        )
        if not viewer:
            self.filter("visibility", 0)
            excluded = restricted | set(
                Collection.objects.filter(visibility=0, owner__anonymous_viewable=False)
                .values_list("owner_id", flat=True)
                .distinct()
            )
        else:
            if following is None:
                following = viewer.following
            filters = ["visibility:0", f"owner_id:{viewer.pk}"]
            owners = sorted(
                Collection.objects.filter(visibility=1, owner_id__in=following)
                .values_list("owner_id", flat=True)
                .distinct()
            )
            if owners:
                owner_ids = ",".join(str(pk) for pk in owners)
                filters.append(f"(visibility:1 && owner_id:[{owner_ids}])")
            self.filter_by.setdefault("_", []).append(f"({' || '.join(filters)})")
            excluded = set(viewer.ignoring) | (
                restricted - set(following) - {viewer.pk}
            )
        if excluded:
            self.exclude("owner_id", sorted(excluded))


class JournalSearchResult(SearchResult):
    @cached_property
    def items(self):
        from journal.models import Collection  # circular; see header

        if not self:
            return []
        docs = [hit["document"] for hit in self.response["hits"]]
        # a collection hit shows the collection itself, not its members
        collection_ids = [
            pk
            for d in docs
            if d.get("piece_class") == ["Collection"]
            for pk in d["piece_id"]
        ]
        catalog_ids = (
            dict(
                Collection.objects.filter(id__in=collection_ids).values_list(
                    "id", "catalog_item_id"
                )
            )
            if collection_ids
            else {}
        )
        ids = []
        for d in docs:
            if d.get("piece_class") == ["Collection"]:
                ids += [catalog_ids[pk] for pk in d["piece_id"] if catalog_ids.get(pk)]
            elif "item_id" in d:
                ids += d["item_id"]
        ids = uniq(ids)
        # get_by_ids already prefetches external_resources (slim).
        items = Item.get_by_ids(ids)
        return Item.get_final_items(items)

    @cached_property
    def pieces(self):
        from journal.models import Piece  # circular; see header

        if not self:
            return Piece.objects.none()
        ids = reduce(
            lambda a, b: a + b,
            [
                hit["document"]["piece_id"]
                for hit in self.response["hits"]
                if "piece_id" in hit["document"]
            ],
            [],
        )
        select = {f"id_{i}": f"id={i}" for i in ids}
        order = [f"-id_{i}" for i in ids]
        ps = Piece.objects.filter(pk__in=ids).extra(select=select, order_by=order)
        return ps

    @cached_property
    def posts(self) -> QuerySet[Post]:
        if not self:
            return Post.objects.none()
        ids = reduce(
            lambda a, b: a + b,
            [
                hit["document"]["post_id"]
                for hit in self.response["hits"]
                if "post_id" in hit["document"]
            ],
            [],
        )
        tbl = Post._meta.db_table
        select = {f"id_{i}": f"{tbl}.id={i}" for i in ids}
        order = [f"-id_{i}" for i in ids]
        ps = (
            Post.objects.filter(pk__in=ids)
            .extra(select=select, order_by=order)
            .exclude(state__in=["deleted", "deleted_fanned_out"])
        )
        return ps

    @property
    def facet_by_item_class(self):
        return self.get_facet("item_class")

    @property
    def facet_by_piece_class(self):
        return self.get_facet("piece_class")

    def __iter__(self):  # pyrefly: ignore[bad-override]
        return iter(self.posts)

    def __getitem__(self, key):
        return self.posts[key]

    def __contains__(self, item):
        return item in self.posts


class JournalIndex(Index):
    name = "journal"
    schema = {
        "fields": [
            {
                "name": "post_id",
                "type": "int64[]",
                "sort": False,
                "optional": True,
            },
            {
                "name": "piece_id",
                "type": "int64[]",
                "sort": False,
                "optional": True,
            },
            {
                "name": "piece_class",
                "type": "string[]",
                "facet": True,
                "optional": True,
            },
            {
                "name": "item_id",
                "type": "int64[]",
                "optional": True,
            },
            {
                "name": "item_class",
                "type": "string[]",
                "facet": True,
                "optional": True,
            },
            {
                "name": "item_title",
                "type": "string[]",
                "locale": "zh",
                "optional": True,
                # "store": False,
            },
            {
                "name": "content",
                "type": "string[]",
                "locale": "zh",
                "optional": True,
                # "store": False,
            },
            {
                "name": "shelf_type",
                "type": "string",
                "optional": True,
            },
            {
                "name": "rating",
                "type": "int32",
                "range_index": True,
                "optional": True,
            },
            {
                "name": "tag",
                "type": "string[]",
                "locale": "zh",
                "optional": True,
            },
            {
                "name": "created",
                "type": "int64",
            },
            {
                "name": "owner_id",
                "type": "int64",
                "sort": False,
            },
            {
                "name": "visibility",
                "type": "int32",
                "sort": False,
            },
        ]
    }
    search_result_class = JournalSearchResult

    @classmethod
    def piece_to_doc(cls, piece: "Piece") -> dict:
        d = piece.to_indexable_doc()
        if not d:
            return {}
        doc: dict[str, object] = {
            "id": (
                str(piece.latest_post_id)
                if piece.latest_post_id
                else "p" + str(piece.pk)
            ),
            "piece_id": [piece.pk],
            "piece_class": [piece.__class__.__name__],
            "created": int(piece.created_time.timestamp()),
            "owner_id": piece.owner_id,
            "visibility": piece.visibility,
        }
        if piece.latest_post:
            # fk is not enforced, so post might be deleted; a doc without
            # post_id marks its post as dead, which cleanup_deleted_post's
            # trailing delete_by_post relies on
            doc["post_id"] = [piece.latest_post_id]
        doc.update(d)
        return doc

    @classmethod
    def pieces_to_docs(cls, pieces: "Iterable[Piece]") -> list[dict]:
        from journal.models import Checkin  # circular; see header
        from journal.models.common import prefetch_latest_posts  # circular

        pieces = list(pieces)
        prefetch_latest_posts(pieces)
        Checkin.prefetch_embedded(pieces)
        docs = [cls.piece_to_doc(p) for p in pieces]
        return [d for d in docs if d]

    @classmethod
    def post_to_doc(cls, post: Post, item_map: dict[int, Item] | None = None) -> dict:
        pc = post.piece
        doc = {}
        if pc:
            pc.latest_post = post
            pc.latest_post_id = post.pk
            doc = cls.piece_to_doc(pc)
        if not doc:
            doc = {
                "id": str(post.pk),
                "post_id": [post.pk],
                "piece_class": ["Post"],
                "content": [post.content],
                "created": int(post.created.timestamp()),
                "visibility": Takahe.visibility_t2n(post.visibility),
                "owner_id": post.author_id,
            }
            # A post orphaned by a shelf change (or linked only to pieces
            # that index within another doc) still relates to an item via
            # its ShelfLogEntry; carry the item fields so item-scoped
            # search can reach it. piece_class stays ["Post"]: journal
            # search excludes it to keep old marks out of piece results.
            item = item_map.get(post.pk) if item_map is not None else post.item
            if item:
                doc["item_id"] = [item.pk]
                doc["item_class"] = [item.__class__.__name__]
                doc["item_title"] = item.to_indexable_titles()
        return doc

    @classmethod
    def _items_for_posts(cls, post_ids: list[int]) -> dict[int, Item]:
        """Batched Post.item fallback: map post id -> Item via ShelfLogEntry.

        Only ShelfMember-derived posts have log entries; other posts get
        no entry. Two queries regardless of batch size, so idx-rebuild's
        per-batch cost stays flat.
        """
        from journal.models.shelf import ShelfLogEntryPost  # circular; see header

        if not post_ids:
            return {}
        rows = list(
            ShelfLogEntryPost.objects.filter(post_id__in=post_ids).values_list(
                "post_id", "log_entry__item_id"
            )
        )
        items = {
            i.pk: i
            for i in Item.objects.filter(
                pk__in={item_id for _, item_id in rows}, is_deleted=False
            )
        }
        return {
            post_id: items[item_id] for post_id, item_id in rows if item_id in items
        }

    @classmethod
    def posts_to_docs(cls, posts: Iterable[Post]) -> list[dict]:
        from journal.models import Checkin  # circular; see header

        posts = list(posts)
        Checkin.prefetch_embedded([p.piece for p in posts if p.piece])
        item_map = cls._items_for_posts([p.pk for p in posts])
        return [cls.post_to_doc(p, item_map) for p in posts]

    def delete_all(self):
        return self.delete_docs("owner_id", ">0")

    def get_doc_ids_by_owner(self, owner_id: int) -> set[str] | None:
        """Return ids of all docs owned by the identity, or None on error."""
        try:
            r = self.write_collection.documents.export(
                {"filter_by": f"owner_id:{owner_id}", "include_fields": "id"}
            )
            return {json.loads(line)["id"] for line in r.splitlines() if line}
        except TYPESENSE_ERRORS as e:
            logger.error(f"Typesense: error {e}")
            return None

    def get_indexed_owner_ids(self) -> set[int] | None:
        """Return distinct owner_id over all docs, or None on error."""
        try:
            r = self.write_collection.documents.export({"include_fields": "owner_id"})
            return {json.loads(line)["owner_id"] for line in r.splitlines() if line}
        except TYPESENSE_ERRORS as e:
            logger.error(f"Typesense: error {e}")
            return None

    def delete_by_owner(self, owner_ids):
        return self.delete_docs("owner_id", owner_ids)

    def delete_by_piece(self, piece_ids):
        return self.delete_docs("piece_id", piece_ids)

    def replace_pieces(self, piece_ids: list[int]):
        from journal.models import Piece  # circular; see header

        pieces = Piece.objects.filter(pk__in=piece_ids)
        docs = self.pieces_to_docs(pieces)
        self.delete_by_piece(piece_ids)
        if docs:
            self.replace_docs(docs)

    @classmethod
    def enqueue_replace_pieces(cls, piece_ids: list[int]):
        """Refresh pieces in the import worker, retrying transient failures."""
        if not piece_ids:
            return
        django_rq.get_queue(_PIECE_INDEX_QUEUE).enqueue(
            _update_journal_piece_index_task,
            piece_ids,
            retry=Retry(max=3, interval=_PIECE_INDEX_RETRY_INTERVALS),
        )

    def delete_by_post(self, post_ids):
        return self.delete_docs("post_id", post_ids)

    def replace_posts(self, posts: Iterable[Post]) -> bool:
        """Returns whether the index took every doc."""
        docs = [doc for doc in self.posts_to_docs(posts) if doc]
        return self.replace_docs(docs) == len(docs)

    def search(
        self,
        query,
    ) -> JournalSearchResult:
        r = super().search(query)
        return r  # type:ignore

    def count_by_scope(
        self, query: str, owner: APIdentity, known: dict[str, int] | None = None
    ) -> dict[str, int]:
        """Hit count of an owner's query in each personal search scope;
        ``known`` holds counts the caller already has. A scope whose count
        query fails is left out, not counted as zero."""
        counts = dict(known or {})
        if not query.strip():
            # a blank query is a list of everything, not a search; no counts
            return counts
        queries: dict[str, JournalQueryParser] = {}
        for scope in PERSONAL_SEARCH_SCOPES:
            if scope in counts:
                continue
            q = JournalQueryParser(query, page_size=1)
            q.filter_by_owner(owner)
            q.filter_by_scope(scope)
            if q:
                queries[scope] = q
            else:
                counts[scope] = 0
        if queries:
            results = self.search_many(list(queries.values()))
            counts.update(
                (scope, r.total)
                for scope, r in zip(queries.keys(), results)
                if not r.error
            )
        return counts


def search_collections(
    viewing_user: "User", query: str, page: int = 1, page_size: int = 0
) -> "tuple[list[Collection], JournalSearchResult | None]":
    """Collections matching ``query`` that ``viewing_user`` may see, best first.

    The result is None when the query has no keyword. The index is updated
    from a queue, so visibility is checked again in the database; a page may
    hold fewer collections than the index counted.
    """
    from journal.models import Collection  # circular; see header
    from journal.models.common import q_piece_visible_to_user  # circular

    q = CollectionQueryParser(query, page, page_size)
    if not q:
        return [], None
    viewer = viewing_user.identity if viewing_user.is_authenticated else None
    following = viewer.following if viewer else None
    q.filter_by_viewer(viewer, following)
    r = JournalIndex.instance().search(q)
    ids = [
        pk for hit in r.response.get("hits", []) for pk in hit["document"]["piece_id"]
    ]
    by_pk = (
        Collection.objects.filter(pk__in=ids)
        .filter(q_piece_visible_to_user(viewing_user, following))
        .select_related("owner")
        .in_bulk()
    )
    return [by_pk[pk] for pk in ids if pk in by_pk], r
