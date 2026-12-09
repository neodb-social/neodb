import json
from datetime import UTC, datetime
from typing import Any

import pytest
from django.test import Client

from catalog.models import Edition, Place
from journal.models import Event, EventStatus
from takahe.utils import Takahe
from users.models import User


@pytest.mark.django_db(databases="__all__")
class TestEventApi:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "API Hall"}]
        )
        self.book = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "API Book"}]
        )
        self.user = User.register(email="evapi@example.com", username="evapi")
        self.other = User.register(email="evapi2@example.com", username="evapi2")
        self.token = self._token(self.user)
        self.client = Client()

    def _token(self, user: User) -> str:
        app = Takahe.get_or_create_app(
            "Event API Tests",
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

    def _input(self, **kwargs) -> dict:
        data = {
            "title": "Reading night",
            "start_time": "2026-12-12T19:00:00",
            "end_time": "2026-12-12T21:00:00",
            "timezone": "America/New_York",
            "place_uuid": self.place.uuid,
            "related_item_uuid": self.book.uuid,
            "visibility": 0,
        }
        data.update(kwargs)
        return data

    def test_create_update_cancel_delete(self):
        r = self._call("post", "/api/me/event/", self._input())
        assert r.status_code == 200, r.content
        data = r.json()
        assert data["start_time"] == "2026-12-13T00:00:00Z"
        assert data["timezone"] == "America/New_York"
        assert data["place"]["uuid"] == self.place.uuid
        assert data["related_item"]["uuid"] == self.book.uuid
        uuid = data["uuid"]
        event = Event.objects.get(owner=self.user.identity)
        assert event.latest_post is not None
        r = self._call(
            "put", f"/api/me/event/{uuid}", self._input(title="Reading night 2")
        )
        assert r.status_code == 200
        assert r.json()["sequence"] == 1
        r = self._call("post", f"/api/me/event/{uuid}/cancel")
        assert r.status_code == 200
        assert r.json()["status"] == EventStatus.CANCELLED
        r = self._call("get", "/api/me/event/")
        assert [e["uuid"] for e in r.json()["data"]] == [uuid]
        r = self._call("delete", f"/api/me/event/{uuid}")
        assert r.status_code == 200
        assert not Event.objects.exists()

    def test_all_day_and_errors(self):
        r = self._call(
            "post",
            "/api/me/event/",
            self._input(
                all_day=True,
                start_time="2026-12-24T00:00:00",
                end_time="2026-12-25T00:00:00",
            ),
        )
        assert r.status_code == 200, r.content
        assert r.json()["end_time"] == "2026-12-26T05:00:00Z"
        for bad in (
            {"timezone": "Nowhere/City"},
            {"end_time": "2026-12-12T18:00:00"},
            {"place_uuid": self.book.uuid},
            {"related_item_uuid": self.place.uuid},
            {"status": "postponed"},
        ):
            r = self._call("post", "/api/me/event/", self._input(**bad))
            assert r.status_code == 400, bad
        assert Event.objects.count() == 1

    def test_auth_and_visibility(self):
        assert Client().get("/api/me/event/").status_code == 401
        event = Event.update_local_event(
            self.user.identity,
            title="Private",
            start_time=datetime(2026, 12, 12, tzinfo=UTC),
            timezone="UTC",
            place=self.place,
            visibility=2,
        )
        public = Event.update_local_event(
            self.user.identity,
            title="Public",
            start_time=datetime(2026, 12, 13, tzinfo=UTC),
            timezone="UTC",
            place=self.place,
        )
        other = self._token(self.other)
        assert self._call("get", f"/api/event/{event.uuid}").status_code == 200
        assert (
            self._call("get", f"/api/event/{event.uuid}", token=other).status_code
            == 403
        )
        assert Client().get(f"/api/event/{public.uuid}").status_code == 200
        for method in ("put", "delete"):
            r = self._call(method, f"/api/me/event/{event.uuid}", self._input(), other)
            assert r.status_code == 404
        r = self._call("post", f"/api/me/event/{event.uuid}/cancel", token=other)
        assert r.status_code == 404
        r = Client().get(f"/api/place/{self.place.uuid}/event/")
        assert [e["uuid"] for e in r.json()["data"]] == [public.uuid]
        r = self._call("get", f"/api/place/{self.place.uuid}/event/")
        assert [e["uuid"] for e in r.json()["data"]] == [public.uuid, event.uuid]
