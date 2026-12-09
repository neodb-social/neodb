from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connections
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from common.models import SiteConfig
from journal.jobs.event_reminder import EventReminder, due_events, remind_events
from journal.models import Event
from takahe.models import Identity as TakaheIdentity
from takahe.models import Post, PostInteraction, TimelineEvent
from takahe.utils import Takahe
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import APIdentity, User


def _client(user: User | None = None) -> Client:
    client = Client()
    if user:
        client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return client


def _answer(
    user: User | APIdentity, post_id: int | None, value: str
) -> PostInteraction:
    """An answer as the stator leaves it: given, and sent if owed."""
    identity = user.identity if isinstance(user, User) else user
    assert post_id
    return PostInteraction.objects.create(
        type="rsvp",
        identity_id=identity.pk,
        post_id=post_id,
        value=value,
        state="fanned_out",
    )


def _peer_event(author: APIdentity, n: int = 1, **extra: Any) -> Post:
    start = timezone.now() + timedelta(hours=6)
    obj = {
        "id": f"https://remote.example/events/{n}",
        "type": "Event",
        "name": "Peer <b>party</b>",
        "startTime": start.isoformat(),
        "joinMode": "free",
        **extra,
    }
    return Post.objects.create(
        author_id=author.pk,
        local=False,
        type="Event",
        object_uri=obj["id"],
        url=obj["id"],
        content="<p>Peer party</p>",
        visibility=Post.Visibilities.public,
        state="fanned_out",
        type_data={"object": obj},
    )


def _events(user: User, kind: str | None = None) -> list[TimelineEvent]:
    qs = TimelineEvent.objects.filter(identity_id=user.identity.pk)
    return list(qs.filter(type=kind) if kind else qs)


@pytest.mark.django_db(databases="__all__")
class TestEventNotify:
    @pytest.fixture(autouse=True)
    def setup_data(self) -> None:
        self.organizer = User.register(email="ntforg@test.com", username="ntforg")
        self.going = User.register(email="ntfgo@test.com", username="ntfgo")
        self.maybe = User.register(email="ntfmay@test.com", username="ntfmay")
        self.declined = User.register(email="ntfdec@test.com", username="ntfdec")
        self.muting = User.register(email="ntfmute@test.com", username="ntfmute")
        self.remote = _make_remote_identity("ntfremote")

    def _event(self, **kwargs: Any) -> Event:
        return Event.update_local_event(
            self.organizer.identity,
            title=kwargs.pop("title", "Book club"),
            start_time=kwargs.pop("start_time", timezone.now() + timedelta(days=3)),
            timezone="America/New_York",
            **kwargs,
        )

    def _answered(self) -> Event:
        event = self._event(location_name="Back room")
        post_id = event.latest_post_id
        _answer(self.going, post_id, "going")
        _answer(self.maybe, post_id, "maybe")
        _answer(self.declined, post_id, "declined")
        _answer(self.muting, post_id, "going")
        Takahe.mute(self.muting.identity.pk, self.organizer.identity.pk)
        return event

    def test_local_change_tells_those_going(self) -> None:
        event = self._answered()
        start = event.start_time
        # the text alone, and the same time in another zone, tell nothing
        event = self._event(
            event=event,
            title="Book club!",
            body="More",
            location_name="Back room",
            start_time=start,
        )
        event = self._event(
            event=event,
            title="Book club!",
            location_name="Back room",
            start_time=start.astimezone(UTC),
        )
        assert not TimelineEvent.objects.filter(type="event_updated").exists()
        event = self._event(
            event=event,
            title="Book club!",
            location_name="Front room",
            start_time=start + timedelta(hours=1),
        )
        for user in (self.going, self.maybe):
            (note,) = _events(user, "event_updated")
            assert note.metadata == {"changes": ["time", "place"]}
            assert note.subject_identity_id == self.organizer.identity.pk
            assert note.subject_post_id == event.latest_post_id
        for user in (self.declined, self.muting, self.organizer):
            assert not _events(user, "event_updated")
        before = _events(self.going, "event_updated")[0].created
        event.cancel()
        # into the notification not seen yet, made newest
        (note,) = _events(self.going, "event_updated")
        assert note.metadata == {"changes": ["cancelled", "time", "place"]}
        assert note.created > before
        html = _client(self.going).get(reverse("social:events")).content.decode()
        assert "changed an event you responded to" in html
        assert "It is cancelled." in html
        assert "The time changed." in html
        assert "The place changed." in html
        # gone with the event
        assert event.latest_post_id
        Takahe.delete_posts([event.latest_post_id])
        html = _client(self.going).get(reverse("social:events")).content.decode()
        assert "changed an event you responded to" not in html

    def test_online_and_uncancel(self) -> None:
        event = self._answered()
        same = {
            "location_name": "Back room",
            "online_url": "https://meet.example/a",
            "start_time": event.start_time,
        }
        event = self._event(event=event, **same)
        TimelineEvent.objects.filter(type="event_updated").update(seen=True)
        event = self._event(event=event, status="cancelled", **same)
        event = self._event(event=event, **same)
        changes = [
            (n.metadata or {})["changes"] for n in _events(self.going, "event_updated")
        ]
        # of cancelled and uncancelled, an unseen one keeps only the later
        assert sorted(changes) == [["online"], ["uncancelled"]]

    def test_followers_only_event_tells_only_those_who_see_it(self) -> None:
        event = self._event(visibility=1)
        Takahe.follow(self.going.identity.pk, self.organizer.identity.pk, True)
        _answer(self.going, event.latest_post_id, "going")
        _answer(self.maybe, event.latest_post_id, "maybe")
        event = self._event(
            event=event, visibility=1, start_time=event.start_time + timedelta(hours=1)
        )
        assert _events(self.going, "event_updated")
        assert not _events(self.maybe, "event_updated")
        # one who no longer sees the event is not shown what was made before
        TimelineEvent.objects.create(
            identity_id=self.maybe.identity.pk,
            type="event_updated",
            subject_post_id=event.latest_post_id,
            subject_identity_id=self.organizer.identity.pk,
            metadata={"changes": ["time"]},
        )
        html = _client(self.maybe).get(reverse("social:events")).content.decode()
        assert "changed an event you responded to" not in html

    def test_invitation_renders_with_answers(self) -> None:
        event = self._event(invitees=[self.going.identity])
        TimelineEvent.objects.create(
            identity_id=self.going.identity.pk,
            type="mentioned",
            subject_post_id=event.latest_post_id,
            subject_identity_id=self.organizer.identity.pk,
        )
        html = _client(self.going).get(reverse("social:events")).content.decode()
        assert "invited you to an event" in html
        assert "mentioned you" not in html
        assert reverse("journal:post_rsvp", args=[event.latest_post_id]) in html
        # a peer's event that mentions one is an invitation too
        post = _peer_event(self.remote)
        TimelineEvent.objects.create(
            identity_id=self.maybe.identity.pk,
            type="mentioned",
            subject_post=post,
            subject_identity_id=self.remote.pk,
        )
        html = _client(self.maybe).get(reverse("social:events")).content.decode()
        assert "invited you to an event" in html
        assert "Peer &lt;b&gt;party&lt;/b&gt;" in html or "Peer party" in html
        assert "<b>party</b>" not in html
        assert reverse("journal:post_rsvp", args=[post.pk]) in html

    def test_rsvp_notification_renders(self) -> None:
        event = self._event()
        row = _answer(self.maybe, event.latest_post_id, "maybe")
        TimelineEvent.objects.create(
            identity_id=self.organizer.identity.pk,
            type="rsvp",
            subject_post_id=event.latest_post_id,
            subject_identity_id=self.maybe.identity.pk,
            subject_post_interaction=row,
        )
        client = _client(self.organizer)
        html = client.get(reverse("social:events")).content.decode()
        assert "may go to your event" in html
        assert event.url in html
        page = client.get(reverse("social:notification")).content.decode()
        assert "1 unread" in page
        client.post(reverse("social:dismiss_notification"))
        assert not TimelineEvent.objects.filter(
            identity_id=self.organizer.identity.pk, type="rsvp", seen=False
        ).exists()

    def test_notification_page_query_count(self) -> None:
        def page_queries() -> int:
            client = _client(self.going)
            with (
                CaptureQueriesContext(connections["default"]) as neodb,
                CaptureQueriesContext(connections["takahe"]) as takahe,
            ):
                r = client.get(reverse("social:events"))
            assert r.status_code == 200
            return len(neodb) + len(takahe)

        def add(n: int) -> None:
            for i in range(n):
                event = self._event(
                    title=f"Club {n}-{i}", invitees=[self.going.identity]
                )
                post_id = event.latest_post_id
                row = _answer(self.going, post_id, "going")
                for kind in ("mentioned", "event_updated", "event_reminder"):
                    TimelineEvent.objects.create(
                        identity_id=self.going.identity.pk,
                        type=kind,
                        subject_post_id=post_id,
                        subject_identity_id=self.organizer.identity.pk,
                        metadata={"changes": ["time"]},
                    )
                peer = _peer_event(self.remote, n * 10 + i)
                _answer(self.going, peer.pk, "maybe")
                TimelineEvent.objects.create(
                    identity_id=self.going.identity.pk,
                    type="event_updated",
                    subject_post=peer,
                    subject_identity_id=self.remote.pk,
                    metadata={"changes": ["place"]},
                )
                assert row

        add(1)
        page_queries()
        few = page_queries()
        add(2)
        many = page_queries()
        assert many == few, (few, many)


@pytest.mark.django_db(databases="__all__")
class TestEventReminder:
    @pytest.fixture(autouse=True)
    def setup_data(self) -> None:
        self.organizer = User.register(email="remorg@test.com", username="remorg")
        self.member = User.register(email="remmem@test.com", username="remmem")
        self.other = User.register(email="remoth@test.com", username="remoth")
        self.remote = _make_remote_identity("remremote")

    def _event(self, start: datetime, **kwargs: Any) -> Event:
        return Event.update_local_event(
            self.organizer.identity,
            title=kwargs.pop("title", "Book club"),
            start_time=start,
            timezone="Europe/Berlin",
            **kwargs,
        )

    def _reminders(self, user: User) -> list[TimelineEvent]:
        return _events(user, "event_reminder")

    def test_window_and_once_per_start(self) -> None:
        now = timezone.now()
        soon = self._event(now + timedelta(hours=23, minutes=59))
        later = self._event(now + timedelta(hours=24, minutes=1), title="Later")
        started = self._event(now - timedelta(minutes=1), title="Started")
        for event in (soon, later, started):
            _answer(self.member, event.latest_post_id, "going")
        assert remind_events(now) == 1
        (note,) = self._reminders(self.member)
        assert note.subject_post_id == soon.latest_post_id
        assert note.subject_identity_id == self.organizer.identity.pk
        # a second run does not remind again
        assert remind_events(now) == 0
        # a later run finds the later one
        assert remind_events(now + timedelta(minutes=15)) == 1
        # moved to another time, it reminds again
        soon = Event.update_local_event(
            self.organizer.identity,
            title="Book club",
            start_time=now + timedelta(hours=20),
            timezone="Europe/Berlin",
            event=soon,
        )
        assert remind_events(now) == 1
        assert len(self._reminders(self.member)) == 3

    def test_no_reminder_for_cancelled_declined_taken_back(self) -> None:
        now = timezone.now()
        cancelled = self._event(now + timedelta(hours=2), status="cancelled")
        _answer(self.member, cancelled.latest_post_id, "going")
        declined = self._event(now + timedelta(hours=2), title="Declined")
        _answer(self.member, declined.latest_post_id, "declined")
        back = self._event(now + timedelta(hours=2), title="Back")
        row = _answer(self.member, back.latest_post_id, "maybe")
        row.state = "undone_fanned_out"
        row.save()
        assert remind_events(now) == 0
        assert not self._reminders(self.member)

    def test_all_day_waits_for_its_day(self) -> None:
        now = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
        berlin_midnight = datetime(2030, 5, 3, 0, 0, tzinfo=UTC) - timedelta(hours=2)
        event = self._event(
            berlin_midnight,
            all_day=True,
            end_time=berlin_midnight + timedelta(days=1),
        )
        _answer(self.member, event.latest_post_id, "going")
        assert event.latest_post_id not in due_events(now)
        assert event.latest_post_id in due_events(now + timedelta(hours=12))

    def test_no_reminder_for_one_who_lost_sight_or_is_blocked(self) -> None:
        now = timezone.now()
        Takahe.follow(self.member.identity.pk, self.organizer.identity.pk, True)
        followers = self._event(now + timedelta(hours=2), visibility=1)
        _answer(self.member, followers.latest_post_id, "going")
        public = self._event(now + timedelta(hours=3), title="Public")
        _answer(self.other, public.latest_post_id, "going")
        Takahe.unfollow(self.member.identity.pk, self.organizer.identity.pk)
        Takahe.block(self.organizer.identity.pk, self.other.identity.pk)
        assert remind_events(now) == 0
        assert not self._reminders(self.member)
        assert not self._reminders(self.other)

    def test_replaced_post_is_not_read(self, caplog: pytest.LogCaptureFixture) -> None:
        now = timezone.now()
        start = now + timedelta(hours=2)
        event = self._event(start)
        old = event.latest_post_id
        assert old
        event = self._event(start, event=event, visibility=1)
        new = event.latest_post_id
        assert new and new != old
        _answer(self.member, new, "going")
        Takahe.follow(self.member.identity.pk, self.organizer.identity.pk, True)
        # the old post is purged a day after it is deleted
        Post.objects.filter(pk=old).delete()
        assert set(due_events(now)) == {new}
        assert remind_events(now) == 1
        assert "unable to" not in caplog.text

    def test_peer_event(self) -> None:
        now = timezone.now()
        post = _peer_event(self.remote, 7)
        cancelled = _peer_event(self.remote, 8, eventStatus="EventCancelled")
        far = _peer_event(
            self.remote, 9, startTime=(now + timedelta(days=3)).isoformat()
        )
        for p in (post, cancelled, far):
            _answer(self.member, p.pk, "going")
        due = due_events(now)
        assert post.pk in due and cancelled.pk not in due and far.pk not in due
        assert remind_events(now) == 1
        # muting the organizer stops reminders
        Takahe.mute(self.other.identity.pk, self.remote.pk)
        _answer(self.other, post.pk, "going")
        assert remind_events(now) == 0

    def test_one_bad_row_does_not_stop_the_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = timezone.now()
        first = self._event(now + timedelta(hours=1))
        second = self._event(now + timedelta(hours=2), title="Second")
        _answer(self.member, first.latest_post_id, "going")
        _answer(self.member, second.latest_post_id, "going")
        real = Takahe.attendees_here

        def flaky(post: Post) -> list[int]:
            if post.pk == first.latest_post_id:
                raise RuntimeError("boom")
            return real(post)

        monkeypatch.setattr(Takahe, "attendees_here", staticmethod(flaky))
        assert remind_events(now) == 1

    def test_cron_switch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(SiteConfig.system, "disable_cron_jobs", [])
        assert EventReminder.get_enabled_interval() == timedelta(minutes=15)
        monkeypatch.setattr(SiteConfig.system, "disable_cron_jobs", ["EventReminder"])
        assert EventReminder.get_enabled_interval() is None

    def test_hidden_answer_notification_is_not_listed(self) -> None:
        event = self._event(timezone.now() + timedelta(days=3))
        row = _answer(self.member, event.latest_post_id, "going")
        note = TimelineEvent.objects.create(
            identity_id=self.organizer.identity.pk,
            type="rsvp",
            subject_post_id=event.latest_post_id,
            subject_identity_id=self.member.identity.pk,
            subject_post_interaction=row,
        )
        events = Takahe.get_events(self.organizer.identity.pk, ["rsvp"])
        assert list(events) == [note]
        TimelineEvent.objects.filter(pk=note.pk).update(dismissed=True)
        assert not Takahe.get_events(self.organizer.identity.pk, ["rsvp"]).exists()

    def test_visibility_change_keeps_organizer_notifications(self) -> None:
        event = self._event(timezone.now() + timedelta(days=3))
        old = event.latest_post_id
        row = _answer(self.member, old, "going")
        note = TimelineEvent.objects.create(
            identity_id=self.organizer.identity.pk,
            type="rsvp",
            subject_post_id=old,
            subject_identity_id=self.member.identity.pk,
            subject_post_interaction=row,
            seen=True,
            metadata={"value": "going"},
        )
        created = TimelineEvent.objects.get(pk=note.pk).created
        Takahe.follow(self.member.identity.pk, self.organizer.identity.pk, True)
        event = self._event(event.start_time, event=event, visibility=1)
        new = event.latest_post_id
        assert new and new != old
        (moved,) = TimelineEvent.objects.filter(subject_post_id=new, type="rsvp")
        assert moved.identity_id == self.organizer.identity.pk
        assert moved.subject_identity_id == self.member.identity.pk
        assert moved.seen and moved.metadata == {"value": "going"}
        assert moved.created == created
        assert moved.subject_post_interaction
        assert moved.subject_post_interaction.post_id == new

    def test_account_removal_drops_notifications(self) -> None:
        now = timezone.now()
        event = self._event(now + timedelta(hours=1))
        _answer(self.member, event.latest_post_id, "going")
        remind_events(now)
        assert self._reminders(self.member)
        APIdentity.objects.get(pk=self.member.identity.pk).clear()
        assert not self._reminders(self.member)
        assert TakaheIdentity.objects.filter(pk=self.member.identity.pk).exists()
