import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any

import pytest
from django.core.files.base import ContentFile
from django.db import connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from PIL import Image

from catalog.models import Edition, Movie, Place, PlaceType
from journal.models import Attachment, Checkin, Mark, ShelfType
from takahe.utils import Takahe
from users.models import User


def _photo(owner) -> Attachment:
    buf = BytesIO()
    Image.new("RGB", (4, 4), "green").save(buf, format="PNG")
    return Attachment.register(
        owner, ContentFile(buf.getvalue()), "png", mimetype="image/png"
    )


@pytest.mark.django_db(databases="__all__")
class TestCheckinApi:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "API Museum"}],
            place_type=PlaceType.MUSEUM,
        )
        self.movie = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "API Movie"}]
        )
        self.user = User.register(email="ciapi@example.com", username="ciapi")
        self.other = User.register(email="ciapi2@example.com", username="ciapi2")
        self.token = self._token(self.user)
        self.client = Client()

    def _token(self, user: User) -> str:
        app = Takahe.get_or_create_app(
            "Checkin API Tests",
            "https://example.org",
            "https://example.org/callback",
            owner_pk=user.identity.pk,
        )
        return Takahe.refresh_token(app, user.identity.pk, user.pk)

    def _call(
        self, method: str, path: str, data: dict | None = None, token: str = ""
    ) -> Any:
        return getattr(self.client, method)(
            path,
            data=json.dumps(data) if data is not None else None,
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token or self.token}",
        )

    def test_crud(self):
        photo = _photo(self.user.identity)
        visit = timezone.now() - timedelta(days=3)
        response = self._call(
            "post",
            f"/api/me/checkin/item/{self.place.uuid}/",
            {
                "content": "Saw it",
                "visibility": 1,
                "created_time": visit.isoformat(),
                "related_item_uuid": self.movie.uuid,
                "attachments": [photo.uuid],
            },
        )
        assert response.status_code == 200, response.content
        data = response.json()
        checkin = Checkin.objects.get(uid__isnull=False, item=self.place)
        assert data["uuid"] == checkin.uuid
        assert data["id"] == checkin.absolute_url
        assert data["api_url"] == f"/api/me/checkin/{checkin.uuid}"
        assert data["related_item"]["uuid"] == self.movie.uuid
        assert [a["uuid"] for a in data["attachments"]] == [photo.uuid]
        assert data["post_id"] == checkin.latest_post_id
        assert abs(checkin.created_time - visit) < timedelta(seconds=1)
        mark = Mark(self.user.identity, self.place)
        assert mark.shelf_type == ShelfType.COMPLETE
        assert mark.visibility == 1

        listed = self._call("get", f"/api/me/checkin/item/{self.place.uuid}/")
        assert listed.status_code == 200
        assert listed.json()["count"] == 1
        assert listed.json()["data"][0] == data

        response = self._call(
            "put",
            f"/api/me/checkin/{checkin.uuid}",
            {"content": "Saw it again", "visibility": 0, "attachments": []},
        )
        assert response.status_code == 200, response.content
        data = response.json()
        assert data["content"] == "Saw it again"
        assert data["attachments"] == []
        assert data["related_item"] is None

        response = self._call(
            "put",
            f"/api/me/checkin/{checkin.uuid}",
            {"content": "x", "visibility": 0},
            token=self._token(self.other),
        )
        assert response.status_code == 404

        response = self._call("delete", f"/api/me/checkin/{checkin.uuid}")
        assert response.status_code == 200
        assert not Checkin.objects.filter(pk=checkin.pk).exists()
        assert Mark(self.user.identity, self.place).shelf_type == ShelfType.COMPLETE

    def test_list_query_count(self):
        path = f"/api/me/checkin/item/{self.place.uuid}/"

        def add(n: int) -> None:
            for _ in range(n):
                Checkin.check_in(
                    self.user.identity,
                    self.place,
                    "visit",
                    related_item=self.movie,
                    attachments=[_photo(self.user.identity)],
                )

        def count(expected: int) -> int:
            with (
                CaptureQueriesContext(connections["default"]) as d,
                CaptureQueriesContext(connections["takahe"]) as t,
            ):
                r = self._call("get", path)
            assert r.status_code == 200
            data = r.json()["data"]
            assert len(data) == expected
            assert all(c["post_id"] for c in data)
            return len(d.captured_queries) + len(t.captured_queries)

        add(1)
        self._call("get", path)
        few = count(1)
        add(4)
        assert count(5) == few

    def test_time_without_offset(self):
        response = self._call(
            "post",
            f"/api/me/checkin/item/{self.place.uuid}/",
            {"visibility": 0, "created_time": "2025-03-01T20:30:00"},
        )
        assert response.status_code == 200, response.content
        checkin = Checkin.objects.get(uid__isnull=False, item=self.place)
        assert checkin.created_time == datetime(2025, 3, 1, 20, 30, tzinfo=UTC)
        response = self._call(
            "put",
            f"/api/me/checkin/{checkin.uuid}",
            {"visibility": 0, "created_time": "2025-03-02T08:00:00"},
        )
        assert response.status_code == 200, response.content
        checkin.refresh_from_db()
        assert checkin.created_time == datetime(2025, 3, 2, 8, 0, tzinfo=UTC)

    def test_only_place(self):
        book = Edition.objects.create(title="Not a place")
        response = self._call(
            "post", f"/api/me/checkin/item/{book.uuid}/", {"visibility": 0}
        )
        assert response.status_code == 400
        assert not Checkin.objects.exists()

    def test_invalid_input(self):
        path = f"/api/me/checkin/item/{self.place.uuid}/"
        others = _photo(self.other.identity)
        for data in [
            {"visibility": 0, "attachments": [others.uuid]},
            {"visibility": 0, "attachments": ["bogus"]},
            {
                "visibility": 0,
                "attachments": [_photo(self.user.identity).uuid for _ in range(5)],
            },
            {"visibility": 0, "related_item_uuid": "4upSY7ttUqa5kjvcnXflWt"},
        ]:
            response = self._call("post", path, data)
            assert response.status_code == 400, data
        assert not Checkin.objects.exists()

    def test_item_posts_visibility(self):
        public = Checkin.check_in(self.user.identity, self.place, "public")
        Checkin.check_in(self.user.identity, self.place, "private", visibility=2)
        path = f"/api/item/{self.place.uuid}/posts/?type=checkin"
        ids = {int(p["id"]) for p in self.client.get(path).json()["data"]}
        assert ids == {public.latest_post_id}
        response = self.client.get(
            path, HTTP_AUTHORIZATION=f"Bearer {self._token(self.other)}"
        )
        assert {int(p["id"]) for p in response.json()["data"]} == ids
        response = self.client.get(path, HTTP_AUTHORIZATION=f"Bearer {self.token}")
        assert len(response.json()["data"]) == 2
