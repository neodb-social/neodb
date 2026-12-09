"""Replies to events, the notifications page and the invitee field, as the
review of invitations asked."""

from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.db import connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from catalog.models import Edition
from journal.models import Event, Review
from social.views import PAGE_SIZE
from takahe.models import Identity as TakaheIdentity
from takahe.models import Post, PostInteraction, TimelineEvent
from takahe.utils import Takahe
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import User


def _client(user: User) -> Client:
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


@pytest.mark.django_db(databases="__all__")
class TestEventReviewFixes:
    @pytest.fixture(autouse=True)
    def setup_data(self) -> None:
        self.organizer = User.register(email="rvorg@test.com", username="rvorg")
        self.guest = User.register(email="rvguest@test.com", username="rvguest")
        self.other = User.register(email="rvoth@test.com", username="rvoth")
        self.remote = _make_remote_identity("RvRemote")

    def _event(self, **kwargs: Any) -> Event:
        return Event.update_local_event(
            self.organizer.identity,
            title=kwargs.pop("title", "Game night"),
            start_time=kwargs.pop("start_time", timezone.now() + timedelta(days=3)),
            timezone="UTC",
            **kwargs,
        )

    def _form(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "title": "Game night",
            "start_date": (timezone.now() + timedelta(days=3)).date().isoformat(),
            "start_clock": "19:00",
            "timezone": "UTC",
            "status": "confirmed",
            "visibility": "0",
            "language": "en",
            "rsvp_enabled": "on",
            **kwargs,
        }

    def test_reply_to_event_mentions_only_the_organizer(self) -> None:
        event = self._event(invitees=[self.guest.identity, self.remote])
        post = Post.objects.get(pk=event.latest_post_id)
        prepend = post.reply_prepend(self.other.identity.takahe_identity)
        assert prepend.split() == [f"@{self.organizer.identity.takahe_identity.handle}"]
        r = _client(self.other).post(
            reverse("journal:post_reply", args=[post.pk]),
            {"content": "Count me in", "visibility": "0"},
        )
        assert r.status_code == 200
        reply = Post.objects.get(in_reply_to=post.object_uri)
        assert set(reply.mentions.values_list("pk", flat=True)) == {
            self.organizer.identity.pk
        }

    def test_reply_notifications_name_the_parent_piece(self) -> None:
        book = Edition.objects.create(
            localized_title=[{"lang": "en", "text": "Review fixes book"}]
        )
        review = Review.update_item_review(
            book, self.organizer.identity, "Great read", "Body"
        )
        assert review
        event = self._event()
        for piece in (review, event):
            parent = Post.objects.get(pk=piece.latest_post_id)
            reply = Takahe.reply_post(
                parent.pk, self.other.identity.pk, "Nice", Takahe.Visibilities.public
            )
            assert reply
            TimelineEvent.objects.create(
                identity_id=self.organizer.identity.pk,
                type="mentioned",
                subject_post_id=reply.pk,
                subject_identity_id=self.other.identity.pk,
            )
        html = _client(self.organizer).get(reverse("social:events")).content.decode()
        assert "replied to your review" in html and "Great read" in html
        assert "replied to your event" in html and "Game night" in html

    def test_edit_with_same_invitees_makes_no_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        event = self._event(invitees=[self.guest.identity, self.remote])
        TakaheIdentity.objects.filter(pk=self.remote.pk).update(username="RvRemote")

        def dead(*args: Any, **kwargs: Any) -> None:
            raise httpx.ConnectError("the peer is down")

        monkeypatch.setattr(httpx.Client, "send", dead)
        client = _client(self.organizer)
        page = client.get(event.edit_url).content.decode()
        assert "@RvRemote@remote.example" in page
        # the same people, in another case and order
        r = client.post(
            event.edit_url,
            self._form(invitees="@rvremote@REMOTE.example, @RVGUEST", title="Moved"),
        )
        assert r.status_code == 302
        event = Event.objects.get(pk=event.pk)
        assert event.title == "Moved"
        assert set(event.invitees.values_list("pk", flat=True)) == {
            self.guest.identity.pk,
            self.remote.pk,
        }
        # a new peer is looked up, and the dead peer fails only that one
        r = client.post(
            event.edit_url,
            self._form(invitees="@rvguest @someone@down.example", title="Again"),
        )
        assert r.status_code == 400
        assert "No one found for @someone@down.example" in r.content.decode()

    def test_two_peers_of_one_name_in_two_cases_stay_invited(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lower = _make_remote_identity("rvremote")
        event = self._event(invitees=[self.remote, lower])

        def dead(*args: Any, **kwargs: Any) -> None:
            raise httpx.ConnectError("the peer is down")

        monkeypatch.setattr(httpx.Client, "send", dead)
        client = _client(self.organizer)
        r = client.post(
            event.edit_url,
            self._form(
                invitees="@RvRemote@remote.example @rvremote@remote.example",
                title="Moved",
            ),
        )
        assert r.status_code == 302
        assert set(
            Event.objects.get(pk=event.pk).invitees.values_list("pk", flat=True)
        ) == {self.remote.pk, lower.pk}
        # a third case names neither for sure, so it is looked up
        r = client.post(event.edit_url, self._form(invitees="@RVREMOTE@remote.example"))
        assert r.status_code == 400

    def test_bell_reads_no_event_rows_when_none_is_unread(self) -> None:
        TimelineEvent.objects.create(
            identity_id=self.guest.identity.pk,
            type="followed",
            subject_identity_id=self.other.identity.pk,
        )
        with CaptureQueriesContext(connections["takahe"]) as ctx:
            r = _client(self.guest).get(reverse("social:notification"))
        assert r.context["unread"] == 1
        assert not [
            q
            for q in ctx.captured_queries
            if 'FROM "activities_timelineevent"' in q["sql"]
            and '"in_reply_to" IS NULL' in q["sql"]
        ]

    def test_invitee_input_is_bounded(self) -> None:
        client = _client(self.organizer)
        r = client.post(
            reverse("journal:event_compose"),
            self._form(invitees="@rvguest " * 500),
        )
        assert r.status_code == 400
        assert not Event.objects.filter(owner=self.organizer.identity).exists()
        handles = " ".join(f"@user{i}@remote.example" for i in range(60))
        r = client.post(reverse("journal:event_compose"), self._form(invitees=handles))
        assert "You can invite at most" in r.content.decode()

    def test_paging_goes_past_hidden_rows(self) -> None:
        member = self.guest
        old = TimelineEvent.objects.create(
            identity_id=member.identity.pk,
            type="followed",
            subject_identity_id=self.other.identity.pk,
        )
        TimelineEvent.objects.filter(pk=old.pk).update(
            created=timezone.now() - timedelta(days=2)
        )
        hidden = self._event(visibility=1)
        for i in range(PAGE_SIZE):
            row = TimelineEvent.objects.create(
                identity_id=member.identity.pk,
                type="event_updated",
                subject_post_id=hidden.latest_post_id,
                subject_identity_id=self.organizer.identity.pk,
                metadata={"changes": ["time"]},
            )
            TimelineEvent.objects.filter(pk=row.pk).update(
                created=timezone.now() - timedelta(hours=i + 1)
            )
        client = _client(member)
        first = client.get(reverse("social:events"))
        html = first.content.decode()
        assert "changed an event" not in html
        assert "Nothing" not in html
        cursor = first.context["next_cursor"]
        assert cursor
        second = client.get(
            reverse("social:events"), {"last": cursor.isoformat()}
        ).content.decode()
        assert "followed you" in second
        # the hidden rows count as seen, and the dot stays off for them
        assert client.get(reverse("social:notification")).context["unread"] == 1
        assert not TimelineEvent.objects.filter(
            identity_id=member.identity.pk, type="event_updated", seen=False
        ).exists()

    def test_answer_notification_says_only_going_or_maybe(self) -> None:
        event = self._event()
        row = PostInteraction.objects.create(
            type="rsvp",
            identity_id=self.guest.identity.pk,
            post_id=event.latest_post_id,
            value="going",
            state="fanned_out",
        )
        TimelineEvent.objects.create(
            identity_id=self.organizer.identity.pk,
            type="rsvp",
            subject_post_id=event.latest_post_id,
            subject_identity_id=self.guest.identity.pk,
            subject_post_interaction=row,
        )
        client = _client(self.organizer)
        assert (
            "is going to your event"
            in client.get(reverse("social:events")).content.decode()
        )
        PostInteraction.objects.filter(pk=row.pk).update(value="declined")
        html = client.get(reverse("social:events")).content.decode()
        assert "is going to your event" not in html
        assert "may go to your event" not in html
