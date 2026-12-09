"""The place of a plain Note of a peer, shown under the post."""

from typing import Any

import httpx
import pytest
import requests
from django.db import connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from catalog.models import Place
from journal.models.event import resolve_note_places
from takahe.models import Post
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import APIdentity, User

_n = 0


def _note(author: APIdentity, locations: Any, local: bool = False) -> Post:
    global _n
    _n += 1
    uri = f"https://remote.example/notes/{_n}-{timezone.now().timestamp()}"
    return Post.objects.create(
        author_id=author.pk,
        local=local,
        type="Note",
        object_uri=uri,
        url=uri,
        content=f"<p>Note {_n}</p>",
        visibility=Post.Visibilities.public,
        state="fanned_out",
        type_data={"location": locations} if locations is not None else None,
    )


@pytest.mark.django_db(databases="__all__")
class TestNoteLocation:
    @pytest.fixture(autouse=True)
    def setup_data(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.viewer = User.register(email="nlview@test.com", username="nlview")
        self.remote = _make_remote_identity("nlremote")
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Corner Cafe"}]
        )
        self.url = reverse(
            "journal:user_post_list", kwargs={"user_name": self.remote.handle}
        )

        def no_fetch(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("no request may be made")

        monkeypatch.setattr(httpx.Client, "send", no_fetch)
        monkeypatch.setattr(httpx.AsyncClient, "send", no_fetch)
        monkeypatch.setattr(requests.Session, "send", no_fetch)

    def _page(self) -> str:
        client = Client()
        client.force_login(self.viewer, backend="mastodon.auth.OAuth2Backend")
        response = client.get(self.url)
        assert response.status_code == 200
        return response.content.decode()

    def test_resolves_to_place(self) -> None:
        _note(
            self.remote,
            [{"type": "Place", "id": self.place.absolute_url, "name": "Elsewhere"}],
        )
        html = self._page()
        assert f'href="{self.place.url}"' in html
        assert "Corner Cafe" in html
        assert "Elsewhere" not in html

    def test_unknown_place_shows_name(self) -> None:
        _note(
            self.remote,
            [
                {
                    "type": "Place",
                    "id": "https://www.openstreetmap.org/node/987654321",
                    "url": "https://pixel.example/places/1",
                    "name": "Harbour <script>alert(1)</script> & pier",
                }
            ],
        )
        before = Place.objects.count()
        html = self._page()
        assert Place.objects.count() == before
        assert "<script>alert(1)</script>" not in html
        assert "Harbour &lt;script&gt;alert(1)&lt;/script&gt; &amp; pier" in html
        assert "pixel.example/places" not in html

    def test_virtual_location_does_not_share_the_key(self) -> None:
        place = _note(self.remote, [{"type": "Place", "id": self.place.absolute_url}])
        virtual = _note(
            self.remote,
            [{"type": "VirtualLocation", "url": self.place.absolute_url}],
        )
        for order in ([place, virtual], [virtual, place]):
            posts = [Post.objects.get(pk=p.pk) for p in order]
            resolve_note_places(posts)
            by_pk = {p.pk: p for p in posts}
            assert by_pk[place.pk].note_place == self.place
            assert by_pk[virtual.pk].note_place is None

    def test_no_location(self) -> None:
        _note(self.remote, None)
        _note(self.remote, [{"type": "Place"}])
        assert "note-location" not in self._page()

    def test_query_count(self) -> None:
        _note(self.remote, [{"type": "Place", "id": self.place.absolute_url}])
        _note(self.remote, [{"type": "Place", "name": "Plain"}])

        def queries() -> int:
            with (
                CaptureQueriesContext(connections["default"]) as neodb,
                CaptureQueriesContext(connections["takahe"]) as takahe,
            ):
                self._page()
            return len(neodb) + len(takahe)

        queries()
        few = queries()
        for i in range(4):
            _note(self.remote, [{"type": "Place", "id": self.place.absolute_url}])
            _note(self.remote, [{"type": "Place", "name": f"Plain {i}"}])
            _note(
                self.remote,
                [{"type": "Place", "id": f"https://pixel.example/places/{i}"}],
            )
        queries()
        assert queries() == few
