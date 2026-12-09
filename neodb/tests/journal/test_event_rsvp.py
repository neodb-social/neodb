import json
from datetime import timedelta
from typing import Any

import pytest
from django.db import connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from journal.models import Event, EventStatus
from takahe.models import Identity as TakaheIdentity
from takahe.models import Post, PostInteraction
from takahe.utils import Takahe
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import User


def _client(user: User | None = None) -> Client:
    client = Client()
    if user:
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


def _obj(post: Post) -> dict[str, Any]:
    assert isinstance(post.type_data, dict)
    return post.type_data["object"]


@pytest.mark.django_db(databases="__all__")
class TestEventRsvp:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.organizer = User.register(email="rsvporg@test.com", username="rsvporg")
        self.member = User.register(email="rsvpmem@test.com", username="rsvpmem")
        self.other = User.register(email="rsvpoth@test.com", username="rsvpoth")
        self.viewer = User.register(email="rsvpview@test.com", username="rsvpview")

    def _event(self, **kwargs) -> Event:
        start = timezone.now() + timedelta(days=3)
        return Event.update_local_event(
            self.organizer.identity,
            title=kwargs.pop("title", "Book club"),
            start_time=kwargs.pop("start_time", start),
            timezone="America/New_York",
            **kwargs,
        )

    def _answer(self, user: User, post_id: int | None, answer: str) -> Any:
        assert post_id
        return _client(user).post(
            reverse("journal:post_rsvp", args=[post_id]), {"answer": answer}
        )

    def _live(self, post_id: int | None, user: User) -> PostInteraction | None:
        assert post_id
        return PostInteraction.objects.filter(
            post_id=post_id,
            identity_id=user.identity.pk,
            type="rsvp",
            state__in=["new", "fanned_out"],
        ).first()

    def test_switch_sets_join_mode(self):
        event = self._event(rsvp_enabled=False)
        obj = _obj(Post.objects.get(pk=event.latest_post_id))
        assert obj["joinMode"] == "external"
        assert obj["externalParticipationUrl"] == event.absolute_url
        # left out, a change keeps it
        event = self._event(title="Book club 2", event=event)
        assert not event.rsvp_enabled
        event = self._event(event=event, rsvp_enabled=True)
        obj = _obj(Post.objects.get(pk=event.latest_post_id))
        assert obj["joinMode"] == "free"
        assert "externalParticipationUrl" not in obj
        assert self._answer(self.member, event.latest_post_id, "going").status_code == (
            200
        )
        # the form turns it off
        form = {
            "title": "Book club",
            "start_date": (timezone.now() + timedelta(days=3)).date().isoformat(),
            "start_clock": "19:00",
            "timezone": "America/New_York",
            "status": "confirmed",
            "visibility": "0",
            "language": "en",
        }
        r = _client(self.organizer).post(event.edit_url, form)
        assert r.status_code == 302
        event.refresh_from_db()
        assert not event.rsvp_enabled
        r = self._answer(self.other, event.latest_post_id, "going")
        assert r.status_code == 400
        # an answer given before can still be taken back
        html = _client(self.member).get(event.url).content.decode()
        assert 'aria-pressed="true"' in html
        assert '{"answer": "maybe"}' not in html
        assert self._answer(self.member, event.latest_post_id, "").status_code == 200
        assert self._live(event.latest_post_id, self.member) is None
        r = _client(self.organizer).post(event.edit_url, {**form, "rsvp_enabled": "on"})
        event.refresh_from_db()
        assert event.rsvp_enabled

    def test_answer_change_and_take_back(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        r = self._answer(self.member, post_id, "going")
        assert r.status_code == 200
        html = r.content.decode()
        assert "1 going" in html
        assert "maybe</span>" not in html
        assert 'aria-pressed="true"' in html
        row = self._live(post_id, self.member)
        assert row is not None and row.value == "going"
        r = self._answer(self.member, post_id, "maybe")
        html = r.content.decode()
        assert "1 maybe" in html
        assert "going</span>" not in html
        changed = self._live(post_id, self.member)
        assert changed is not None and changed.pk == row.pk
        assert changed.value == "maybe"
        self._answer(self.other, post_id, "declined")
        summary = Takahe.rsvp_summaries([post_id], self.member.identity.pk)[post_id]
        assert summary == {
            "going": 0,
            "maybe": 1,
            "mine": "maybe",
            "approval": None,
        }
        r = self._answer(self.member, post_id, "")
        assert r.status_code == 200
        # no zero counts: nothing when nobody is going or maybe
        assert "event-rsvp-counts" not in r.content.decode()
        assert self._live(post_id, self.member) is None
        assert self._answer(self.member, post_id, "perhaps").status_code == 400

    def test_refusals(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        # the organizer is the host
        assert self._answer(self.organizer, post_id, "going").status_code == 400
        assert Client().post(
            reverse("journal:post_rsvp", args=[post_id])
        ).status_code == (302)
        event.cancel()
        assert self._answer(self.member, post_id, "going").status_code == 400
        assert self._answer(self.member, post_id, "maybe").status_code == 400
        assert self._answer(self.member, post_id, "declined").status_code == 200
        over = self._event(start_time=timezone.now() - timedelta(days=3))
        assert self._answer(self.member, over.latest_post_id, "going").status_code == (
            400
        )
        private = self._event(visibility=2)
        assert (
            self._answer(self.member, private.latest_post_id, "going").status_code
            == 403
        )

    def test_card_on_the_event_page(self):
        event = self._event()
        post_id = event.latest_post_id
        rsvp_url = reverse("journal:post_rsvp", args=[post_id])
        html = _client(self.member).get(event.url).content.decode()
        assert rsvp_url in html
        assert "Not going" in html
        html = _client(self.organizer).get(event.url).content.decode()
        assert "You are the host" in html
        assert rsvp_url not in html
        html = _client().get(event.url).content.decode()
        assert "event-rsvp-counts" not in html
        assert rsvp_url not in html
        event.cancel()
        html = _client(self.member).get(event.url).content.decode()
        assert "Not going" in html
        assert '{"answer": "going"}' not in html

    def test_attendee_lists(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        self._answer(self.member, post_id, "going")
        self._answer(self.other, post_id, "declined")
        html = _client(self.organizer).get(event.url).content.decode()
        assert "event-attendees" in html
        assert "@rsvpmem@" in html
        assert "@rsvpoth@" in html
        html = _client(self.viewer).get(event.url).content.decode()
        assert "@rsvpmem@" in html
        assert "@rsvpoth@" not in html
        assert (
            'class="event-attendees"' not in _client().get(event.url).content.decode()
        )
        # one the viewer mutes or blocks is not listed
        Takahe.mute(self.viewer.identity.pk, self.member.identity.pk)
        assert "@rsvpmem@" not in _client(self.viewer).get(event.url).content.decode()
        Takahe.unmute(self.viewer.identity.pk, self.member.identity.pk)
        Takahe.block(self.member.identity.pk, self.viewer.identity.pk)
        assert "@rsvpmem@" not in _client(self.viewer).get(event.url).content.decode()

    def test_take_back_by_one_who_no_longer_sees_it(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        self._answer(self.member, post_id, "going")
        Post.objects.filter(pk=post_id).update(state="fanned_out")
        assert event.make_private()[0]
        assert self._answer(self.member, post_id, "maybe").status_code == 403
        assert self._live(post_id, self.member) is not None
        # one with no answer to take back gets nothing
        assert self._answer(self.other, post_id, "").status_code == 403
        r = self._answer(self.member, post_id, "")
        assert r.status_code == 200
        assert r.content == b""
        assert self._live(post_id, self.member) is None
        assert self._answer(self.member, post_id, "").status_code == 403

    def test_answer_to_a_post_deleted_meanwhile_is_refused(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        Takahe.set_rsvp(post_id, self.member.identity.pk, "going")
        # deleted after the caller checked it, as a new post replaces it
        Post.objects.filter(pk=post_id).update(state="deleted")
        assert Takahe.set_rsvp(post_id, self.member.identity.pk, "maybe") is None
        assert Takahe.set_rsvp(post_id, self.other.identity.pk, "going") is None
        row = PostInteraction.objects.get(
            post_id=post_id, identity_id=self.member.identity.pk
        )
        assert row.value == "going"
        assert not PostInteraction.objects.filter(
            post_id=post_id, identity_id=self.other.identity.pk
        ).exists()

    def test_deleted_member_is_not_counted(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        self._answer(self.member, post_id, "going")
        self._answer(self.other, post_id, "maybe")
        TakaheIdentity.objects.filter(pk=self.member.identity.pk).update(
            deleted=timezone.now()
        )
        summary = Takahe.rsvp_summaries([post_id], None)[post_id]
        assert summary["going"] == 0
        assert summary["maybe"] == 1

    def _repost_followers_only(self) -> tuple[int, int]:
        event = self._event()
        old_id = event.latest_post_id
        assert old_id
        Takahe.follow(
            self.member.identity.pk, self.organizer.identity.pk, force_accept=True
        )
        self._answer(self.member, old_id, "going")
        self._answer(self.other, old_id, "maybe")
        event = self._event(event=event, visibility=1)
        new_id = event.latest_post_id
        assert new_id and new_id != old_id
        return old_id, new_id

    def test_new_post_keeps_the_answer_of_one_who_still_sees_it(self):
        old_id, new_id = self._repost_followers_only()
        kept = self._live(new_id, self.member)
        assert kept is not None and kept.value == "going"
        assert kept.state == "fanned_out"
        assert self._live(old_id, self.member) is None
        summary = Takahe.rsvp_summaries([new_id], self.member.identity.pk)[new_id]
        assert summary["going"] == 1
        assert summary["mine"] == "going"

    def test_new_post_drops_the_answer_of_one_who_no_longer_sees_it(self):
        old_id, new_id = self._repost_followers_only()
        assert self._live(new_id, self.other) is None
        assert self._live(old_id, self.other) is None
        summary = Takahe.rsvp_summaries([new_id], self.other.identity.pk)[new_id]
        assert summary["maybe"] == 0
        assert summary["mine"] is None

    def test_post_of_an_event_saved_before_the_switch(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        # the post of an event from before the switch tells external
        post = Post.objects.get(pk=post_id)
        obj = dict(_obj(post), joinMode="external")
        Post.objects.filter(pk=post_id).update(type_data={"object": obj})
        assert event.rsvp_enabled
        r = self._answer(self.member, post_id, "going")
        assert r.status_code == 200
        assert 'aria-pressed="true"' in r.content.decode()
        Event.objects.filter(pk=event.pk).update(rsvp_enabled=False)
        assert self._answer(self.other, post_id, "going").status_code == 400

    def test_organizer_blocks_and_suspended_members_are_left_out(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        self._answer(self.member, post_id, "going")
        self._answer(self.other, post_id, "going")
        self._answer(self.viewer, post_id, "maybe")
        Takahe.block(self.organizer.identity.pk, self.member.identity.pk)
        TakaheIdentity.objects.filter(pk=self.viewer.identity.pk).update(
            restriction=TakaheIdentity.Restriction.blocked
        )
        summary = Takahe.rsvp_summaries([post_id], None)[post_id]
        assert summary["going"] == 1
        assert summary["maybe"] == 0
        for viewer in (self.organizer, self.other):
            [going] = event.attendees(viewer.identity)
            assert going["total"] == 1
            assert [i.pk for i in going["identities"]] == [self.other.identity.pk]
        html = _client(self.other).get(event.url).content.decode()
        assert "1 going" in html
        assert "@rsvpmem@" not in html

    def test_counts_beyond_the_list_are_told(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        for user in (self.member, self.other, self.viewer):
            self._answer(user, post_id, "going")
        [going] = event.attendees(self.organizer.identity, limit=1)
        assert going["total"] == 3
        assert going["more"] == 2
        html = _client(self.organizer).get(event.url).content.decode()
        assert "3 going" in html
        # one the viewer mutes is not listed, and not told as more
        Takahe.mute(self.organizer.identity.pk, self.viewer.identity.pk)
        [going] = event.attendees(self.organizer.identity, limit=1)
        assert going["total"] == 3
        assert going["more"] == 1

    def test_attendee_list_comes_with_the_answer_on_the_event_page(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        html = _client(self.member).get(event.url).content.decode()
        assert '<div id="event-attendees">' in html
        assert '"attendees": "1"' in html
        url = reverse("journal:post_rsvp", args=[post_id])
        r = _client(self.member).post(url, {"answer": "going", "attendees": "1"})
        html = r.content.decode()
        assert 'id="event-attendees" hx-swap-oob="true"' in html
        assert "@rsvpmem@" in html
        # a card in a feed gets the card alone
        r = _client(self.other).post(url, {"answer": "maybe"})
        html = r.content.decode()
        assert "event-attendees" not in html
        assert '"attendees": "1"' not in html

    def test_errors_are_plain_text_for_the_card(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        r = self._answer(self.organizer, post_id, "going")
        assert r.status_code == 400
        assert r["Content-Type"].startswith("text/plain")
        assert r.content.decode() == "The organizer does not answer their own event."
        html = _client(self.member).get(event.url).content.decode()
        assert 'class="event-rsvp-error" role="alert" hidden' in html
        assert 'data-error="Please try again later."' in html
        assert '<button type="button"' in html
        assert 'aria-pressed="false"' in html
        assert 'id="rsvp_' not in html

    def test_profile_loads_event_answers_at_once(self):
        for n in range(3):
            self._event(title=f"Club {n}")
        url = f"/users/{self.organizer.username}/"

        def rsvp_queries(user: User | None) -> int:
            client = _client(user)
            client.get(url)
            with CaptureQueriesContext(connections["takahe"]) as ctx:
                assert client.get(url).status_code == 200
            return sum(
                1
                for q in ctx.captured_queries
                if "activities_postinteraction" in q["sql"] and "'rsvp'" in q["sql"]
            )

        # three event cards: the counts in one query, the own answers in one
        assert rsvp_queries(None) == 1
        assert rsvp_queries(self.member) == 2

    def test_made_private_keeps_answers_for_the_organizer(self):
        event = self._event()
        post_id = event.latest_post_id
        assert post_id
        self._answer(self.member, post_id, "going")
        Post.objects.filter(pk=post_id).update(state="fanned_out")
        assert event.make_private()[0]
        event.refresh_from_db()
        assert event.latest_post_id == post_id
        assert self._live(post_id, self.member) is not None
        assert _client(self.viewer).get(event.url).status_code == 403
        html = _client(self.organizer).get(event.url).content.decode()
        assert "@rsvpmem@" in html


@pytest.mark.django_db(databases="__all__")
class TestRemoteEventRsvp:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.organizer = _make_remote_identity("rsvpremote")
        self.member = User.register(email="rsvprm@test.com", username="rsvprm")
        self.count = 0

    def _post(self, **extra: Any) -> Post:
        self.count += 1
        obj = {
            "id": f"https://remote.example/events/rsvp{self.count}",
            "type": "Event",
            "attributedTo": self.organizer.actor_uri,
            "name": "Concert",
            "content": "<p>Music</p>",
            "startTime": (timezone.now() + timedelta(days=3)).isoformat(),
            **extra,
        }
        return Post.objects.create(
            author_id=self.organizer.pk,
            local=False,
            object_uri=obj["id"],
            url=f"https://remote.example/@rsvpremote/{self.count}",
            content=obj["content"],
            type="Event",
            type_data={"object": obj},
            visibility=Post.Visibilities.public,
            state="fanned_out",
        )

    def _page(self, post: Post) -> str:
        url = reverse("journal:post_view", args=[self.organizer.full_handle, post.pk])
        return _client(self.member).get(url).content.decode()

    def test_answers_a_peer_event(self):
        post = self._post()
        html = self._page(post)
        rsvp_url = reverse("journal:post_rsvp", args=[post.pk])
        assert rsvp_url in html
        assert "event-rsvp-counts" not in html
        r = _client(self.member).post(rsvp_url, {"answer": "going"})
        assert r.status_code == 200
        # a peer's event: the count is of members here
        assert "On " in r.content.decode()
        assert "1 going" in r.content.decode()
        row = PostInteraction.objects.get(
            post=post, identity_id=self.member.identity.pk
        )
        # the stator sends Accept to the organizer from this row
        assert row.type == "rsvp"
        assert row.value == "going"
        assert row.state == "new"

    def test_pending_join_is_shown_and_not_counted(self):
        post = self._post(joinMode="restricted")
        _client(self.member).post(
            reverse("journal:post_rsvp", args=[post.pk]), {"answer": "going"}
        )
        PostInteraction.objects.filter(post=post).update(
            metadata={"approval": "pending"}
        )
        html = self._page(post)
        assert "Waiting for the organizer" in html
        assert "event-rsvp-counts" not in html
        PostInteraction.objects.filter(post=post).update(
            metadata={"approval": "rejected"}
        )
        assert "The organizer declined" in self._page(post)

    def test_event_that_takes_no_answer_links_out(self):
        post = self._post(
            joinMode="external", externalParticipationUrl="https://tickets.example/1"
        )
        html = self._page(post)
        assert reverse("journal:post_rsvp", args=[post.pk]) not in html
        assert "https://tickets.example/1" in html
        r = _client(self.member).post(
            reverse("journal:post_rsvp", args=[post.pk]), {"answer": "going"}
        )
        assert r.status_code == 400


@pytest.mark.django_db(databases="__all__")
class TestEventRsvpApi:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.organizer = User.register(email="rsvpapi@test.com", username="rsvpapi")
        self.member = User.register(email="rsvpapi2@test.com", username="rsvpapi2")
        self.client = Client()
        self.event = Event.update_local_event(
            self.organizer.identity,
            title="API club",
            start_time=timezone.now() + timedelta(days=3),
            timezone="UTC",
        )

    def _token(self, user: User) -> str:
        app = Takahe.get_or_create_app(
            "RSVP API Tests",
            "https://example.org",
            "https://example.org/callback",
            owner_pk=user.identity.pk,
        )
        return Takahe.refresh_token(app, user.identity.pk, user.pk)

    def _call(self, method: str, path: str, user: User | None, data=None) -> Any:
        headers = {"HTTP_AUTHORIZATION": f"Bearer {self._token(user)}"} if user else {}
        return getattr(self.client, method)(
            path,
            data=json.dumps(data) if data is not None else None,
            content_type="application/json",
            **headers,
        )

    def test_answer_list_and_take_back(self):
        uuid = self.event.uuid
        r = self._call(
            "post", f"/api/event/{uuid}/rsvp", self.member, {"answer": "going"}
        )
        assert r.status_code == 200
        assert r.json() == {
            "answer": "going",
            "approval": None,
            "going_count": 1,
            "maybe_count": 0,
        }
        data = self._call("get", f"/api/event/{uuid}", self.member).json()
        assert data["my_rsvp"] == "going"
        assert data["going_count"] == 1
        assert data["rsvp_enabled"] is True
        data = self._call("get", f"/api/event/{uuid}", None).json()
        assert data["my_rsvp"] is None
        assert data["going_count"] == 1
        data = self._call("get", "/api/me/event/", self.organizer).json()
        assert data["data"][0]["going_count"] == 1
        r = self._call("get", f"/api/event/{uuid}/attendees", self.member)
        assert r.status_code == 200
        [attendee] = r.json()
        assert attendee["answer"] == "going"
        assert attendee["identity"]["username"] == "rsvpapi2"
        assert (
            self._call("get", f"/api/event/{uuid}/attendees", None).status_code == 401
        )
        r = self._call(
            "post", f"/api/event/{uuid}/rsvp", self.member, {"answer": "declined"}
        )
        assert r.json()["answer"] == "declined"
        attendees = self._call(
            "get", f"/api/event/{uuid}/attendees", self.member
        ).json()
        assert attendees == []
        attendees = self._call(
            "get", f"/api/event/{uuid}/attendees", self.organizer
        ).json()
        assert [a["answer"] for a in attendees] == ["declined"]
        r = self._call("delete", f"/api/event/{uuid}/rsvp", self.member)
        assert r.status_code == 200
        assert r.json()["answer"] is None

    def test_refusals(self):
        uuid = self.event.uuid
        r = self._call(
            "post", f"/api/event/{uuid}/rsvp", self.organizer, {"answer": "going"}
        )
        assert r.status_code == 400
        r = self._call(
            "post", f"/api/event/{uuid}/rsvp", self.member, {"answer": "yes"}
        )
        assert r.status_code == 400
        r = self._call(
            "post",
            "/api/event/0000000000000000000000/rsvp",
            self.member,
            {"answer": "going"},
        )
        assert r.status_code == 404
        self.event.status = EventStatus.CANCELLED
        self.event.save()
        r = self._call(
            "post", f"/api/event/{uuid}/rsvp", self.member, {"answer": "going"}
        )
        assert r.status_code == 400

    def test_take_back_after_the_event_is_hidden(self):
        uuid = self.event.uuid
        r = self._call(
            "post", f"/api/event/{uuid}/rsvp", self.member, {"answer": "going"}
        )
        assert r.status_code == 200
        post_id = self.event.latest_post_id
        Post.objects.filter(pk=post_id).update(state="fanned_out")
        assert self.event.make_private()[0]
        r = self._call(
            "post", f"/api/event/{uuid}/rsvp", self.member, {"answer": "maybe"}
        )
        assert r.status_code == 403
        r = self._call("delete", f"/api/event/{uuid}/rsvp", self.organizer)
        assert r.status_code == 200
        r = self._call("delete", f"/api/event/{uuid}/rsvp", self.member)
        assert r.status_code == 200
        assert r.json() == {
            "answer": None,
            "approval": None,
            "going_count": None,
            "maybe_count": None,
        }
        r = self._call("delete", f"/api/event/{uuid}/rsvp", self.member)
        assert r.status_code == 403

    def test_create_with_rsvp_off(self):
        body = {
            "title": "Closed",
            "start_time": (timezone.now() + timedelta(days=3)).isoformat(),
            "timezone": "UTC",
            "visibility": 0,
            "rsvp_enabled": False,
        }
        r = self._call("post", "/api/me/event/", self.organizer, body)
        assert r.status_code == 200
        assert r.json()["rsvp_enabled"] is False
        uuid = r.json()["uuid"]
        body.pop("rsvp_enabled")
        r = self._call("put", f"/api/me/event/{uuid}", self.organizer, body)
        assert r.json()["rsvp_enabled"] is False
