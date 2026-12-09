"""Invitations to events, and the notifications about events: who is going,
what changed, and what the Mastodon API keeps out."""

import datetime
from collections.abc import Iterator
from typing import Any

import pytest
from django.test import Client
from django.utils import timezone

from activities.models import (
    FanOut,
    FanOutStates,
    Post,
    PostInteraction,
    PostInteractionStates,
    TimelineEvent,
)
from core.event_time import event_changes, merge_event_changes
from users.models import Block, Follow, FollowStates, Identity, InboxMessage
from users.models.inbox_message import InboxMessageStates

RSVP = PostInteraction.Types.rsvp


@pytest.fixture(autouse=True)
def _quiet_neodb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )


@pytest.fixture(autouse=True)
def _enable_federation(settings: Any) -> Iterator[None]:
    original = settings.SETUP.NO_FEDERATION
    settings.SETUP.NO_FEDERATION = False
    yield
    settings.SETUP.NO_FEDERATION = original


def _soon(days: int = 3) -> str:
    return (timezone.now() + datetime.timedelta(days=days)).isoformat()


def _local_event(
    identity: Identity, visibility: int = 0, mentions: list[Identity] | None = None
) -> Post:
    post = Post.create_local(
        author=identity,
        content="<p>Book club</p>",
        visibility=visibility,
    )
    post.type = Post.Types.event
    post.type_data = {
        "object": {
            "type": "Event",
            "name": "Book club",
            "startTime": _soon(),
            "joinMode": "free",
        }
    }
    post.save()
    if mentions:
        post.mentions.set(mentions)
    return Post.objects.get(pk=post.pk)


def _remote_event(remote: Identity, **extra: Any) -> dict:
    return {
        "id": "https://remote.test/events/1",
        "type": "Event",
        "attributedTo": remote.actor_uri,
        "name": "Concert",
        "content": "<p>Music</p>",
        "published": "2026-01-01T00:00:00Z",
        "updated": "2026-01-01T00:00:00Z",
        "startTime": "2030-06-01T19:00:00+02:00",
        "endTime": "2030-06-01T22:00:00+02:00",
        "location": {"type": "Place", "name": "Hall", "address": "1 Main St"},
        "to": ["as:Public"],
        **extra,
    }


def _receive(message: dict) -> str:
    return str(InboxMessageStates.handle_received(InboxMessage(message=message)))


def _run(row: PostInteraction) -> PostInteraction:
    row = PostInteraction.objects.get(pk=row.pk)
    if row.state == "new":
        assert PostInteractionStates.handle_new(row) is None
    elif row.state == "undone":
        assert PostInteractionStates.handle_undone(row) is None
    return PostInteraction.objects.get(pk=row.pk)


def _set(identity: Identity, post: Post, value: str | None) -> PostInteraction:
    """Gives or takes back an answer of a member here, as NeoDB does."""
    row = PostInteraction.objects.filter(
        type=RSVP, identity=identity, post=post
    ).first()
    if row is None:
        row = PostInteraction.objects.create(
            type=RSVP, identity=identity, post=post, value=value
        )
    elif value is None:
        row.transition_perform(PostInteractionStates.undone)
    else:
        row.value = value
        row.save()
        row.transition_perform(PostInteractionStates.new)
    return _run(row)


def _notes(identity: Identity, kind: str) -> list[TimelineEvent]:
    return list(
        TimelineEvent.objects.filter(identity=identity, type=kind, dismissed=False)
    )


@pytest.mark.django_db
def test_invitees_are_mentioned_and_reached(
    identity: Identity,
    other_identity: Identity,
    remote_identity: Identity,
    config_system: Any,
) -> None:
    post = _local_event(
        identity,
        visibility=Post.Visibilities.followers,
        mentions=[other_identity, remote_identity],
    )
    document = post.to_ap()
    # Gancio accepts only these kinds of tag
    assert {t["type"] for t in document["tag"]} <= {"Mention", "Hashtag"}
    mentions = [t for t in document["tag"] if t["type"] == "Mention"]
    assert {m["href"] for m in mentions} == {
        other_identity.actor_uri,
        remote_identity.actor_uri,
    }
    assert remote_identity.actor_uri in document["cc"]
    assert document["to"] == [post.author.followers_uri]
    targets = set(post.get_targets())
    # neither follows the organizer
    assert {other_identity, remote_identity} <= targets
    # a member here gets a mention, which NeoDB shows as an invitation
    fan_out = FanOut.objects.create(
        type=FanOut.Types.post, identity=other_identity, subject_post=post
    )
    FanOutStates.handle_new(fan_out)
    assert _notes(other_identity, "mentioned")
    # one who blocks the organizer gets nothing
    Block.objects.create(source=other_identity, target=identity, mute=False)
    TimelineEvent.objects.filter(identity=other_identity).delete()
    fan_out = FanOut.objects.create(
        type=FanOut.Types.post_edited, identity=other_identity, subject_post=post
    )
    assert FanOutStates.handle_new(fan_out) == FanOutStates.skipped
    assert not _notes(other_identity, "mentioned")


@pytest.mark.django_db
def test_peer_invitee_answers_followers_only_event(
    identity: Identity, remote_identity: Identity, config_system: Any
) -> None:
    post = _local_event(identity, visibility=Post.Visibilities.followers)

    def join(n: int) -> None:
        _receive(
            {
                "type": "Join",
                "id": f"https://remote.test/answers/{n}",
                "actor": remote_identity.actor_uri,
                "object": post.object_uri,
            }
        )

    join(1)
    assert not PostInteraction.objects.filter(post=post, type=RSVP).exists()
    post.mentions.add(remote_identity)
    join(2)
    row = PostInteraction.objects.get(post=post, type=RSVP)
    assert row.value == "going"
    assert not Follow.objects.filter(
        source=remote_identity, target=identity, state=FollowStates.accepted
    ).exists()


@pytest.mark.django_db
def test_organizer_told_of_answers_once(
    identity: Identity,
    other_identity: Identity,
    remote_identity: Identity,
    config_system: Any,
) -> None:
    post = _local_event(identity)
    row = _set(other_identity, post, "going")
    [note] = _notes(identity, "rsvp")
    assert note.subject_identity == other_identity
    assert note.subject_post == post
    assert note.subject_post_interaction == row
    # back and forth changes it in place
    _set(other_identity, post, "maybe")
    _set(other_identity, post, "going")
    assert [n.pk for n in _notes(identity, "rsvp")] == [note.pk]
    # not going, and taken back, hide it
    _set(other_identity, post, "declined")
    assert not _notes(identity, "rsvp")
    _set(other_identity, post, "maybe")
    assert [n.pk for n in _notes(identity, "rsvp")] == [note.pk]
    _set(other_identity, post, None)
    assert not _notes(identity, "rsvp")
    # an answer of a peer, and its Leave
    _receive(
        {
            "type": "Join",
            "id": "https://remote.test/answers/1",
            "actor": remote_identity.actor_uri,
            "object": post.object_uri,
        }
    )
    _run(PostInteraction.objects.get(post=post, identity=remote_identity))
    [note] = _notes(identity, "rsvp")
    assert note.subject_identity == remote_identity
    _receive(
        {
            "type": "Leave",
            "id": "https://remote.test/answers/2",
            "actor": remote_identity.actor_uri,
            "object": post.object_uri,
        }
    )
    assert not _notes(identity, "rsvp")


@pytest.mark.django_db
def test_leave_and_join_do_not_add_unread(
    identity: Identity, other_identity: Identity, config_system: Any
) -> None:
    post = _local_event(identity)
    _set(other_identity, post, "going")
    [note] = _notes(identity, "rsvp")
    TimelineEvent.objects.filter(pk=note.pk).update(seen=True)
    for _ in range(3):
        _set(other_identity, post, None)
        assert not _notes(identity, "rsvp")
        _set(other_identity, post, "going")
        [again] = _notes(identity, "rsvp")
        assert again.pk == note.pk and again.seen
    # another answer than the one seen is news, and newest
    _set(other_identity, post, "maybe")
    [changed] = _notes(identity, "rsvp")
    assert changed.pk == note.pk and not changed.seen
    assert changed.metadata == {"value": "maybe"}
    assert changed.created > note.created


@pytest.mark.django_db
def test_merge_event_changes() -> None:
    assert merge_event_changes(None, ["time"]) == ["time"]
    assert merge_event_changes(["place"], ["time"]) == ["time", "place"]
    assert merge_event_changes(["cancelled", "time"], ["uncancelled"]) == [
        "uncancelled",
        "time",
    ]
    assert merge_event_changes(["bogus", "online"], ["bogus"]) == ["online"]


def _followers_event(
    identity: Identity, mentions: list[Identity], visibility: int = 2
) -> Post:
    post = _local_event(identity, visibility=visibility, mentions=mentions)
    for target in mentions:
        if target.local:
            for kind in (TimelineEvent.Types.post, TimelineEvent.Types.mentioned):
                TimelineEvent.objects.create(
                    identity=target,
                    type=kind,
                    subject_post=post,
                    subject_identity=identity,
                )
    return post


def _peer(remote_identity: Identity, n: int) -> Identity:
    """One more person on the server of ``remote_identity``, behind the same
    shared inbox."""
    Identity.objects.filter(pk=remote_identity.pk).update(
        shared_inbox_uri="https://remote.test/inbox/"
    )
    return Identity.objects.create(
        actor_uri=f"https://remote.test/test-actor-{n}/",
        inbox_uri=f"https://remote.test/@test{n}/inbox/",
        shared_inbox_uri="https://remote.test/inbox/",
        username=f"test{n}",
        domain=remote_identity.domain,
        local=False,
    )


def _remove(post: Post, removed: list[Identity]) -> None:
    post.mentions.remove(*removed)
    InboxMessage.create_internal(
        {
            "type": "EventInvitees",
            "object": post.pk,
            "removed": [i.pk for i in removed],
            "added": [],
        }
    )
    message = InboxMessage.objects.latest("pk")
    assert str(InboxMessageStates.handle_received(message)) == "processed"


@pytest.mark.django_db
def test_removed_invitees_lose_a_followers_only_event(
    identity: Identity,
    other_identity: Identity,
    remote_identity: Identity,
    config_system: Any,
) -> None:
    post = _followers_event(identity, [other_identity, remote_identity])
    pending = [
        FanOut.objects.create(identity=i, type=FanOut.Types.post, subject_post=post)
        for i in (other_identity, remote_identity)
    ]
    _remove(post, [other_identity, remote_identity])
    # deliveries not sent yet are dropped, and the timeline rows go
    for fan_out in pending:
        fan_out.refresh_from_db()
        assert fan_out.state == "skipped"
    assert not TimelineEvent.objects.filter(subject_post=post, identity=other_identity)
    # the peer keeps what its server got: a Delete would leave a tombstone
    # there that refuses the event for good
    assert not FanOut.objects.filter(subject_post=post, type="post_deleted").exists()


@pytest.mark.django_db
def test_removed_invitee_who_follows_keeps_the_event(
    identity: Identity,
    other_identity: Identity,
    remote_identity: Identity,
    config_system: Any,
) -> None:
    for source in (other_identity, remote_identity):
        Follow.objects.create(
            source=source, target=identity, state=FollowStates.accepted
        )
    post = _followers_event(identity, [other_identity, remote_identity])
    update = FanOut.objects.create(
        identity=remote_identity, type=FanOut.Types.post_edited, subject_post=post
    )
    _remove(post, [other_identity, remote_identity])
    assert TimelineEvent.objects.filter(
        subject_post=post, identity=other_identity, type="post"
    ).exists()
    update.refresh_from_db()
    assert update.state == "new"


@pytest.mark.django_db
def test_removed_invitee_on_a_shared_inbox_keeps_the_delivery_of_the_server(
    identity: Identity,
    remote_identity: Identity,
    config_system: Any,
) -> None:
    neighbour = _peer(remote_identity, 2)
    Follow.objects.create(
        source=neighbour, target=identity, state=FollowStates.accepted
    )
    post = _followers_event(identity, [remote_identity])
    # the one delivery to the shared inbox, made out to the removed person
    pending = FanOut.objects.create(
        identity=remote_identity, type=FanOut.Types.post, subject_post=post
    )
    _remove(post, [remote_identity])
    pending.refresh_from_db()
    assert pending.state == "new"
    assert neighbour in set(post.get_targets())
    # a public event reaches them anyway
    public = _followers_event(identity, [remote_identity], visibility=0)
    pending = FanOut.objects.create(
        identity=remote_identity, type=FanOut.Types.post, subject_post=public
    )
    _remove(public, [remote_identity])
    pending.refresh_from_db()
    assert pending.state == "new"


@pytest.mark.django_db
def test_added_invitee_of_a_peer_gets_a_create(
    identity: Identity,
    other_identity: Identity,
    remote_identity: Identity,
    config_system: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    neighbour = _peer(remote_identity, 2)
    post = _local_event(identity, mentions=[remote_identity, neighbour, other_identity])
    Post.handle_event_invitees(
        {
            "object": post.pk,
            "added": [remote_identity.pk, neighbour.pk, other_identity.pk],
        }
    )
    # one for each inbox, and none for a member here
    [create] = FanOut.objects.filter(subject_post=post, type="post")
    assert create.identity in (remote_identity, neighbour)
    sent: list[dict] = []
    monkeypatch.setattr(
        Identity,
        "signed_request",
        lambda self, method, uri, body=None: sent.append(body),
    )
    FanOutStates.handle_new(create)
    assert sent[0]["type"] == "Create"
    assert sent[0]["object"]["id"] == post.object_uri


@pytest.mark.django_db
@pytest.mark.parametrize("organizer_blocks", [True, False])
def test_added_invitee_with_a_block_gets_nothing(
    identity: Identity,
    remote_identity: Identity,
    config_system: Any,
    organizer_blocks: bool,
) -> None:
    if organizer_blocks:
        Block.objects.create(source=identity, target=remote_identity, mute=False)
    else:
        Block.objects.create(source=remote_identity, target=identity, mute=False)
    post = _local_event(identity, mentions=[remote_identity])
    Post.handle_event_invitees({"object": post.pk, "added": [remote_identity.pk]})
    assert not FanOut.objects.filter(subject_post=post, type="post").exists()
    # a mute is no block
    Block.objects.all().update(mute=True)
    Post.handle_event_invitees({"object": post.pk, "added": [remote_identity.pk]})
    assert FanOut.objects.filter(subject_post=post, type="post").exists()


@pytest.mark.django_db
@pytest.mark.parametrize("mute", [True, False])
def test_no_answer_notification_from_one_muted_or_blocked(
    identity: Identity, other_identity: Identity, config_system: Any, mute: bool
) -> None:
    Block.objects.create(source=identity, target=other_identity, mute=mute)
    post = _local_event(identity)
    _set(other_identity, post, "going")
    assert not _notes(identity, "rsvp")


@pytest.mark.django_db
def test_answer_notification_failure_does_not_hold_the_answer(
    identity: Identity,
    other_identity: Identity,
    config_system: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(TimelineEvent, "sync_rsvp", classmethod(boom))
    post = _local_event(identity)
    row = _set(other_identity, post, "going")
    assert row.state == PostInteractionStates.fanned_out


def _update(remote: Identity, n: int, **changes: Any) -> str:
    obj = _remote_event(remote, updated=f"2026-01-0{n + 1}T00:00:00Z", **changes)
    return _receive(
        {
            "type": "Update",
            "id": f"https://remote.test/updates/{n}",
            "actor": remote.actor_uri,
            "object": obj,
        }
    )


@pytest.mark.django_db
def test_update_of_a_peer_event_tells_what_changed(
    identity: Identity,
    other_identity: Identity,
    remote_identity: Identity,
    config_system: Any,
) -> None:
    post = Post.by_ap(_remote_event(remote_identity), create=True)
    _set(identity, post, "going")
    _set(other_identity, post, "declined")
    # the text alone, and the same time with another offset, tell nothing
    assert _update(remote_identity, 1, name="Concert!", content="<p>More</p>") == (
        "processed"
    )
    assert _update(
        remote_identity,
        2,
        startTime="2030-06-01T17:00:00Z",
        endTime="2030-06-01T20:00:00.000Z",
    ) == ("processed")
    assert not _notes(identity, "event_updated")
    _update(remote_identity, 3, startTime="2030-06-01T20:00:00+02:00")
    _update(
        remote_identity,
        4,
        startTime="2030-06-01T20:00:00+02:00",
        location={"type": "Place", "name": "Big hall"},
    )
    _update(
        remote_identity,
        5,
        startTime="2030-06-01T20:00:00+02:00",
        location={"type": "Place", "name": "Big hall"},
        eventStatus="EventCancelled",
    )
    # one notification not seen yet tells all of them
    [note] = _notes(identity, "event_updated")
    assert note.metadata["changes"] == ["cancelled", "time", "place"]
    assert note.subject_identity == remote_identity
    assert not _notes(other_identity, "event_updated")
    # a late copy of an older version changes nothing
    _update(remote_identity, 2, startTime="2030-06-02T20:00:00+02:00")
    assert len(_notes(identity, "event_updated")) == 1
    # once seen, a later change makes a new one
    TimelineEvent.objects.filter(pk=note.pk).update(seen=True)
    _update(
        remote_identity,
        6,
        startTime="2030-06-01T20:00:00+02:00",
        location={"type": "Place", "name": "Big hall"},
    )
    notes = sorted(_notes(identity, "event_updated"), key=lambda n: n.pk)
    assert [n.metadata["changes"] for n in notes] == [
        ["cancelled", "time", "place"],
        ["uncancelled"],
    ]


@pytest.mark.django_db
def test_update_never_fails_on_the_notification(
    identity: Identity,
    remote_identity: Identity,
    config_system: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    post = Post.by_ap(_remote_event(remote_identity), create=True)
    _set(identity, post, "going")

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(TimelineEvent, "add_event_updated", classmethod(boom))
    assert _update(remote_identity, 1, startTime="2030-06-02T19:00:00+02:00") == (
        "processed"
    )
    post.refresh_from_db()
    assert post.type_data["object"]["startTime"] == "2030-06-02T19:00:00+02:00"


def test_event_changes() -> None:
    base = {
        "startTime": "2030-06-01T19:00:00+02:00",
        "location": [
            {"type": "Place", "id": "https://a.test/p/1", "name": "Hall"},
            {"type": "VirtualLocation", "url": "https://meet.test/a"},
        ],
    }
    assert event_changes(base, dict(base, name="Other")) == []
    assert event_changes(base, dict(base, startTime="2030-06-01T17:00:00Z")) == []
    assert event_changes(base, dict(base, endTime="2030-06-01T22:00:00+02:00")) == [
        "time"
    ]
    assert (
        event_changes(
            base, dict(base, endTime="2030-06-01T22:00:00+02:00", displayEndTime=False)
        )
        == []
    )
    assert event_changes(base, dict(base, isAllDayEvent=True)) == ["time"]
    moved = [dict(base["location"][0], id="https://a.test/p/2"), base["location"][1]]
    assert event_changes(base, dict(base, location=moved)) == ["place"]
    online = [base["location"][0], {"type": "VirtualLocation", "url": "https://x"}]
    assert event_changes(base, dict(base, location=online)) == ["online"]
    assert event_changes(base, dict(base, **{"ical:status": "CANCELLED"})) == [
        "cancelled"
    ]
    assert event_changes(dict(base, eventStatus="EventCancelled"), base) == [
        "uncancelled"
    ]
    # nothing a peer sends makes it fail
    for odd in ({"startTime": 5}, {"location": "x"}, {"location": [None, 3]}, {}):
        assert isinstance(event_changes(base, odd), list)


@pytest.mark.django_db
def test_mastodon_api_keeps_event_notifications_out(
    api_client: Client,
    identity: Identity,
    other_identity: Identity,
    remote_identity: Identity,
    config_system: Any,
) -> None:
    post = _local_event(identity)
    row = _set(other_identity, post, "going")
    assert _notes(identity, "rsvp")
    for kind in ("event_updated", "event_reminder"):
        TimelineEvent.objects.create(
            identity=identity,
            type=kind,
            subject_post=post,
            subject_identity=remote_identity,
            metadata={"changes": ["time"]},
        )
    follow = TimelineEvent.objects.create(
        identity=identity,
        type=TimelineEvent.Types.followed,
        subject_identity=remote_identity,
    )
    data = api_client.get("/api/v1/notifications").json()
    assert [n["id"] for n in data] == [str(follow.pk)]
    for note in TimelineEvent.objects.filter(
        identity=identity, type__in=["rsvp", "event_updated", "event_reminder"]
    ):
        assert api_client.get(f"/api/v1/notifications/{note.pk}").status_code == 404
    assert api_client.get("/api/v1/notifications/unread_count").json() == {"count": 1}
    api_client.post("/api/v1/notifications/clear", {})
    # clearing for Mastodon clients leaves the event notifications to NeoDB
    assert TimelineEvent.objects.filter(
        identity=identity, type="rsvp", dismissed=False
    ).exists()
    assert row.state == PostInteractionStates.fanned_out
