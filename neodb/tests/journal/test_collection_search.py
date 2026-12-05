import importlib

import pytest
from django.contrib.auth.models import AnonymousUser
from django.test import Client

from catalog.models import Edition
from journal.models import Collection
from journal.search import CollectionQueryParser, JournalIndex, search_collections
from takahe.models import Identity as TakaheIdentity
from users.models import User


@pytest.mark.django_db(databases="__all__")
class TestCollectionSearch:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        JournalIndex.instance().delete_all()
        self.dune = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "Dune"}]
        )
        self.other = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "Hyperion"}]
        )
        self.owner = User.register(email="o@example.com", username="owner")
        self.viewer = User.register(email="v@example.com", username="viewer")
        self.anonymous = AnonymousUser()

    def _collection(
        self, title: str, visibility: int = 0, items: tuple = ()
    ) -> Collection:
        c = Collection.objects.create(
            owner=self.owner.identity, title=title, visibility=visibility
        )
        for item in items:
            c.append_item(item)
        JournalIndex.instance().replace_pieces([c.pk])
        return c

    def _titles(self, user, query: str) -> list[str]:
        return [c.title for c in search_collections(user, query)[0]]

    def test_title_match_ranks_before_member_match(self):
        # the member match is exact, whole-field and newer; under the default
        # max_score ranking it wins
        self._collection("Favourite adaptations of the dune saga", items=(self.other,))
        self._collection("Desert reading", items=(self.dune,))
        self._collection("Space opera", items=(self.other,))
        assert self._titles(self.anonymous, "dune") == [
            "Favourite adaptations of the dune saga",
            "Desert reading",
        ]

    def test_visibility_follows_viewer(self):
        self._collection("Dune public")
        self._collection("Dune followers", visibility=1)
        self._collection("Dune private", visibility=2)
        assert self._titles(self.anonymous, "dune") == ["Dune public"]
        assert self._titles(self.viewer, "dune") == ["Dune public"]
        self.viewer.identity.follow(self.owner.identity, True)
        assert set(self._titles(self.viewer, "dune")) == {
            "Dune public",
            "Dune followers",
        }
        assert len(self._titles(self.owner, "dune")) == 3

    def test_muted_owner_is_hidden(self):
        self._collection("Dune public")
        self.viewer.identity.mute(self.owner.identity)
        assert self._titles(self.viewer, "dune") == []

    def test_owner_hidden_from_anonymous(self):
        self._collection("Dune public")
        self.owner.identity.anonymous_viewable = False
        self.owner.identity.save(update_fields=["anonymous_viewable"])
        # the index filter itself must drop the owner, or pages come up short
        q = CollectionQueryParser("dune")
        q.filter_by_viewer(None)
        assert JournalIndex.instance().search(q).total == 0
        assert self._titles(self.viewer, "dune") == ["Dune public"]

    def test_restricted_owner_is_hidden(self):
        self._collection("Dune public")
        TakaheIdentity.objects.filter(pk=self.owner.identity.pk).update(restriction=2)
        assert self._titles(self.anonymous, "dune") == []
        assert self._titles(self.viewer, "dune") == []
        assert self._titles(self.owner, "dune") == ["Dune public"]

    def test_stale_index_does_not_leak(self):
        c = self._collection("Dune public")
        Collection.objects.filter(pk=c.pk).update(visibility=2)
        assert self._titles(self.viewer, "dune") == []

    def test_query_cannot_widen_scope(self):
        assert not CollectionQueryParser("")
        assert not CollectionQueryParser("date:2020..2030")
        assert not CollectionQueryParser("* sort:date")
        q = CollectionQueryParser("dune type:review")
        assert q.filter_by["piece_class"] == ["Collection"]

    def test_web_and_api(self):
        self._collection("Dune public", items=(self.dune,))
        self._collection("Dune private", visibility=2)
        client = Client()
        response = client.get("/search", {"c": "collection", "q": "dune"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Dune public" in content
        assert "Dune private" not in content
        response = client.get("/search", {"c": "collection", "q": ""})
        assert response.status_code == 200

        response = client.get("/api/collection/search", {"query": "dune"})
        assert response.status_code == 200
        data = response.json()
        assert [c["title"] for c in data["data"]] == ["Dune public"]
        assert data["count"] == 1
        response = client.get("/api/collection/search", {"query": " "})
        assert response.status_code == 400
        response = client.get("/api/collection/search", {"query": "dune", "page": 0})
        assert response.status_code == 400

    def test_guest_page_limit(self, monkeypatch):
        # journal.views.search is the view function; fetch the module
        views = importlib.import_module("journal.views.search")
        monkeypatch.setattr(views, "guest_page_limit", lambda u: 1)
        monkeypatch.setattr("journal.apis.collection.guest_page_limit", lambda u: 1)
        client = Client()
        params = {"c": "collection", "q": "dune", "page": 2}
        assert client.get("/search", params).status_code == 302
        response = client.get("/api/collection/search", {"query": "dune", "page": 2})
        assert response.status_code == 401

    def test_api_reports_backend_failure(self, monkeypatch):
        failed = JournalIndex.instance()._error_result("down")
        monkeypatch.setattr(
            "journal.apis.collection.search_collections", lambda *a: ([], failed)
        )
        response = Client().get("/api/collection/search", {"query": "dune"})
        assert response.status_code == 503

    def test_web_signed_in_follower(self):
        self._collection("Dune followers", visibility=1)
        self.viewer.identity.follow(self.owner.identity, True)
        client = Client()
        client.force_login(self.viewer, backend="mastodon.auth.OAuth2Backend")
        response = client.get("/search", {"c": "collection", "q": "dune"})
        assert "Dune followers" in response.content.decode()

    def test_collection_page_preselects_category(self):
        c = self._collection("Dune public")
        content = Client().get(c.url).content.decode()
        assert 'selected\n                    value="collection"' in content
