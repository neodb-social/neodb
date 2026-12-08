import json
from typing import Any

import pytest
from django.db import connection, connections
from django.test import Client
from django.test.utils import CaptureQueriesContext

from catalog.models import Movie, Place
from journal.apis import MarkSchema
from journal.models import Checkin, Mark, Review, ShelfType
from takahe.utils import Takahe
from tests.conftest import mark_member
from users.models import User


@pytest.mark.django_db(databases="__all__")
class TestLinkedCheckinApi:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.amc = Place.objects.create(
            localized_title=[{"lang": "en", "text": "AMC Lincoln Square"}]
        )
        self.movie = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "Dune"}]
        )
        self.user = User.register(email="where-api@example.com", username="whereapi")
        self.other = User.register(email="where-2@example.com", username="where2")
        self.client = Client()
        self.token = self._token(self.user)

    def _token(self, user: User) -> str:
        app = Takahe.get_or_create_app(
            "Where API Tests",
            "https://example.org",
            "https://example.org/callback",
            owner_pk=user.identity.pk,
        )
        return Takahe.refresh_token(app, user.identity.pk, user.pk)

    def _call(
        self, method: str, path: str, data: dict | None = None, token: str = ""
    ) -> Any:
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return getattr(self.client, method)(
            path,
            data=json.dumps(data) if data is not None else None,
            content_type="application/json",
            **headers,
        )

    def _of_movie(self, path: str, token: str) -> dict[str, Any]:
        data = self._call("get", path, token=token).json()["data"]
        return next(m for m in data if m["item"]["uuid"] == self.movie.uuid)

    def _mark(self, **extra: Any) -> Any:
        data = {"shelf_type": "complete", "visibility": 0, **extra}
        return self._call(
            "post", f"/api/me/shelf/item/{self.movie.uuid}", data, self.token
        )

    def test_mark_with_place(self):
        assert self._mark(place_uuid=self.amc.uuid).status_code == 200
        member = mark_member(self.user, self.movie)
        checkin = Checkin.objects.get(source_id=member.pk)
        assert checkin.item == self.amc
        r = self._call("get", f"/api/me/shelf/item/{self.movie.uuid}", token=self.token)
        assert r.json()["place"]["uuid"] == self.amc.uuid
        assert r.json()["place_private"] is False
        # absent keeps the place
        assert self._mark(comment_text="again").status_code == 200
        assert Checkin.objects.get(pk=checkin.pk).item == self.amc
        # null removes it
        assert self._mark(place_uuid=None).status_code == 200
        assert not Checkin.objects.filter(pk=checkin.pk).exists()
        r = self._call("get", f"/api/me/shelf/item/{self.movie.uuid}", token=self.token)
        assert r.json()["place"] is None

    def test_not_a_place(self):
        r = self._mark(place_uuid=self.movie.uuid)
        assert r.status_code == 400
        assert not Mark(self.user.identity, self.movie).shelf_type

    def test_private_place_is_for_the_owner_only(self):
        self._mark(place_uuid=self.amc.uuid, place_private=True)
        r = self._call("get", f"/api/me/shelf/item/{self.movie.uuid}", token=self.token)
        assert r.json()["place"]["uuid"] == self.amc.uuid
        assert r.json()["place_private"] is True
        path = f"/api/user/{self.user.username}/shelf/complete"
        own = self._of_movie(path, self.token)
        assert own["place"]["uuid"] == self.amc.uuid
        seen = self._of_movie(path, self._token(self.other))
        assert seen["place"] is None
        assert seen["place_private"] is None
        # a webhook goes to the owner's own apps, as the owner sees it
        member = mark_member(self.user, self.movie)
        change = member.to_webhook_change("update")
        assert change["object"]["place"]["uuid"] == self.amc.uuid
        assert change["object"]["place_private"] is True
        # with no viewer to tell, only a place its post tells about
        assert MarkSchema.from_orm(member).place is None  # type: ignore

    def test_private_place_choice_on_a_private_mark(self):
        self._mark(visibility=2, place_uuid=self.amc.uuid, place_private=True)
        path = f"/api/me/shelf/item/{self.movie.uuid}"
        assert self._call("get", path, token=self.token).json()["place_private"]
        # the mark becomes public; the choice made before is kept
        assert self._mark(visibility=0, place_uuid=self.amc.uuid).status_code == 200
        member = mark_member(self.user, self.movie)
        post = member.latest_post
        assert post and post.visibility == Takahe.Visibilities.public
        post.refresh_from_db()
        obj = post.type_data["object"]  # type: ignore
        assert "Checkin" not in [o["type"] for o in obj["relatedWith"]]
        assert "location" not in obj and "neodb-place" not in post.content
        assert Checkin.objects.get(source_id=member.pk).visibility == 2
        assert self._call("get", path, token=self.token).json()["place_private"]

    def test_public_place_on_others_shelf(self):
        self._mark(place_uuid=self.amc.uuid)
        path = f"/api/user/{self.user.username}/shelf/complete"
        seen = self._of_movie(path, self._token(self.other))
        assert seen["place"]["uuid"] == self.amc.uuid
        member = mark_member(self.user, self.movie)
        assert MarkSchema.from_orm(member).place is not None  # type: ignore

    def test_shelf_list_query_count(self):
        path = f"/api/user/{self.user.username}/shelf/complete"
        for i in range(2):
            m = Movie.objects.create(localized_title=[{"lang": "en", "text": f"M{i}"}])
            Mark(self.user.identity, m).update(
                ShelfType.COMPLETE, "", None, [], 0, place=self.amc
            )
        token = self._token(self.other)
        self._call("get", path, token=token)

        def count() -> int:
            with (
                CaptureQueriesContext(connection) as q,
                CaptureQueriesContext(connections["takahe"]) as t,
            ):
                r = self._call("get", path, token=token)
                assert r.status_code == 200
                movies = [m for m in r.json()["data"] if m["item"]["type"] == "Movie"]
                assert movies and all(m["place"] for m in movies)
            return len(q) + len(t)

        two = count()
        for i in range(3):
            m = Movie.objects.create(localized_title=[{"lang": "en", "text": f"N{i}"}])
            Mark(self.user.identity, m).update(
                ShelfType.COMPLETE, "", None, [], 0, place=self.amc
            )
        assert count() == two

    def test_review_with_place(self):
        data = {"title": "T", "content": "B", "visibility": 0}
        path = f"/api/me/review/item/{self.movie.uuid}"
        r = self._call("post", path, {**data, "place_uuid": self.amc.uuid}, self.token)
        assert r.status_code == 200
        review = Review.objects.get(owner=self.user.identity)
        assert Checkin.objects.get(source_id=review.pk).item == self.amc
        r = self._call("get", f"/api/review/{review.uuid}")
        assert r.json()["place"]["uuid"] == self.amc.uuid
        self._call("post", path, {**data, "place_private": True}, self.token)
        assert Checkin.objects.get(source_id=review.pk).visibility == 2
        assert self._call("get", f"/api/review/{review.uuid}").json()["place"] is None
        self._call("post", path, {**data, "place_uuid": None}, self.token)
        assert not Checkin.objects.filter(source_id=review.pk).exists()

    def test_linked_checkin_is_changed_in_its_mark(self):
        self._mark(place_uuid=self.amc.uuid)
        checkin = Checkin.objects.get(owner=self.user.identity, source__isnull=False)
        data = {"content": "moved", "visibility": 0}
        r = self._call("put", f"/api/me/checkin/{checkin.uuid}", data, self.token)
        assert r.status_code == 400
        assert Checkin.objects.get(pk=checkin.pk).content == ""
