"""Answers to events (rsvp interactions): what peers send to a local event,
what a member here sends to a peer's event, and what neither may change."""

import copy
import datetime
import json
import re
from collections.abc import Callable

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pyld import jsonld
from pytest_httpx import HTTPXMock

from activities.models import (
    FanOut,
    FanOutStates,
    Post,
    PostInteraction,
    PostInteractionStates,
    PostStates,
)
from activities.models.post_interaction import RSVP_ACCEPTED, RSVP_PENDING
from core.event_time import rsvp_dialect
from core.ld import canonicalise
from stator.exceptions import TryAgainLater
from users.models import (
    Block,
    Domain,
    Follow,
    FollowStates,
    Identity,
    InboxMessage,
    InboxMessageStates,
)

RSVP = PostInteraction.Types.rsvp
INBOX = "https://remote.test/@test/inbox/"


@pytest.fixture(autouse=True)
def _quiet_neodb(monkeypatch):
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )


@pytest.fixture(autouse=True)
def _enable_federation(settings):
    original = settings.SETUP.NO_FEDERATION
    settings.SETUP.NO_FEDERATION = False
    yield
    settings.SETUP.NO_FEDERATION = original


def _soon() -> str:
    return (timezone.now() + datetime.timedelta(days=3)).isoformat()


def _local_event(identity: Identity, visibility: int = 0, **extra) -> Post:
    post = Post.create_local(
        author=identity, content="<p>Book club</p>", visibility=visibility
    )
    post.type = Post.Types.event
    post.type_data = {
        "object": {
            "type": "Event",
            "name": "Book club",
            "startTime": _soon(),
            "joinMode": "free",
            **extra,
        }
    }
    post.save()
    return Post.objects.get(pk=post.pk)


def _remote_event(remote_identity: Identity, n: int = 1, **extra) -> Post:
    obj = {
        "id": f"https://remote.test/events/{n}",
        "type": "Event",
        "attributedTo": remote_identity.actor_uri,
        "name": "Concert",
        "content": "<p>Music</p>",
        "published": "2026-01-01T00:00:00Z",
        "startTime": _soon(),
        **extra,
    }
    return Post.by_ap(obj, create=True)


def _receive(message: dict) -> str:
    return str(InboxMessageStates.handle_received(InboxMessage(message=message)))


def _rows(post: Post, identity: Identity | None = None):
    rows = PostInteraction.objects.filter(post=post, type=RSVP)
    return rows.filter(identity=identity) if identity else rows


def _answer(remote: Identity, post: Post, kind: str, obj, n: int = 1) -> str:
    return _receive(
        {
            "type": kind,
            "id": f"https://remote.test/answers/{n}",
            "actor": remote.actor_uri,
            "object": obj,
        }
    )


def _live(post: Post, identity: Identity) -> PostInteraction | None:
    return (
        _rows(post, identity)
        .filter(state__in=PostInteractionStates.group_active())
        .first()
    )


def _run(row: PostInteraction) -> PostInteraction:
    """Runs the state handler of a row, as the stator would."""
    row = PostInteraction.objects.get(pk=row.pk)
    if row.state == "new":
        assert PostInteractionStates.handle_new(row) is None
    elif row.state == "undone":
        assert PostInteractionStates.handle_undone(row) is None
    return PostInteraction.objects.get(pk=row.pk)


def _set(identity: Identity, post: Post, value: str | None) -> PostInteraction:
    """Gives or takes back an answer of a member here, as NeoDB does."""
    row = _rows(post, identity).first()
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


def _sent(row: PostInteraction) -> list[dict]:
    return [
        f.subject_document
        for f in FanOut.objects.filter(subject_post_interaction=row).order_by("pk")
    ]


# --- inbound, to a local event ---


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind,value",
    [
        ("Join", "going"),
        ("Accept", "going"),
        ("TentativeAccept", "maybe"),
        ("Reject", "declined"),
        ("TentativeReject", "declined"),
    ],
)
@pytest.mark.parametrize("form", ["string", "map", "embedded", "invite"])
def test_answer_in_each_object_form(
    identity, remote_identity, config_system, kind, value, form
):
    post = _local_event(identity)
    event = {"id": post.object_uri, "type": "Event", "name": "Book club"}
    obj = {
        "string": post.object_uri,
        "map": {"id": post.object_uri},
        "embedded": event,
        "invite": {
            "id": "https://remote.test/invites/1",
            "type": "Invite",
            "actor": identity.actor_uri,
            "object": event,
        },
    }[form]
    assert _answer(remote_identity, post, kind, obj) == "processed"
    row = _live(post, remote_identity)
    assert row is not None
    assert row.value == value
    assert row.object_uri == "https://remote.test/answers/1"
    assert row.metadata == {"dialect": "join" if kind == "Join" else "accept"}


@pytest.mark.django_db
def test_join_is_accepted_with_the_join_embedded(
    identity, remote_identity, config_system, httpx_mock: HTTPXMock
):
    post = _local_event(identity)
    join = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            {
                "mz": "https://joinmobilizon.org/ns#",
                "participationMessage": {"@id": "mz:participationMessage"},
            },
        ],
        "type": "Join",
        "id": "https://remote.test/join/7",
        "actor": remote_identity.actor_uri,
        "object": post.object_uri,
        "to": [identity.actor_uri],
        "cc": ["https://remote.test/events/1/participants"],
        "participationMessage": "See you there",
    }
    message = canonicalise(copy.deepcopy(join), include_security=True, outbound=False)
    assert _receive(message) == "processed"
    row = _run(_live(post, remote_identity))
    assert row.state == "fanned_out"
    fan_outs = list(FanOut.objects.filter(subject_post_interaction=row))
    assert len(fan_outs) == 1
    assert fan_outs[0].identity == remote_identity
    accept = fan_outs[0].subject_document
    assert accept["type"] == "Accept"
    assert accept["actor"] == identity.actor_uri
    assert accept["to"] == [remote_identity.actor_uri]
    assert "cc" not in accept
    assert accept["object"] == {
        "type": "Join",
        "id": "https://remote.test/join/7",
        "actor": remote_identity.actor_uri,
        "object": post.object_uri,
    }
    # signed by the organizer, delivered to the joiner alone
    httpx_mock.add_response(url=INBOX, status_code=202)
    assert FanOutStates.handle_new(fan_outs[0]) == FanOutStates.sent
    fan_outs[0].transition_perform(FanOutStates.sent)
    request = httpx_mock.get_request(url=INBOX)
    assert "signature" in request.headers
    body = json.loads(request.content)
    assert body["type"] == "Accept"
    assert body["actor"] == identity.actor_uri
    assert body["object"]["id"] == "https://remote.test/join/7"
    # a duplicate changes nothing and is not accepted again
    assert _receive(message) == "processed"
    assert FanOut.objects.filter(subject_post_interaction=row).count() == 1
    # the same answer with a new id is kept under that id and accepted again
    join2 = dict(message, id="https://remote.test/join/8")
    assert _receive(join2) == "processed"
    assert _rows(post).count() == 1
    row = _run(_live(post, remote_identity))
    assert row.object_uri == "https://remote.test/join/8"
    first, second = _sent(row)
    assert second["object"]["id"] == "https://remote.test/join/8"
    assert second["id"] != first["id"]


@pytest.mark.django_db
def test_mobilizon_join_then_leave(identity, remote_identity, config_system):
    post = _local_event(identity)
    assert _answer(remote_identity, post, "Join", post.object_uri) == "processed"
    assert _live(post, remote_identity).value == "going"
    # Leave names the event, not the Join
    assert _answer(remote_identity, post, "Leave", post.object_uri, 2) == "processed"
    assert _live(post, remote_identity) is None
    # Bonfire also sends Undo of the Join: nothing left to take back
    undo = {
        "type": "Undo",
        "id": "https://remote.test/undo/1",
        "actor": remote_identity.actor_uri,
        "object": {
            "type": "Join",
            "id": "https://remote.test/answers/1",
            "actor": remote_identity.actor_uri,
            "object": post.object_uri,
        },
    }
    assert _receive(undo) == "processed"
    # the Join delivered again after the Leave does not count again
    assert _answer(remote_identity, post, "Join", post.object_uri) == "processed"
    assert _live(post, remote_identity) is None


@pytest.mark.django_db
def test_friendica_accept_undo_reject(identity, remote_identity, config_system):
    post = _local_event(identity)
    accept = {
        "type": "Accept",
        "id": "https://remote.test/objects/1",
        "actor": remote_identity.actor_uri,
        "object": post.object_uri,
    }
    assert _receive(accept) == "processed"
    assert _live(post, remote_identity).value == "going"
    # no Accept goes back for this dialect
    assert _run(_live(post, remote_identity)).state == "fanned_out"
    assert not FanOut.objects.filter(subject_post=post).exclude(
        subject_post_interaction=None
    )
    undo = {
        "type": "Undo",
        "id": "https://remote.test/objects/2",
        "actor": remote_identity.actor_uri,
        "object": accept,
    }
    assert _receive(undo) == "processed"
    assert _live(post, remote_identity) is None
    reject = dict(accept, type="Reject", id="https://remote.test/objects/3")
    assert _receive(reject) == "processed"
    assert _live(post, remote_identity).value == "declined"
    assert _rows(post).count() == 1


@pytest.mark.django_db
def test_late_undo_of_a_replaced_answer(identity, remote_identity, config_system):
    post = _local_event(identity)
    _answer(remote_identity, post, "Accept", post.object_uri, 1)
    _answer(remote_identity, post, "TentativeAccept", post.object_uri, 2)
    assert _live(post, remote_identity).value == "maybe"
    undo = {
        "type": "Undo",
        "id": "https://remote.test/answers/3",
        "actor": remote_identity.actor_uri,
        "object": {
            "type": "Accept",
            "id": "https://remote.test/answers/1",
            "actor": remote_identity.actor_uri,
            "object": post.object_uri,
        },
    }
    assert _receive(undo) == "processed"
    assert _live(post, remote_identity).value == "maybe"
    # an Undo by someone else of this answer is refused
    other = dict(undo, object=dict(undo["object"], id="https://remote.test/answers/2"))
    other["object"]["actor"] = "https://remote.test/someone-else/"
    assert _receive(other) == "errored"
    assert _live(post, remote_identity).value == "maybe"


@pytest.mark.django_db
def test_answer_refusals(identity, remote_identity, remote_identity2, config_system):
    post = _local_event(identity)
    # an id on another host than the actor
    message = {
        "type": "Join",
        "id": "https://elsewhere.test/join/1",
        "actor": remote_identity.actor_uri,
        "object": post.object_uri,
    }
    assert _receive(message) == "errored"
    # not a local event, or not an event
    note = Post.create_local(author=identity, content="<p>Hi</p>")
    assert _answer(remote_identity, note, "Join", note.object_uri) == "processed"
    assert _answer(remote_identity, post, "Join", "https://remote.test/e/9") == (
        "processed"
    )
    assert not PostInteraction.objects.filter(type=RSVP).exists()
    # an id already taken by another event's answer
    other = _local_event(identity)
    _answer(remote_identity, other, "Join", other.object_uri, 5)
    assert _answer(remote_identity, post, "Join", post.object_uri, 5) == "errored"
    assert not _rows(post).exists()


@pytest.mark.django_db
def test_refused_by_rules(identity, remote_identity, config_system):
    blocked = _local_event(identity)
    Block.objects.create(
        source=identity, target=remote_identity, mute=False, state="sent"
    )
    _answer(remote_identity, blocked, "Join", blocked.object_uri, 1)
    assert not _rows(blocked).exists()
    Block.objects.all().delete()

    off = _local_event(identity, joinMode="external")
    _answer(remote_identity, off, "Join", off.object_uri, 2)
    assert not _rows(off).exists()

    cancelled = _local_event(identity, eventStatus="EventCancelled")
    _answer(remote_identity, cancelled, "Join", cancelled.object_uri, 3)
    _answer(remote_identity, cancelled, "TentativeAccept", cancelled.object_uri, 4)
    assert not _rows(cancelled).exists()
    _answer(remote_identity, cancelled, "Reject", cancelled.object_uri, 5)
    assert _live(cancelled, remote_identity).value == "declined"

    over = _local_event(
        identity, startTime="2020-01-01T10:00:00Z", endTime="2020-01-01T12:00:00Z"
    )
    _answer(remote_identity, over, "Join", over.object_uri, 6)
    assert not _rows(over).exists()

    deleted = _local_event(identity)
    Post.objects.filter(pk=deleted.pk).update(state="deleted")
    _answer(remote_identity, deleted, "Join", deleted.object_uri, 7)
    assert not _rows(deleted).exists()


@pytest.mark.django_db
def test_leave_of_a_cancelled_event(identity, remote_identity, config_system):
    post = _local_event(identity)
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    obj = dict(post.type_data["object"], eventStatus="EventCancelled")
    Post.objects.filter(pk=post.pk).update(type_data={"object": obj})
    assert _answer(remote_identity, post, "Leave", post.object_uri, 2) == "processed"
    assert _live(post, remote_identity) is None


@pytest.mark.django_db
def test_audience_rules(identity, remote_identity, config_system):
    followers = _local_event(identity, visibility=Post.Visibilities.followers)
    _answer(remote_identity, followers, "Join", followers.object_uri, 1)
    assert not _rows(followers).exists()
    Follow.objects.create(
        source=remote_identity, target=identity, state=FollowStates.accepted
    )
    _answer(remote_identity, followers, "Join", followers.object_uri, 2)
    assert _live(followers, remote_identity).value == "going"

    mentioned = _local_event(identity, visibility=Post.Visibilities.mentioned)
    _answer(remote_identity, mentioned, "Join", mentioned.object_uri, 3)
    assert not _rows(mentioned).exists()
    mentioned.mentions.add(remote_identity)
    _answer(remote_identity, mentioned, "Join", mentioned.object_uri, 4)
    assert _live(mentioned, remote_identity).value == "going"

    local_only = _local_event(identity, visibility=Post.Visibilities.local_only)
    _answer(remote_identity, local_only, "Join", local_only.object_uri, 5)
    assert not _rows(local_only).exists()


@pytest.mark.django_db
def test_organizer_does_not_answer(identity, config_system):
    post = _local_event(identity)
    message = {
        "type": "Join",
        "id": f"{identity.actor_uri}#join/1",
        "actor": identity.actor_uri,
        "object": post.object_uri,
    }
    assert _receive(message) == "processed"
    assert not _rows(post).exists()


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_follow_accept_and_reject_still_reach_follows(
    identity, remote_identity, config_system
):
    follow = Follow.objects.create(
        source=identity, target=remote_identity, state=FollowStates.pending_approval
    )
    follow.uri = f"{identity.actor_uri}follow/{follow.pk}/"
    follow.save()
    embedded = {
        "id": follow.uri,
        "type": "Follow",
        "actor": identity.actor_uri,
        "object": remote_identity.actor_uri,
    }
    for obj in (follow.uri, embedded):
        Follow.objects.filter(pk=follow.pk).update(state="pending_approval")
        message = {
            "type": "Accept",
            "id": "https://remote.test/accept/1",
            "actor": remote_identity.actor_uri,
            "object": obj,
        }
        assert _receive(message) == "processed"
        assert Follow.objects.get(pk=follow.pk).state == FollowStates.accepting
    Follow.objects.filter(pk=follow.pk).update(state="accepted")
    reject = {
        "type": "Reject",
        "id": "https://remote.test/reject/1",
        "actor": remote_identity.actor_uri,
        "object": follow.uri,
    }
    assert _receive(reject) == "processed"
    assert Follow.objects.get(pk=follow.pk).state == FollowStates.rejecting


@pytest.mark.django_db
def test_undo_of_unknown_answers_is_a_no_op(identity, remote_identity, config_system):
    for kind in ("Join", "Accept", "TentativeAccept", "Reject", "TentativeReject"):
        message = {
            "type": "Undo",
            "id": "https://remote.test/undo/9",
            "actor": remote_identity.actor_uri,
            "object": {
                "type": kind,
                "id": "https://remote.test/nothing/1",
                "actor": remote_identity.actor_uri,
                "object": "https://remote.test/e/1",
            },
        }
        assert _receive(message) == "processed"
    leave = {
        "type": "Leave",
        "id": "https://remote.test/leave/9",
        "actor": remote_identity.actor_uri,
        "object": "https://remote.test/e/1",
    }
    assert _receive(leave) == "processed"


# --- outbound, from a member here ---


@pytest.mark.django_db
def test_join_dialect_shapes(identity, remote_identity, config_system):
    post = _remote_event(remote_identity, joinMode="free")
    row = _set(identity, post, "going")
    assert row.state == "fanned_out"
    [join] = _sent(row)
    assert join["type"] == "Join"
    assert join["actor"] == identity.actor_uri
    assert join["object"] == post.object_uri
    assert join["to"] == [remote_identity.actor_uri]
    assert "cc" not in join
    assert join["id"].startswith(identity.actor_uri + "#rsvp/")
    assert row.object_uri == join["id"]
    assert "approval" not in row.metadata
    # maybe stays here, and takes back the Join
    row = _set(identity, post, "maybe")
    leave = _sent(row)[-1]
    assert leave["type"] == "Leave"
    assert leave["object"] == post.object_uri
    assert leave["to"] == [remote_identity.actor_uri]
    assert len(_sent(row)) == 2
    row = _set(identity, post, "declined")
    assert len(_sent(row)) == 2
    row = _set(identity, post, "going")
    assert [d["type"] for d in _sent(row)] == ["Join", "Leave", "Join"]
    assert _sent(row)[2]["id"] != join["id"]
    row = _set(identity, post, None)
    assert row.state == "undone_fanned_out"
    assert [d["type"] for d in _sent(row)] == ["Join", "Leave", "Join", "Leave"]


@pytest.mark.django_db
def test_accept_dialect_shapes(identity, remote_identity, config_system):
    post = _remote_event(remote_identity)
    row = _set(identity, post, "going")
    [accept] = _sent(row)
    assert accept["type"] == "Accept"
    assert accept["object"] == post.object_uri
    assert accept["to"] == [remote_identity.actor_uri]
    row = _set(identity, post, "maybe")
    undo, tentative = _sent(row)[1:]
    assert undo["type"] == "Undo"
    assert undo["object"] == accept
    assert tentative["type"] == "TentativeAccept"
    row = _set(identity, post, "declined")
    assert [d["type"] for d in _sent(row)[3:]] == ["Undo", "Reject"]
    row = _set(identity, post, None)
    last = _sent(row)[-1]
    assert last["type"] == "Undo"
    assert last["object"]["type"] == "Reject"
    assert "sent" not in row.metadata


@pytest.mark.django_db
@pytest.mark.parametrize("mode", ["external", "none", "something"])
def test_nothing_sent_to_an_event_that_takes_no_answer(
    identity, remote_identity, config_system, mode
):
    post = _remote_event(
        remote_identity,
        joinMode=mode,
        externalParticipationUrl="https://remote.test/tickets",
    )
    row = _set(identity, post, "going")
    assert row.state == "fanned_out"
    assert _sent(row) == []


@pytest.mark.django_db
def test_nothing_sent_for_a_local_event(identity, other_identity, config_system):
    post = _local_event(identity)
    row = _set(other_identity, post, "going")
    assert row.state == "fanned_out"
    assert _sent(row) == []
    assert _run(_set(other_identity, post, None)).state == "undone_fanned_out"
    assert _sent(row) == []


@pytest.mark.django_db
def test_outbound_terms_are_activitystreams(identity, remote_identity, config_system):
    post = _remote_event(remote_identity)
    row = _set(identity, post, "going")
    row = _set(identity, post, "maybe")
    join_post = _remote_event(remote_identity, 2, joinMode="restricted")
    join_row = _set(identity, join_post, "going")
    join_row = _set(identity, join_post, None)
    joiner = Identity.objects.create(
        actor_uri="https://remote.test/joiner/",
        inbox_uri="https://remote.test/joiner/inbox/",
        domain=Domain.objects.get(domain="remote.test"),
        local=False,
    )
    local = _local_event(identity)
    _answer(joiner, local, "Join", local.object_uri, 9)
    _run(_live(local, joiner))
    documents = _sent(row) + _sent(join_row) + _sent(_live(local, joiner))
    assert {d["type"] for d in documents} == {
        "Accept",
        "Undo",
        "TentativeAccept",
        "Join",
        "Leave",
    }
    for document in documents:
        wire = canonicalise(copy.deepcopy(document))
        expanded = json.dumps(jsonld.expand(copy.deepcopy(wire)))
        assert "_:" not in expanded
        assert set(wire) - {"@context"} <= {
            "type",
            "id",
            "actor",
            "object",
            "to",
            "published",
        }


@pytest.mark.django_db
def test_answers_go_out_in_order(identity, remote_identity, config_system):
    post = _remote_event(remote_identity)
    row = _set(identity, post, "going")
    row = _set(identity, post, "maybe")
    first, undo, tentative = FanOut.objects.filter(
        subject_post_interaction=row
    ).order_by("pk")
    # the new answer waits for the Undo before it
    with pytest.raises(TryAgainLater):
        FanOutStates.handle_new(tentative)
    FanOut.objects.filter(pk__in=[first.pk, undo.pk]).update(state="sent")
    tentative = FanOut.objects.get(pk=tentative.pk)
    with pytest.MonkeyPatch.context() as mp:
        sent: list = []
        mp.setattr(
            FanOutStates,
            "_deliver",
            classmethod(lambda cls, sender, instance, body: sent.append(body)),
        )
        assert FanOutStates.handle_new(tentative) == FanOutStates.sent
    assert sent[0]["type"] == "TentativeAccept"


@pytest.mark.django_db
def test_join_waits_for_the_organizer(identity, remote_identity, config_system):
    post = _remote_event(remote_identity, joinMode="restricted")
    row = _set(identity, post, "going")
    assert row.metadata["approval"] == RSVP_PENDING
    join_id = row.object_uri
    # only the organizer answers it
    stranger = {
        "type": "Accept",
        "id": "https://remote2.test/accept/1",
        "actor": "https://remote2.test/test-actor/",
        "object": {"type": "Join", "id": join_id},
    }
    assert _receive(stranger) == "errored"
    assert PostInteraction.objects.get(pk=row.pk).metadata["approval"] == RSVP_PENDING
    accept = {
        "type": "Accept",
        "id": "https://remote.test/accept/1",
        "actor": remote_identity.actor_uri,
        "object": {
            "type": "Join",
            "id": join_id,
            "actor": identity.actor_uri,
            "object": post.object_uri,
        },
    }
    assert _receive(accept) == "processed"
    assert PostInteraction.objects.get(pk=row.pk).metadata["approval"] == RSVP_ACCEPTED
    reject = dict(accept, type="Reject", id="https://remote.test/reject/1")
    assert _receive(reject) == "processed"
    assert PostInteraction.objects.get(pk=row.pk).metadata["approval"] == "rejected"
    # the Join as a bare id, as Mobilizon also reads it
    accept_ref = dict(accept, id="https://remote.test/accept/2", object=join_id)
    assert _receive(accept_ref) == "processed"
    assert PostInteraction.objects.get(pk=row.pk).metadata["approval"] == RSVP_ACCEPTED
    # once taken back, the Join keeps no approval
    row = _set(identity, post, None)
    assert "approval" not in row.metadata
    assert _receive(dict(accept, id="https://remote.test/accept/3")) == "processed"
    assert "approval" not in PostInteraction.objects.get(pk=row.pk).metadata


@pytest.mark.django_db
def test_free_event_needs_no_approval(identity, remote_identity, config_system):
    post = _remote_event(remote_identity, joinMode="free")
    row = _set(identity, post, "going")
    assert "approval" not in row.metadata


# --- what an rsvp leaves alone, and what reaches attendees ---


@pytest.mark.django_db
def test_update_reaches_attendees_going_or_maybe(
    identity, remote_identity, remote_identity2, config_system
):
    post = _local_event(identity)
    Identity.objects.filter(pk=remote_identity2.pk).update(
        inbox_uri="https://remote2.test/inbox/", state="updated"
    )
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    _receive(
        {
            "type": "Reject",
            "id": "https://remote2.test/answers/1",
            "actor": remote_identity2.actor_uri,
            "object": post.object_uri,
        }
    )
    targets = set(post.get_targets())
    assert remote_identity in targets
    assert remote_identity2 not in targets
    # the edit of the event goes to the attendee
    post.transition_perform("edited")
    PostStates.handle_edited(Post.objects.get(pk=post.pk))
    assert FanOut.objects.filter(
        subject_post=post, type=FanOut.Types.post_edited, identity=remote_identity
    ).exists()
    # an answer taken back stops the updates
    _answer(remote_identity, post, "Leave", post.object_uri, 2)
    assert remote_identity not in set(post.get_targets())


@pytest.mark.django_db
def test_delete_reaches_attendees_after_neodb_undoes_answers(
    identity, remote_identity, config_system
):
    post = _local_event(identity)
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    # NeoDB deletes a post and takes back its interactions at once
    Post.objects.filter(pk=post.pk).update(state="deleted")
    PostInteraction.objects.filter(post=post).update(state="undone")
    post = Post.objects.get(pk=post.pk)
    assert remote_identity in set(post.get_targets())
    for row in _rows(post):
        assert _run(row).state == "undone_fanned_out"
    assert not FanOut.objects.filter(subject_post_interaction__post=post).exists()


@pytest.mark.django_db
def test_state_handlers_never_raise(
    identity, other_identity, remote_identity, config_system
):
    local = _local_event(identity)
    remote = _remote_event(remote_identity)
    broken = _remote_event(remote_identity, 2)
    Post.objects.filter(pk=broken.pk).update(type_data=None)
    gone = _remote_event(remote_identity, 3)
    for post in (local, remote, broken, gone):
        for who in (other_identity, remote_identity):
            for value in ("going", "maybe", "declined", "nonsense", None):
                row = PostInteraction.objects.create(
                    type=RSVP, identity=who, post=post, value=value
                )
                if post is gone:
                    Post.objects.filter(pk=gone.pk).update(state="deleted")
                assert _run(row).state == "fanned_out"
                row.transition_perform(PostInteractionStates.undone)
                assert _run(row).state == "undone_fanned_out"
                row.delete()


@pytest.mark.django_db
def test_deleted_member_sends_nothing(identity, remote_identity, config_system):
    post = _remote_event(remote_identity)
    row = _set(identity, post, "going")
    Identity.objects.filter(pk=identity.pk).update(deleted=timezone.now())
    row.transition_perform(PostInteractionStates.undone)
    assert _run(row).state == "undone_fanned_out"
    assert len(_sent(row)) == 1


@pytest.mark.django_db
def test_remote_event_delete_removes_answers_silently(
    identity, remote_identity, config_system
):
    post = _remote_event(remote_identity)
    row = _set(identity, post, "going")
    FanOut.objects.all().delete()
    message = {
        "type": "Delete",
        "id": "https://remote.test/delete/1",
        "actor": remote_identity.actor_uri,
        "object": post.object_uri,
    }
    assert _receive(message) == "processed"
    assert not PostInteraction.objects.filter(pk=row.pk).exists()
    assert not FanOut.objects.exists()


@pytest.mark.django_db
def test_rsvp_is_not_a_like(identity, remote_identity, config_system):
    post = _local_event(identity)
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    post.calculate_stats()
    assert post.stats["likes"] == 0
    assert post.stats["boosts"] == 0
    interactions = PostInteraction.get_post_interactions([post], remote_identity)
    assert interactions == {}
    status = post.to_mastodon_json(interactions=interactions, identity=remote_identity)
    assert not status.get("favourited")
    assert not status.get("reblogged")
    assert status["favourites_count"] == 0
    assert status["reblogs_count"] == 0


@pytest.mark.django_db
def test_nothing_sent_without_an_event_object(identity, remote_identity, config_system):
    post = _remote_event(remote_identity)
    Post.objects.filter(pk=post.pk).update(type_data=None)
    row = _set(identity, Post.objects.get(pk=post.pk), "going")
    assert row.state == "fanned_out"
    assert _sent(row) == []


@pytest.mark.parametrize(
    "obj,dialect",
    [
        ({"type": "Event"}, "accept"),
        ({"type": "Event", "joinMode": "free"}, "join"),
        ({"type": "Event", "joinMode": "Restricted"}, "join"),
        ({"type": "Event", "joinMode": ["invite"]}, "join"),
        (
            {
                "type": "Event",
                "joinMode": {"@value": "free", "@type": "mz:joinModeType"},
            },
            "join",
        ),
        ({"type": "Event", "https://w3id.org/fep/8a8e/joinMode": "free"}, "join"),
        ({"type": "Event", "https://mobilizon.org/ns#joinMode": "external"}, None),
        ({"type": "Event", "joinMode": "https://w3id.org/fep/8a8e/free"}, "join"),
        ({"type": "Event", "joinMode": "external"}, None),
        ({"type": "Event", "joinMode": "none"}, None),
        ({"type": "Event", "joinMode": "open"}, None),
        ({"type": "Event", "joinMode": 3}, None),
        ({}, None),
    ],
)
def test_join_mode_forms(obj, dialect):
    assert rsvp_dialect(obj) == dialect


# --- order, repeats and races ---


def _locks(fn: Callable[[], object]) -> list[str]:
    """The tables of posts and answers whose rows fn locks, in order."""
    with CaptureQueriesContext(connection) as ctx:
        fn()
    tables = []
    for query in ctx.captured_queries:
        sql = query["sql"]
        if sql.startswith("UPDATE") or "FOR UPDATE" in sql or "FOR NO KEY" in sql:
            match = re.search(r'(?:FROM|UPDATE) "(\w+)"', sql)
            if match and match.group(1) in (
                "activities_post",
                "activities_postinteraction",
            ):
                tables.append(match.group(1))
    return tables


@pytest.mark.django_db
def test_post_is_locked_before_the_answer(identity, remote_identity, config_system):
    post = _local_event(identity)
    join = {
        "type": "Join",
        "id": "https://remote.test/answers/1",
        "actor": remote_identity.actor_uri,
        "object": post.object_uri,
    }
    assert _locks(lambda: _receive(join))[0] == "activities_post"
    row = _live(post, remote_identity)
    assert _locks(lambda: _run(row))[:2] == [
        "activities_post",
        "activities_postinteraction",
    ]
    leave = dict(join, type="Leave", id="https://remote.test/answers/2")
    assert _locks(lambda: _receive(leave))[:2] == [
        "activities_post",
        "activities_postinteraction",
    ]
    remote = _remote_event(remote_identity, joinMode="restricted")
    mine = _set(identity, remote, "going")
    accept = {
        "type": "Accept",
        "id": "https://remote.test/accept/1",
        "actor": remote_identity.actor_uri,
        "object": {"type": "Join", "id": mine.object_uri},
    }
    assert _locks(lambda: _receive(accept))[:2] == [
        "activities_post",
        "activities_postinteraction",
    ]


@pytest.mark.django_db
def test_leave_and_undo_from_a_second_uri(
    identity, remote_identity, remote_identity2, config_system
):
    post = _local_event(identity)
    # remote_identity2 turned out to be a second URI of remote_identity
    Identity.objects.filter(pk=remote_identity2.pk).update(canonical=remote_identity)
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    leave = {
        "type": "Leave",
        "id": "https://remote2.test/leave/1",
        "actor": remote_identity2.actor_uri,
        "object": post.object_uri,
    }
    assert _receive(leave) == "processed"
    assert _live(post, remote_identity) is None
    _answer(remote_identity, post, "Accept", post.object_uri, 2)
    undo = {
        "type": "Undo",
        "id": "https://remote2.test/undo/1",
        "actor": remote_identity2.actor_uri,
        "object": {
            "type": "Accept",
            "id": "https://remote.test/answers/2",
            "actor": remote_identity2.actor_uri,
            "object": post.object_uri,
        },
    }
    assert _receive(undo) == "processed"
    assert _live(post, remote_identity) is None


@pytest.mark.django_db
def test_late_reply_to_a_replaced_join(identity, remote_identity, config_system):
    post = _remote_event(remote_identity, joinMode="restricted")
    first = _set(identity, post, "going").object_uri
    _set(identity, post, None)
    row = _set(identity, post, "going")
    assert row.object_uri != first
    assert row.metadata["approval"] == RSVP_PENDING
    for n, kind in enumerate(("Accept", "Reject")):
        late = {
            "type": kind,
            "id": f"https://remote.test/replies/{n}",
            "actor": remote_identity.actor_uri,
            "object": {
                "type": "Join",
                "id": first,
                "actor": identity.actor_uri,
                "object": post.object_uri,
            },
        }
        assert _receive(late) == "processed"
        assert (
            PostInteraction.objects.get(pk=row.pk).metadata["approval"] == RSVP_PENDING
        )


@pytest.mark.django_db
def test_repeated_and_late_answers(identity, remote_identity, config_system):
    post = _local_event(identity)

    def answer(kind: str, n: int, published: str) -> str:
        return _receive(
            {
                "type": kind,
                "id": f"https://remote.test/answers/{n}",
                "actor": remote_identity.actor_uri,
                "object": post.object_uri,
                "published": published,
            }
        )

    assert answer("Accept", 1, "2026-12-01T10:00:00Z") == "processed"
    # 13:00 at UTC+02:00 is after 10:00 UTC
    assert answer("Accept", 2, "2026-12-01T13:00:00+02:00") == "processed"
    row = _live(post, remote_identity)
    assert row.value == "going"
    assert row.object_uri == "https://remote.test/answers/2"
    assert answer("TentativeAccept", 3, "2026-12-01T12:00:00Z") == "processed"
    # a copy of an answer older than the one kept changes nothing
    assert answer("Reject", 4, "2026-12-01T09:00:00Z") == "processed"
    row = _live(post, remote_identity)
    assert row.value == "maybe"
    assert row.object_uri == "https://remote.test/answers/3"
    assert _rows(post).count() == 1


@pytest.mark.django_db
def test_answer_taken_back_stays_until_delivered(
    identity, remote_identity, config_system
):
    post = _remote_event(remote_identity, joinMode="free")
    _set(identity, post, "going")
    row = _set(identity, post, None)
    assert row.state == "undone_fanned_out"
    like = PostInteraction.objects.create(
        type=PostInteraction.Types.like, identity=identity, post=post
    )
    like.transition_perform(PostInteractionStates.undone_fanned_out)
    PostInteraction.objects.filter(pk__in=[row.pk, like.pk]).update(
        state_changed=timezone.now() - datetime.timedelta(days=2),
        state_next_attempt=None,
    )
    PostInteraction.transition_delete_due()
    # the Leave is still being tried: the row and its fan-outs stay
    assert PostInteraction.objects.filter(pk=row.pk).exists()
    assert not PostInteraction.objects.filter(pk=like.pk).exists()
    FanOut.objects.filter(subject_post_interaction=row).update(state="failed")
    PostInteraction.transition_delete_due()
    assert not PostInteraction.objects.filter(pk=row.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("named", ["string", "list", "map"])
def test_join_answered_by_the_organizer_of_a_group_event(
    identity, remote_identity, remote_identity2, config_system, named
):
    organizer = remote_identity2.actor_uri
    value = {
        "string": organizer,
        "list": ["https://remote.test/someone/", organizer],
        "map": {"type": "Person", "id": organizer},
    }[named]
    post = _remote_event(remote_identity, joinMode="restricted", organizer=value)
    row = _set(identity, post, "going")
    accept = {
        "type": "Accept",
        "id": "https://remote2.test/accept/1",
        "actor": organizer,
        "object": {
            "type": "Join",
            "id": row.object_uri,
            "actor": identity.actor_uri,
            "object": post.object_uri,
        },
    }
    assert _receive(accept) == "processed"
    assert PostInteraction.objects.get(pk=row.pk).metadata["approval"] == RSVP_ACCEPTED


@pytest.mark.django_db
def test_join_not_answered_by_one_only_listed_with_the_author(
    identity, remote_identity, remote_identity2, config_system
):
    obj = {
        "id": "https://remote.test/events/1",
        "type": "Event",
        "attributedTo": [remote_identity.actor_uri, remote_identity2.actor_uri],
        "name": "Concert",
        "content": "<p>Music</p>",
        "published": "2026-01-01T00:00:00Z",
        "startTime": _soon(),
        "joinMode": "restricted",
    }
    create = {
        "type": "Create",
        "id": "https://remote.test/events/1/activity",
        "actor": remote_identity.actor_uri,
        "object": obj,
    }
    assert _receive(create) == "processed"
    post = Post.objects.get(object_uri=obj["id"])
    # takahe keeps the signer alone as attributedTo
    assert post.type_data["object"]["attributedTo"] == remote_identity.actor_uri
    row = _set(identity, post, "going")
    accept = {
        "type": "Accept",
        "id": "https://remote2.test/accept/1",
        "actor": remote_identity2.actor_uri,
        "object": {"type": "Join", "id": row.object_uri},
    }
    assert _receive(accept) == "errored"
    assert PostInteraction.objects.get(pk=row.pk).metadata["approval"] == RSVP_PENDING


@pytest.mark.django_db
def test_post_or_answer_gone_before_the_lock(
    identity, remote_identity, config_system, monkeypatch
):
    post = _local_event(identity)
    stale = Post.objects.get(pk=post.pk)
    Post.objects.filter(pk=post.pk).delete()
    monkeypatch.setattr(PostInteraction, "local_event", staticmethod(lambda uri: stale))
    assert _answer(remote_identity, stale, "Join", stale.object_uri) == "processed"
    assert not PostInteraction.objects.filter(type=RSVP).exists()
    monkeypatch.undo()

    remote = _remote_event(remote_identity, joinMode="restricted")
    row = _set(identity, remote, "going")
    check = PostInteraction.is_organizer

    def deleted_meanwhile(self: PostInteraction, actor_uri: str | None) -> bool:
        PostInteraction.objects.filter(pk=self.pk).delete()
        return check(self, actor_uri)

    monkeypatch.setattr(PostInteraction, "is_organizer", deleted_meanwhile)
    accept = {
        "type": "Accept",
        "id": "https://remote.test/accept/1",
        "actor": remote_identity.actor_uri,
        "object": {"type": "Join", "id": row.object_uri},
    }
    assert _receive(accept) == "processed"


# --- times, order and kinds of posts ---


def _activity(remote: Identity, kind: str, n: int, obj, published=None) -> dict:
    data = {
        "type": kind,
        "id": f"https://remote.test/activities/{n}",
        "actor": remote.actor_uri,
        "object": obj,
    }
    if published is not None:
        data["published"] = published
    return data


@pytest.mark.django_db
def test_published_times_that_do_not_compute(identity, remote_identity, config_system):
    post = _local_event(identity)
    for n, published in enumerate(
        ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", "yesterday", 7]
    ):
        answer = _activity(remote_identity, "Accept", n, post.object_uri, published)
        assert _receive(answer) == "processed"
        row = _live(post, remote_identity)
        assert row is not None
        assert "published" not in row.metadata
    # a time to come counts as now, so it does not sort the peer first
    soon = (timezone.now() + datetime.timedelta(days=30)).isoformat()
    assert _receive(_activity(remote_identity, "Join", 9, post.object_uri, soon))
    row = _live(post, remote_identity)
    assert row.published <= timezone.now()


@pytest.mark.django_db
def test_leave_in_order_of_publication(identity, remote_identity, config_system):
    post = _local_event(identity)
    uri = post.object_uri
    _receive(_activity(remote_identity, "Join", 1, uri, "2026-12-01T10:00:00Z"))
    _receive(_activity(remote_identity, "Leave", 2, uri, "2026-12-01T11:00:00Z"))
    assert _live(post, remote_identity) is None
    _receive(_activity(remote_identity, "Join", 3, uri, "2026-12-01T12:00:00Z"))
    assert _live(post, remote_identity) is not None
    # a late copy of the Leave does not take back the newer Join
    _receive(_activity(remote_identity, "Leave", 4, uri, "2026-12-01T11:00:00Z"))
    assert _live(post, remote_identity).object_uri.endswith("/activities/3")
    _receive(_activity(remote_identity, "Leave", 5, uri, "2026-12-01T13:00:00Z"))
    assert _live(post, remote_identity) is None
    # a Join that arrives after the Leave that followed it does not count
    _receive(_activity(remote_identity, "Join", 6, uri, "2026-12-01T12:30:00Z"))
    assert _live(post, remote_identity) is None
    # a Leave before any Join, and then that Join
    other = _local_event(identity)
    ouri = other.object_uri
    _receive(_activity(remote_identity, "Leave", 8, ouri, "2026-12-01T11:00:00Z"))
    _receive(_activity(remote_identity, "Join", 7, ouri, "2026-12-01T10:00:00Z"))
    assert _live(other, remote_identity) is None
    # Leave t4 comes before Leave t2: the Join t3 after them stays out
    third = _local_event(identity)
    turi = third.object_uri
    _receive(_activity(remote_identity, "Join", 11, turi, "2026-12-01T01:00:00Z"))
    _receive(_activity(remote_identity, "Leave", 12, turi, "2026-12-01T04:00:00Z"))
    _receive(_activity(remote_identity, "Leave", 13, turi, "2026-12-01T02:00:00Z"))
    _receive(_activity(remote_identity, "Join", 14, turi, "2026-12-01T03:00:00Z"))
    assert _live(third, remote_identity) is None
    # without a published time, as today: applied
    _receive(_activity(remote_identity, "Join", 9, ouri))
    assert _live(other, remote_identity) is not None
    _receive(_activity(remote_identity, "Leave", 10, ouri))
    assert _live(other, remote_identity) is None


@pytest.mark.django_db
def test_one_accept_queued_at_a_time(identity, remote_identity, config_system):
    post = _local_event(identity)
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    row = _run(_live(post, remote_identity))
    assert len(_sent(row)) == 1
    _answer(remote_identity, post, "Join", post.object_uri, 2)
    row = _run(_live(post, remote_identity))
    assert row.object_uri == "https://remote.test/answers/2"
    # the Accept still waiting is sent for the Join that stands now
    [accept] = _sent(row)
    assert accept["object"]["id"] == "https://remote.test/answers/2"
    assert accept == row.to_rsvp_accept_ap()


@pytest.mark.django_db
def test_leave_cancels_a_queued_accept(identity, remote_identity, config_system):
    post = _local_event(identity)
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    row = _run(_live(post, remote_identity))
    [fan_out] = FanOut.objects.filter(subject_post_interaction=row)
    assert fan_out.state == "new"
    _answer(remote_identity, post, "Leave", post.object_uri, 2)
    fan_out.refresh_from_db()
    assert fan_out.state == "skipped"


@pytest.mark.django_db
def test_answers_belong_to_events_only(
    identity, other_identity, remote_identity, config_system
):
    # an Article keeps its object in type_data as an Event does
    article = _remote_event(remote_identity, joinMode="free")
    Post.objects.filter(pk=article.pk).update(type=Post.Types.article)
    article = Post.objects.get(pk=article.pk)
    row = _set(identity, article, "going")
    assert row.state == "fanned_out"
    assert _sent(row) == []
    assert row.rsvp_event == {}
    local = _local_event(other_identity)
    Post.objects.filter(pk=local.pk).update(type=Post.Types.article)
    assert _answer(remote_identity, local, "Join", local.object_uri) == "processed"
    assert not _rows(local).exists()
    # a row there from before sends no Accept
    peer = PostInteraction.objects.create(
        type=RSVP,
        identity=remote_identity,
        post=local,
        value="going",
        metadata={"dialect": "join"},
    )
    assert _sent(_run(peer)) == []
    # and a queued delivery is skipped
    fan_out = FanOut.objects.create(
        type=FanOut.Types.interaction,
        identity=remote_identity,
        subject_post=local,
        subject_post_interaction=peer,
        subject_document={"type": "Accept", "id": "x"},
    )
    fan_out = FanOut.objects.get(pk=fan_out.pk)
    assert FanOutStates.handle_new(fan_out) == FanOutStates.skipped


@pytest.mark.django_db
def test_undo_of_a_like_leaves_an_answer(identity, remote_identity, config_system):
    post = _local_event(identity)
    _answer(remote_identity, post, "Join", post.object_uri, 1)
    undo = {
        "type": "Undo",
        "id": "https://remote.test/undo/1",
        "actor": remote_identity.actor_uri,
        "object": {
            "type": "Like",
            "id": "https://remote.test/answers/1",
            "actor": remote_identity.actor_uri,
            "object": post.object_uri,
        },
    }
    assert _receive(undo) == "processed"
    assert _live(post, remote_identity) is not None
    assert _receive(dict(undo, object=dict(undo["object"], type="Announce")))
    assert _live(post, remote_identity) is not None


@pytest.mark.django_db
def test_stator_keeps_a_change_made_meanwhile(
    identity, remote_identity, config_system, monkeypatch
):
    post = _remote_event(remote_identity, joinMode="free")
    row = _set(identity, post, "going")
    row.value = "maybe"
    row.save()
    row.transition_perform(PostInteractionStates.new)
    handle = PostInteractionStates.handle_rsvp

    def changed_meanwhile(instance: PostInteraction) -> None:
        handle(instance)
        # NeoDB sets the answer again once the lock is released
        again = PostInteraction.objects.get(pk=instance.pk)
        again.value = "going"
        again.save()
        again.transition_perform(PostInteractionStates.new)

    monkeypatch.setattr(PostInteractionStates, "handle_rsvp", changed_meanwhile)
    PostInteraction.objects.get(pk=row.pk).transition_attempt()
    row = PostInteraction.objects.get(pk=row.pk)
    assert row.state == "new"
    assert row.state_next_attempt is None


@pytest.mark.django_db
def test_member_answer_on_a_replaced_post_sends_nothing(
    identity, other_identity, config_system
):
    # NeoDB replaces the post of an event whose visibility changed: it marks
    # the old one deleted and its answers undone, and gives the answers of
    # members here again on the new post
    post = _local_event(identity)
    row = _set(other_identity, post, "going")
    Post.objects.filter(pk=post.pk).update(state="deleted")
    PostInteraction.objects.filter(pk=row.pk).update(state="undone")
    assert _run(row).state == "undone_fanned_out"
    assert _sent(row) == []


@pytest.mark.django_db
def test_undo_before_its_answer(identity, remote_identity, config_system):
    post = _local_event(identity)
    accept = _activity(
        remote_identity, "Accept", 1, post.object_uri, "2026-12-01T10:00:00Z"
    )
    undo = _activity(remote_identity, "Undo", 2, accept, "2026-12-01T11:00:00Z")
    assert _receive(undo) == "processed"
    assert _receive(accept) == "processed"
    assert _live(post, remote_identity) is None
    # a newer answer counts again
    later = _activity(
        remote_identity, "TentativeAccept", 3, post.object_uri, "2026-12-01T12:00:00Z"
    )
    assert _receive(later) == "processed"
    assert _live(post, remote_identity).value == "maybe"
