"""GET /api/me/search: the personal search scopes over the API."""

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connections
from django.test import Client
from django.test.utils import CaptureQueriesContext

from catalog.models import Edition
from journal.models import Article, Collection, Mark, ShelfType
from journal.search import JournalIndex, JournalSearchResult
from takahe.models import Post
from takahe.utils import Takahe
from users.models import User


@pytest.mark.django_db(databases="__all__")
@pytest.mark.usefixtures("isolated_cache")
class TestOwnSearchApi:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.index = JournalIndex.instance()
        self.index.delete_all()
        self.user = User.register(email="own_search@test.com", username="own_search")
        self.identity = self.user.identity
        self.other = User.register(email="own_other@test.com", username="own_other")
        app = Takahe.get_or_create_app(
            "Own Search API Tests",
            "https://example.org",
            "https://example.org/callback",
            owner_pk=self.identity.pk,
        )
        token = Takahe.refresh_token(app, self.identity.pk, self.user.pk)
        self.client = Client(HTTP_AUTHORIZATION=f"Bearer {token}")

    def _mark(self, user, title, comment, visibility=0):
        book = Edition.objects.create(title=title)
        Mark(user.identity, book).update(
            ShelfType.WISHLIST, comment, None, [], visibility
        )
        return book

    def _article(self, title, body):
        return Article.update_local_article(
            owner=self.identity, title=title, body=body, tags=[], visibility=0
        )

    def _post(self, user, content, visibility=Takahe.Visibilities.public):
        post = Takahe.post(user.identity.pk, content, visibility)
        assert post
        self.index.replace_posts([post])
        return post

    def _search(self, **params):
        return self.client.get("/api/me/search", params)

    def test_scopes_do_not_overlap(self):
        book = self._mark(self.user, "Scoped Book", "zzqxyz mark")
        article = self._article("Scoped Article", "zzqxyz article")
        post = self._post(self.user, "zzqxyz plain post")
        counts = {"library": 1, "article": 1, "post": 1}

        r = self._search(q="zzqxyz", scope="library").json()
        assert [i["uuid"] for i in r["items"]] == [book.uuid]
        assert r["articles"] == [] and r["posts"] == []
        assert (r["count"], r["pages"], r["counts"]) == (1, 1, counts)

        r = self._search(q="zzqxyz", scope="article").json()
        assert [a["uuid"] for a in r["articles"]] == [article.uuid]
        assert r["items"] == [] and r["posts"] == []
        assert r["counts"] == counts

        r = self._search(q="zzqxyz", scope="post").json()
        assert [p["id"] for p in r["posts"]] == [str(post.pk)]
        assert r["posts"][0]["account"]["username"] == "own_search"
        assert r["items"] == [] and r["articles"] == []
        assert r["counts"] == counts

    def test_default_scope_is_library(self):
        book = self._mark(self.user, "Default Book", "zzqxyz")
        r = self._search(q="zzqxyz").json()
        assert [i["uuid"] for i in r["items"]] == [book.uuid]

    def test_only_own_content_including_private(self):
        mine = self._mark(self.user, "Private Book", "zzqxyz mine", visibility=2)
        self._mark(self.other, "Their Book", "zzqxyz theirs")
        own_post = self._post(
            self.user, "zzqxyz own followers-only", Takahe.Visibilities.followers
        )
        self._post(self.other, "zzqxyz their post")

        r = self._search(q="zzqxyz", scope="library").json()
        assert [i["uuid"] for i in r["items"]] == [mine.uuid]
        assert r["items"][0]["title"] == "Private Book"
        r = self._search(q="zzqxyz", scope="post").json()
        assert [p["id"] for p in r["posts"]] == [str(own_post.pk)]
        assert r["counts"] == {"library": 1, "article": 0, "post": 1}

    def test_library_collection_hit_returns_collection_item(self):
        collection = self._collection("Zzqxyz shelf")
        assert collection.catalog_item
        r = self._search(q="zzqxyz", scope="library").json()
        assert [i["uuid"] for i in r["items"]] == [collection.catalog_item.uuid]

    def test_filters_in_query(self):
        self._mark(self.user, "Tagged Book", "zzqxyz")
        self._article("Some Article", "zzqxyz")
        r = self._search(q="type:article", scope="article").json()
        assert len(r["articles"]) == 1
        assert r["counts"] == {"library": 0, "article": 1, "post": 0}

    def test_posts_newest_first(self):
        newer = self._post(self.user, "zzqxyz newer")
        # posted later but dated an hour earlier, so date order is not id
        # order; the index keeps whole seconds
        older = self._post(self.user, "zzqxyz older")
        Post.objects.filter(pk=older.pk).update(
            created=newer.created - timedelta(hours=1)
        )
        self.index.replace_posts(Post.objects.filter(pk=older.pk))
        r = self._search(q="zzqxyz", scope="post").json()
        assert [p["id"] for p in r["posts"]] == [str(newer.pk), str(older.pk)]

    def _query_count(self, scope):
        with (
            CaptureQueriesContext(connections["default"]) as d,
            CaptureQueriesContext(connections["takahe"]) as t,
        ):
            assert self._search(q="zzqxyz", scope=scope).status_code == 200
        return len(d.captured_queries) + len(t.captured_queries)

    def _collection(self, title):
        collection = Collection(owner=self.identity, title=title, brief="b")
        collection.save()
        collection.append_item(Edition.objects.create(title="Member Book"))
        self.index.replace_pieces([collection.pk])
        return collection

    def _add_one(self, scope, n):
        match scope:
            case "library":
                self._mark(self.user, f"Book {n}", "zzqxyz")
            case "collection":
                self._collection(f"Zzqxyz collection {n}")
            case "article":
                self._article(f"Article {n}", "zzqxyz")
            case "post":
                self._post(self.user, f"zzqxyz {n}")

    @pytest.mark.parametrize("kind", ["library", "collection", "article", "post"])
    def test_query_count_does_not_grow_with_hits(self, kind):
        scope = "library" if kind == "collection" else kind
        self._add_one(kind, 0)
        self._query_count(scope)  # warm up per-process caches
        one = self._query_count(scope)
        for n in range(1, 4):
            self._add_one(kind, n)
        assert self._query_count(scope) == one

    def test_pages_stop_at_the_last_readable_page(self):
        response: Any = {
            "found": 5000,
            "page": 1,
            "hits": [],
            "request_params": {"per_page": 20},
        }
        many = JournalSearchResult(self.index, response)
        with patch.object(JournalIndex, "search", return_value=many):
            r = self._search(q="zzqxyz").json()
        assert (r["count"], r["pages"]) == (5000, 100)

    def test_index_error_is_not_an_empty_result(self):
        failed = self.index._error_result("timeout")
        with patch.object(JournalIndex, "search", return_value=failed):
            assert self._search(q="zzqxyz").status_code == 503

    def test_count_error_is_not_a_zero_count(self):
        self._mark(self.user, "Counted Book", "zzqxyz")
        failed = self.index._error_result("timeout")
        search_many = JournalIndex.search_many

        def fail_counts(index, queries):
            # the page search runs one query, the scope counts run the rest
            if len(queries) == 1:
                return search_many(index, queries)
            return [failed] * len(queries)

        with patch.object(JournalIndex, "search_many", autospec=True) as m:
            m.side_effect = fail_counts
            assert self._search(q="zzqxyz").status_code == 503
            counts = self.index.count_by_scope("zzqxyz", self.identity, {"post": 0})
        assert counts == {"post": 0}

    @pytest.mark.parametrize("q", ["", "   "])
    def test_empty_query_is_rejected(self, q):
        assert self._search(q=q).status_code == 400

    @pytest.mark.parametrize("page", [0, 101])
    def test_invalid_page_is_rejected(self, page):
        assert self._search(q="zzqxyz", page=page).status_code == 400

    def test_unknown_scope_is_rejected(self):
        assert self._search(q="zzqxyz", scope="timeline").status_code == 422

    def test_needs_token(self):
        assert Client().get("/api/me/search", {"q": "zzqxyz"}).status_code == 401
