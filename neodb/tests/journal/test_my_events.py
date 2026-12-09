from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from journal.models import Event
from journal.models import attending
from takahe.models import Post, PostInteraction
from takahe.utils import Takahe
from tests.journal.test_event_invite import api_token
from tests.journal.test_event_notify import _answer, _peer_event
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import Preference, User


def _client(user: User | None = None) -> Client:
    client = Client()
    if user:
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


@pytest.mark.django_db(databases="__all__")
class TestMyEvents:
    @pytest.fixture(autouse=True)
    def setup_data(self) -> None:
        self.me = User.register(email="myev@test.com", username="myev")
        self.host = User.register(email="myhost@test.com", username="myhost")
        self.stranger = User.register(email="mystr@test.com", username="mystr")
        self.remote = _make_remote_identity("myremote")
        now = timezone.now()
        self.mine_public = self._event(self.me, "Mine public", now + timedelta(days=2))
        self.mine_private = self._event(
            self.me, "Mine private", now + timedelta(days=1), visibility=2
        )
        self.mine_past = self._event(self.me, "Mine past", now - timedelta(days=5))
        self.going = self._event(self.host, "Host going", now + timedelta(days=3))
        self.maybe = self._event(
            self.host, "Host followers", now + timedelta(days=4), visibility=1
        )
        self.declined = self._event(self.host, "Host declined", now + timedelta(days=5))
        self.hidden = self._event(
            self.host, "Host hidden", now + timedelta(days=6), visibility=1
        )
        Takahe.follow(self.me.identity.pk, self.host.identity.pk, True)
        _answer(self.me, self.going.latest_post_id, "going")
        _answer(self.me, self.maybe.latest_post_id, "maybe")
        _answer(self.me, self.declined.latest_post_id, "declined")
        _answer(self.me, self.hidden.latest_post_id, "going")
        self.peer = _peer_event(
            self.remote,
            31,
            name="Peer\r\nBEGIN:VEVENT",
            location={"type": "Place", "name": "Hall; one, two"},
        )
        Post.objects.filter(pk=self.peer.pk).update(
            url="https://remote.example/e/31\r\nX-EVIL:1"
        )
        _answer(self.me, self.peer.pk, "going")

    def _event(self, user: User, title: str, start: Any, **kwargs: Any) -> Event:
        return Event.update_local_event(
            user.identity,
            title=title,
            start_time=start,
            timezone="UTC",
            **kwargs,
        )

    def test_page_lists_mine_and_answered(self) -> None:
        client = _client(self.me)
        html = client.get(reverse("journal:my_events")).content.decode()
        for title in (
            "Mine public",
            "Mine private",
            "Host going",
            "Host followers",
            "Host hidden",
            "Peer",
        ):
            assert title in html, title
        assert "Mine past" not in html
        assert "Host declined" not in html
        assert "You organize" in html and "Going" in html
        # the soonest first
        assert html.index("Mine private") < html.index("Mine public")
        assert html.index("Mine public") < html.index("Host going")
        past = client.get(reverse("journal:my_events") + "?tab=past").content.decode()
        assert "Mine past" in past and "Host going" not in past
        # only the member sees it
        assert _client().get(reverse("journal:my_events")).status_code == 302
        other = _client(self.stranger).get(reverse("journal:my_events")).content
        assert b"Mine private" not in other

    def test_followers_only_answer_needs_to_see_it(self) -> None:
        Takahe.unfollow(self.me.identity.pk, self.host.identity.pk)
        html = _client(self.me).get(reverse("journal:my_events")).content.decode()
        assert "Host going" in html
        assert "Host followers" not in html and "Host hidden" not in html
        Takahe.block(self.host.identity.pk, self.me.identity.pk)
        html = _client(self.me).get(reverse("journal:my_events")).content.decode()
        assert "Host going" not in html

    def test_member_blocks_organizer(self) -> None:
        _client(self.me).post(reverse("journal:calendar_link"))
        token = Preference.objects.get(user=self.me).calendar_token
        assert token
        feed = reverse("journal:private_events_ics", args=[token])
        Takahe.block(self.me.identity.pk, self.host.identity.pk)
        Takahe.block(self.me.identity.pk, self.remote.pk)
        html = _client(self.me).get(reverse("journal:my_events")).content.decode()
        text = Client().get(feed).content.decode()
        for shown in (html, text):
            assert "Host going" not in shown
            assert "Peer" not in shown
            assert "Mine public" in shown

    def test_peer_times_and_text_at_the_edges(self) -> None:
        far = _peer_event(
            self.remote,
            32,
            name="Far",
            startTime="9997-01-01T00:00:00-12:00",
            content="<p>Line one\r\nEND:VCALENDAR</p>",
            location={
                "type": "Place",
                "name": "Hall",
                "address": "1 Main St\r\nATTENDEE:x",
            },
        )
        early = _peer_event(
            self.remote, 33, name="Early", startTime="0003-06-01T00:00:00+14:00"
        )
        _answer(self.me, far.pk, "going")
        _answer(self.me, early.pk, "maybe")
        client = _client(self.me)
        assert client.get(reverse("journal:my_events")).status_code == 200
        past = client.get(reverse("journal:my_events") + "?tab=past")
        assert past.status_code == 200 and b"Early" in past.content
        headers = {"HTTP_AUTHORIZATION": f"Bearer {api_token(self.me)}"}
        for query in ("", "?past=true"):
            r = Client().get("/api/me/event/attending" + query, **headers)
            assert r.status_code == 200
        client.post(reverse("journal:calendar_link"))
        token = Preference.objects.get(user=self.me).calendar_token
        assert token
        r = Client().get(reverse("journal:private_events_ics", args=[token]))
        assert r.status_code == 200
        lines = r.content.decode().replace("\r\n ", "").split("\r\n")
        assert "DTSTART:99970101T120000Z" in lines
        assert "DTSTART:00030531T100000Z" in lines
        assert lines.count("END:VCALENDAR") == 1
        assert not any(line.startswith(("ATTENDEE", "X-EVIL")) for line in lines)

    def test_hostile_peer_event_among_good_ones(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        far = _peer_event(self.remote, 61, name="Far edit", content="x" * 200000)
        Post.objects.filter(pk=far.pk).update(
            published=timezone.now() - timedelta(days=1),
            edited=datetime(9990, 1, 1, tzinfo=UTC),
        )
        boom = _peer_event(self.remote, 62, name="Boom")
        for post in (far, boom):
            _answer(self.me, post.pk, "going")
        real = Event.plain_content.fget

        def plain(event: Event) -> str:
            if event.title == "Boom":
                raise RuntimeError("cannot render")
            return real(event)  # pyrefly: ignore[not-callable]

        monkeypatch.setattr(Event, "plain_content", property(plain))
        _client(self.me).post(reverse("journal:calendar_link"))
        token = Preference.objects.get(user=self.me).calendar_token
        assert token
        r = Client().get(reverse("journal:private_events_ics", args=[token]))
        assert r.status_code == 200
        lines = r.content.decode().replace("\r\n ", "").split("\r\n")
        assert "SUMMARY:Far edit" in lines
        assert "SUMMARY:Boom" not in lines
        assert "SUMMARY:Host going" in lines
        assert lines.count("BEGIN:VEVENT") == lines.count("END:VEVENT")
        sequence = next(
            int(line.split(":")[1])
            for i, line in enumerate(lines)
            if line.startswith("SEQUENCE:") and "SUMMARY:Far edit" in lines[i : i + 8]
        )
        assert 0 < sequence <= 10**8

    def test_old_answer_to_far_event_and_pending_join(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        far = self._event(self.host, "Far future", timezone.now() + timedelta(days=300))
        old = _answer(self.me, far.latest_post_id, "going")
        # newer answers, to posts that are not events, come after it
        for i in range(3):
            note = Post.objects.create(
                author_id=self.host.identity.pk,
                local=True,
                type="Note",
                content=f"<p>Note {i}</p>",
                visibility=0,
                state="fanned_out",
            )
            PostInteraction.objects.create(
                type="rsvp",
                identity_id=self.me.identity.pk,
                post_id=note.pk,
                value="going",
                state="fanned_out",
            )
        monkeypatch.setattr(attending, "EVENTS_READ", 2)
        upcoming, _ = attending.event_entries(self.me.identity)
        assert old.post_id in {e.post_id for e in upcoming}
        pending = _peer_event(self.remote, 63, name="Pending join")
        row = _answer(self.me, pending.pk, "going")
        row.metadata = {"approval": "pending"}
        row.save()
        html = _client(self.me).get(reverse("journal:my_events")).content.decode()
        assert "Waiting for the organizer" in html

    def test_api(self) -> None:
        headers = {"HTTP_AUTHORIZATION": f"Bearer {api_token(self.me)}"}
        data = Client().get("/api/me/event/attending", **headers).json()
        titles = [e["title"] for e in data["data"]]
        assert titles[:4] == [
            "Peer\r\nBEGIN:VEVENT",
            "Mine private",
            "Mine public",
            "Host going",
        ]
        assert "Host declined" not in titles
        peer = next(e for e in data["data"] if e["post_id"] == self.peer.pk)
        assert peer["uuid"] is None and peer["my_rsvp"] == "going"
        assert peer["organizer"]["username"] == "myremote@remote.example"
        mine = next(e for e in data["data"] if e["title"] == "Mine public")
        assert mine["my_rsvp"] is None and mine["uuid"] == self.mine_public.uuid
        data = Client().get("/api/me/event/attending?past=true", **headers).json()
        assert [e["title"] for e in data["data"]] == ["Mine past"]
        assert Client().get("/api/me/event/attending").status_code == 401

    def test_private_feed(self) -> None:
        client = _client(self.me)
        assert client.get(reverse("journal:my_events")).context["calendar_url"] is None
        client.post(reverse("journal:calendar_link"))
        token = Preference.objects.get(user=self.me).calendar_token
        assert token and len(token) >= 43
        url = reverse("journal:private_events_ics", args=[token])
        page = client.get(reverse("journal:my_events")).content.decode()
        assert url in page
        r = Client().get(url)
        assert r.status_code == 200
        assert r["Cache-Control"] == "private, no-store"
        assert "noindex" in r["X-Robots-Tag"]
        assert token not in r["Content-Disposition"]
        text = r.content.decode()
        for title in ("Mine public", "Mine private", "Mine past", "Host going"):
            assert f"SUMMARY:{title}" in text, title
        assert "Host followers" in text
        assert "Host declined" not in text
        # a peer's event, its values escaped
        assert "SUMMARY:Peer\\nBEGIN:VEVENT" in text.replace("\r\n ", "")
        assert "\r\nBEGIN:VEVENT\r\n" in text
        lines = text.split("\r\n")
        assert lines.count("BEGIN:VEVENT") == lines.count("END:VEVENT") == 7
        assert "X-EVIL" not in text
        assert "LOCATION:Hall\\; one\\, two" in text
        # the link again gives the same one, a reset another
        client.post(reverse("journal:calendar_link"))
        assert Preference.objects.get(user=self.me).calendar_token == token
        client.post(reverse("journal:calendar_link"), {"reset": "1"})
        new = Preference.objects.get(user=self.me).calendar_token
        assert new and new != token
        assert Client().get(url).status_code == 404
        assert (
            Client().get(reverse("journal:private_events_ics", args=[new])).status_code
            == 200
        )
        r = Client().get(reverse("journal:private_events_ics", args=["x" * 43]))
        assert r.status_code == 404
        assert b"BEGIN:VCALENDAR" not in r.content

    def test_feed_gone_with_account(self) -> None:
        _client(self.me).post(reverse("journal:calendar_link"))
        token = Preference.objects.get(user=self.me).calendar_token
        assert token
        self.me.identity.clear()
        r = Client().get(reverse("journal:private_events_ics", args=[token]))
        assert r.status_code == 404

    def test_page_query_count(self) -> None:
        def queries() -> int:
            client = _client(self.me)
            with (
                CaptureQueriesContext(connections["default"]) as neodb,
                CaptureQueriesContext(connections["takahe"]) as takahe,
            ):
                assert client.get(reverse("journal:my_events")).status_code == 200
            return len(neodb) + len(takahe)

        queries()
        few = queries()
        now = timezone.now()
        for i in range(4):
            event = self._event(self.host, f"More {i}", now + timedelta(days=10 + i))
            _answer(self.me, event.latest_post_id, "going")
            peer = _peer_event(self.remote, 40 + i)
            _answer(self.me, peer.pk, "maybe")
            self._event(self.me, f"Own {i}", now + timedelta(days=20 + i))
        many = queries()
        assert many == few, (few, many)

    def test_feed_post_deleted(self) -> None:
        Takahe.delete_posts([self.going.latest_post_id or 0])
        assert not Post.objects.filter(
            pk=self.going.latest_post_id, state="fanned_out"
        ).exists()
        _client(self.me).post(reverse("journal:calendar_link"))
        token = Preference.objects.get(user=self.me).calendar_token
        assert token
        text = (
            Client()
            .get(reverse("journal:private_events_ics", args=[token]))
            .content.decode()
        )
        assert "Host going" not in text
