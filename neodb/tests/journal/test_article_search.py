"""Personal search scopes: library (pieces of an item), articles and plain
posts. Each indexed doc belongs to at most one scope."""

from unittest.mock import patch

import pytest
from django.test import Client

from catalog.models import Edition
from journal.models import Article, Collection, Mark, ShelfType
from journal.search import JournalIndex
from takahe.utils import Takahe
from users.models import User


@pytest.mark.django_db(databases="__all__")
class TestPersonalSearchScopes:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.index = JournalIndex.instance()
        self.index.delete_all()
        self.user = User.register(email="art_search@test.com", username="art_search")
        self.identity = self.user.identity
        self.client = Client()
        self.client.force_login(self.user, backend="mastodon.auth.OAuth2Backend")

    def _make_article(self, *, title, body, tags=None):
        return Article.update_local_article(
            owner=self.identity,
            title=title,
            body=body,
            tags=tags or [],
            visibility=0,
        )

    def _make_mark(self, title, comment):
        book = Edition.objects.create(title=title)
        Mark(self.identity, book).update(ShelfType.WISHLIST, comment, None, [], 0)
        return book

    def _make_post(self, content):
        post = Takahe.post(self.identity.pk, content, Takahe.Visibilities.public)
        assert post
        self.index.replace_posts([post])
        return post

    def test_tag_search_surfaces_article(self):
        article = self._make_article(
            title="Findable Article",
            body="indexable body content",
            tags=["draftnote"],
        )
        resp = self.client.get('/search?c=article&q=tag:"draftnote"')
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "Findable Article" in body
        assert article.url in body

    def test_article_scope_excludes_items(self):
        article = self._make_article(title="Type Filtered", body="alpha beta")
        self._make_mark("Some Book", "alpha beta gamma")
        resp = self.client.get("/search?c=article&q=alpha")
        assert resp.status_code == 200
        body = resp.content.decode()
        assert article.url in body
        assert "Some Book" not in body

    def test_library_scope_excludes_articles(self):
        article = self._make_article(title="Type Filtered", body="alpha beta")
        self._make_mark("Some Book", "alpha beta gamma")
        resp = self.client.get("/search?c=library&q=alpha")
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "Some Book" in body
        assert article.url not in body

    def test_library_scope_keeps_empty_collection(self):
        collection = Collection.objects.create(
            owner=self.identity, title="Zzqxyz shelf of nothing", visibility=0
        )
        self.index.replace_pieces([collection.pk])
        counts = self.index.count_by_scope("zzqxyz", self.identity)
        assert counts == {"library": 1, "article": 0, "post": 0}

    def test_search_renders_article_teaser_partial(self):
        """Results reuse ``_article_teaser.html`` so the rendering matches
        the timeline (title link + display_summary + word count)."""
        article = self._make_article(
            title="Teaser-rendered",
            body="word " * 50,
            tags=["t1"],
        )
        resp = self.client.get('/search?c=article&q=tag:"t1"')
        assert resp.status_code == 200
        body = resp.content.decode()
        assert f'href="{article.url}"' in body
        assert "Teaser-rendered" in body

    def test_chips_show_count_of_each_scope(self):
        self._make_article(title="Counted", body="zzqxyz one")
        self._make_mark("Counted Book", "zzqxyz two")
        self._make_post("zzqxyz three")
        self._make_post("zzqxyz four")
        resp = self.client.get("/search?c=library&q=zzqxyz")
        assert resp.context["scope_counts"] == {"library": 1, "article": 1, "post": 2}
        body = resp.content.decode()
        assert "Your articles <small>(1)</small>" in body
        assert "Your posts <small>(2)</small>" in body

    def test_post_page_shows_scope_counts(self):
        self._make_article(title="Counted", body="zzqxyz one")
        self._make_post("zzqxyz two")
        resp = self.client.get("/search?c=post&q=zzqxyz")
        assert resp.status_code == 200
        assert resp.context["search_scope"] == "post"
        assert resp.context["scope_counts"] == {"library": 0, "article": 1, "post": 1}

    def test_failed_search_skips_counts(self):
        with (
            patch.object(JournalIndex, "count_by_scope", side_effect=AssertionError),
            patch.object(
                JournalIndex,
                "search",
                return_value=self.index._error_result("down"),
            ),
        ):
            resp = self.client.get("/search?c=library&q=zzqxyz")
        assert resp.status_code == 200
        assert "scope_counts" not in resp.context

    def test_blank_query_sends_no_count_request(self):
        with patch.object(JournalIndex, "search_many", side_effect=AssertionError):
            assert self.index.count_by_scope("  ", self.identity) == {}
            assert self.index.count_by_scope("", self.identity, {"post": 3}) == {
                "post": 3
            }
            resp = self.client.get("/search?c=post&q=")
        assert resp.status_code == 200
        assert resp.context["scope_counts"] == {}

    def test_post_scope_counts_only_plain_posts(self):
        self._make_mark("Marked Book", "zzqxyz mark")
        self._make_article(title="An article", body="zzqxyz article")
        self._make_post("zzqxyz plain")
        counts = self.index.count_by_scope("zzqxyz", self.identity)
        assert counts == {"library": 1, "article": 1, "post": 1}

    def test_type_filter_applies_in_every_scope(self):
        self._make_article(title="An article", body="zzqxyz article")
        self._make_post("zzqxyz plain")
        counts = self.index.count_by_scope("zzqxyz type:review", self.identity)
        assert counts == {"library": 0, "article": 0, "post": 0}
        counts = self.index.count_by_scope("type:article", self.identity)
        assert counts == {"library": 0, "article": 1, "post": 0}

    def test_post_search_data_returns_plain_posts_only(self):
        self._make_mark("Marked Book", "zzqxyz mark comment")
        post = self._make_post("zzqxyz plain post")
        resp = self.client.get("/timeline/search_data?q=zzqxyz&lastpage=0")
        assert resp.status_code == 200
        events = resp.context["events"]
        assert [e.pk for e in events] == [post.pk]

    def test_old_journal_link_for_articles_redirects_to_article_scope(self):
        article = self._make_article(title="Old link", body="alpha beta")
        resp = self.client.get("/search?c=journal&q=type:article alpha", follow=True)
        assert resp.redirect_chain[0][0].startswith("/search?c=article&")
        assert article.url in resp.content.decode()

    @pytest.mark.parametrize("old, new", [("journal", "library"), ("timeline", "post")])
    def test_old_scope_names_redirect(self, old, new):
        resp = self.client.get(f'/search?c={old}&q=tag:"x"&page=2')
        assert resp.status_code == 302
        assert resp["Location"] == f"/search?c={new}&q=tag%3A%22x%22&page=2"
