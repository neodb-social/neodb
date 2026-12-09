from datetime import timedelta
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from journal.models import Event
from journal.models.event import INVITEE_LIMIT
from takahe.models import InboxMessage, Post, PostInteraction, TimelineEvent
from takahe.utils import Takahe
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import APIdentity, User


def _client(user: User | None = None) -> Client:
    client = Client()
    if user:
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


def api_token(user: User) -> str:
    app = Takahe.get_or_create_app(
        "Event Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    return Takahe.refresh_token(app, user.identity.pk, user.pk)


def _mentions(event: Event) -> set[int]:
    post = Post.objects.get(pk=event.latest_post_id)
    return set(post.mentions.values_list("pk", flat=True))


@pytest.mark.django_db(databases="__all__")
class TestEventInvite:
    @pytest.fixture(autouse=True)
    def setup_data(self) -> None:
        self.organizer = User.register(email="invorg@test.com", username="invorg")
        self.guest = User.register(email="invguest@test.com", username="invguest")
        self.other = User.register(email="invoth@test.com", username="invoth")
        self.remote = _make_remote_identity("invremote")

    def _form(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "title": "Book club",
            "start_date": (timezone.now() + timedelta(days=3)).date().isoformat(),
            "start_clock": "19:00",
            "timezone": "America/New_York",
            "status": "confirmed",
            "visibility": "0",
            "language": "en",
            "rsvp_enabled": "on",
            **kwargs,
        }

    def _event(self, **kwargs: Any) -> Event:
        return Event.update_local_event(
            self.organizer.identity,
            title=kwargs.pop("title", "Book club"),
            start_time=timezone.now() + timedelta(days=3),
            timezone="America/New_York",
            **kwargs,
        )

    def test_form_invites_mentions_and_keeps(self) -> None:
        client = _client(self.organizer)
        r = client.post(
            reverse("journal:event_compose"),
            self._form(invitees="@invguest, @invremote@remote.example"),
        )
        assert r.status_code == 302
        event = Event.objects.get(owner=self.organizer.identity)
        assert set(event.invitees.values_list("pk", flat=True)) == {
            self.guest.identity.pk,
            self.remote.pk,
        }
        assert _mentions(event) == {self.guest.identity.pk, self.remote.pk}
        # the form shows them again
        html = client.get(event.edit_url).content.decode()
        assert "@invguest" in html and "@invremote@remote.example" in html
        # an edit, a cancel and a cover change keep them
        event = self._event(event=event, title="Book club 2")
        assert _mentions(event) == {self.guest.identity.pk, self.remote.pk}
        event.cancel()
        assert _mentions(event) == {self.guest.identity.pk, self.remote.pk}
        event.set_cover(None)
        assert _mentions(event) == {self.guest.identity.pk, self.remote.pk}

    def test_add_and_remove_on_edit(self) -> None:
        event = self._event(invitees=[self.guest.identity])
        TimelineEvent.objects.create(
            identity_id=self.guest.identity.pk,
            type="mentioned",
            subject_post_id=event.latest_post_id,
            subject_identity_id=self.organizer.identity.pk,
        )
        client = _client(self.organizer)
        r = client.post(
            event.edit_url, self._form(invitees="@invoth @invremote@remote.example")
        )
        assert r.status_code == 302
        event = Event.objects.get(pk=event.pk)
        assert _mentions(event) == {self.other.identity.pk, self.remote.pk}
        post = Post.objects.get(pk=event.latest_post_id)
        assert post.state == "edited"
        # the one taken off loses the invitation
        assert not TimelineEvent.objects.filter(
            identity_id=self.guest.identity.pk, type="mentioned"
        ).exists()
        r = client.post(event.edit_url, self._form(invitees=""))
        assert _mentions(Event.objects.get(pk=event.pk)) == set()

    def test_removed_invitee_loses_followers_only_event(self) -> None:
        Takahe.follow(self.other.identity.pk, self.organizer.identity.pk, True)
        event = self._event(
            visibility=1,
            invitees=[self.guest.identity, self.other.identity, self.remote],
        )
        post_id = event.latest_post_id
        for user in (self.guest, self.other):
            for kind in ("post", "mentioned"):
                TimelineEvent.objects.create(
                    identity_id=user.identity.pk,
                    type=kind,
                    subject_post_id=post_id,
                    subject_identity_id=self.organizer.identity.pk,
                )
        InboxMessage.objects.all().delete()
        event = Event.update_local_event(
            self.organizer.identity,
            title="Book club",
            start_time=event.start_time,
            timezone="America/New_York",
            event=event,
            visibility=1,
            invitees=[],
        )
        assert event.latest_post_id == post_id
        # the follower keeps the post, the other loses it and the invitation
        kinds = set(
            TimelineEvent.objects.filter(subject_post_id=post_id)
            .exclude(identity_id=self.organizer.identity.pk)
            .values_list("identity_id", "type")
        )
        assert kinds == {(self.other.identity.pk, "post")}
        # takahe is told, and takes it from the peer
        (message,) = InboxMessage.objects.all()
        assert message.message["object"] == {
            "type": "EventInvitees",
            "object": post_id,
            "removed": sorted(
                [self.guest.identity.pk, self.other.identity.pk, self.remote.pk]
            ),
            "added": [],
        }

    def test_added_invitee_is_told_to_takahe(self) -> None:
        event = self._event(invitees=[self.guest.identity])
        InboxMessage.objects.all().delete()
        Event.update_local_event(
            self.organizer.identity,
            title="Book club",
            start_time=event.start_time,
            timezone="America/New_York",
            event=event,
            invitees=[self.guest.identity, self.remote],
        )
        (message,) = InboxMessage.objects.all()
        assert message.message["object"]["added"] == [self.remote.pk]
        assert message.message["object"]["removed"] == []
        # an edit that changes no one tells nothing
        InboxMessage.objects.all().delete()
        Event.update_local_event(
            self.organizer.identity,
            title="Book club, again",
            start_time=event.start_time,
            timezone="America/New_York",
            event=event,
        )
        assert not InboxMessage.objects.exists()

    def test_body_mention_stays_with_invitees(self) -> None:
        event = self._event(body="Hello @invoth", invitees=[self.guest.identity])
        assert _mentions(event) == {self.guest.identity.pk, self.other.identity.pk}

    def test_blocks_are_dropped_quietly(self) -> None:
        Takahe.block(self.guest.identity.pk, self.organizer.identity.pk)
        Takahe.block(self.organizer.identity.pk, self.remote.pk)
        r = _client(self.organizer).post(
            reverse("journal:event_compose"),
            self._form(invitees="@invguest @invoth @invremote@remote.example"),
        )
        assert r.status_code == 302
        event = Event.objects.get(owner=self.organizer.identity)
        assert list(event.invitees.values_list("pk", flat=True)) == [
            self.other.identity.pk
        ]
        assert _mentions(event) == {self.other.identity.pk}

    def test_cap_and_unknown(self) -> None:
        client = _client(self.organizer)
        handles = " ".join(f"@someone{i}" for i in range(INVITEE_LIMIT + 1))
        r = client.post(reverse("journal:event_compose"), self._form(invitees=handles))
        assert r.status_code == 400
        assert "at most 50 people" in r.content.decode()
        r = client.post(
            reverse("journal:event_compose"), self._form(invitees="@nobodyhere")
        )
        assert r.status_code == 400
        assert "@nobodyhere" in r.content.decode()
        r = client.post(
            reverse("journal:event_compose"), self._form(invitees="<b>x</b>")
        )
        assert r.status_code == 400
        assert "<b>x</b>" not in r.content.decode()
        assert not Event.objects.filter(owner=self.organizer.identity).exists()
        # the model keeps the first ones only
        many = [_make_remote_identity(f"many{i}") for i in range(INVITEE_LIMIT + 2)]
        event = self._event(invitees=many)
        assert event.invitees.count() == INVITEE_LIMIT

    def test_private_event_mentions_no_one(self) -> None:
        event = self._event(visibility=2, invitees=[self.guest.identity])
        assert event.invitees.count() == 1
        assert _mentions(event) == set()
        post = Post.objects.get(pk=event.latest_post_id)
        assert post.conversation_id is None
        assert not event.is_visible_to(self.guest)

    def test_invitee_answers_followers_only_event(self) -> None:
        event = self._event(visibility=1, invitees=[self.guest.identity])
        assert event.is_visible_to(self.guest)
        assert not event.is_visible_to(self.other)
        assert _client(self.guest).get(event.url).status_code == 200
        assert _client(self.other).get(event.url).status_code == 403
        r = _client(self.guest).post(
            reverse("journal:post_rsvp", args=[event.latest_post_id]),
            {"answer": "going"},
        )
        assert r.status_code == 200
        assert PostInteraction.objects.filter(
            post_id=event.latest_post_id,
            identity_id=self.guest.identity.pk,
            type="rsvp",
            value="going",
        ).exists()
        r = Client().post(
            f"/api/event/{event.uuid}/rsvp",
            {"answer": "maybe"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {api_token(self.guest)}",
        )
        assert r.status_code == 200, r.content
        # a block takes the invitation away
        Takahe.block(self.organizer.identity.pk, self.guest.identity.pk)
        event = Event.objects.get(pk=event.pk)
        assert not event.is_visible_to(self.guest)

    def test_invited_list_visibility(self) -> None:
        event = self._event(invitees=[self.guest.identity, self.remote])
        html = _client(self.organizer).get(event.url).content.decode()
        assert "Invited" in html
        assert "@invremote@remote.example" in html
        html = _client(self.other).get(event.url).content.decode()
        assert "Invited" in html
        assert "@invremote@remote.example" not in html
        assert "@invguest@" not in html
        html = _client().get(event.url).content.decode()
        assert "Invited" not in html

    def test_account_removal_drops_invitations(self) -> None:
        event = self._event(invitees=[self.guest.identity])
        identity = APIdentity.objects.get(pk=self.guest.identity.pk)
        identity.clear()
        assert event.invitees.count() == 0
