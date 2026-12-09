"""Remote Events: handed to NeoDB, deleted when embedded in a Delete, kept from
the prune until they are over."""

import copy
import datetime

import pytest
from django.core.management import call_command
from django.utils import timezone

from activities.models import Post, PostStates
from core.exceptions import ActivityPubError
from users.models import Identity, InboxMessage
from users.models.inbox_message import InboxMessageStates


def _capture_neodb_jobs(monkeypatch) -> list:
    enqueued: list = []
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: enqueued.append(a)})(),
    )
    return enqueued


def _object(identity: Identity, typ: str = "Event", n: int = 1, **extra) -> dict:
    return {
        "id": f"https://remote.test/events/{n}",
        "type": typ,
        "attributedTo": identity.actor_uri,
        "name": "Book club",
        "content": "<p>Bring the book</p>",
        "published": "2026-01-01T00:00:00Z",
        "startTime": "2026-12-12T19:00:00-05:00",
        **extra,
    }


def _old_post(identity: Identity, n: int, **extra) -> Post:
    post = Post.by_ap(_object(identity, n=n, **extra), create=True)
    Post.objects.filter(pk=post.pk).update(
        created=timezone.now() - datetime.timedelta(days=400),
        state=str(PostStates.fanned_out),
        visibility=Post.Visibilities.public,
    )
    return Post.objects.get(pk=post.pk)


@pytest.mark.django_db
def test_remote_event_is_handed_to_neodb(remote_identity: Identity, monkeypatch):
    enqueued = _capture_neodb_jobs(monkeypatch)
    post = Post.by_ap(_object(remote_identity), create=True)
    assert post.type == Post.Types.event
    assert [job[:2] for job in enqueued] == [
        ("takahe.ap_handlers.post_fetched", post.pk)
    ]


@pytest.mark.django_db
@pytest.mark.parametrize("typ", ["Event", "Article"])
def test_delete_with_embedded_object(remote_identity: Identity, monkeypatch, typ):
    enqueued = _capture_neodb_jobs(monkeypatch)
    obj = _object(remote_identity, typ)
    post = Post.by_ap(obj, create=True)
    enqueued.clear()
    # Mobilizon and Gancio send the deleted object, not only its id
    other = InboxMessage(
        message={
            "type": "Delete",
            "actor": "https://remote.test/someone-else/",
            "object": obj,
        }
    )
    InboxMessageStates.handle_received(other)
    assert Post.objects.filter(pk=post.pk).exists()
    msg = InboxMessage(
        message={"type": "Delete", "actor": remote_identity.actor_uri, "object": obj}
    )
    assert InboxMessageStates.handle_received(msg) == InboxMessageStates.processed
    assert not Post.objects.filter(pk=post.pk).exists()
    assert [job[:2] for job in enqueued] == [
        ("takahe.ap_handlers.post_deleted", post.pk)
    ]


@pytest.mark.django_db
def test_delete_of_an_unknown_type_is_errored(remote_identity: Identity):
    msg = InboxMessage(
        message={
            "type": "Delete",
            "actor": remote_identity.actor_uri,
            "object": {"id": "https://remote.test/x/1", "type": "Thing"},
        }
    )
    assert InboxMessageStates.handle_received(msg) == InboxMessageStates.errored


@pytest.mark.django_db
def test_prune_command_keeps_an_event_until_it_is_over(
    remote_identity: Identity, monkeypatch
):
    enqueued = _capture_neodb_jobs(monkeypatch)
    soon = timezone.now() + datetime.timedelta(days=3)
    # the oldest posts are events to come: a batch of one still prunes
    upcoming = [
        _old_post(remote_identity, n, startTime=soon.isoformat()) for n in (1, 2)
    ]
    over = _old_post(
        remote_identity,
        3,
        startTime="2020-01-01T10:00:00Z",
        endTime="2020-01-01T12:00:00Z",
    )
    # an end far ahead counts at most 31 days after the start
    endless = _old_post(
        remote_identity,
        4,
        startTime="2020-01-01T10:00:00Z",
        endTime="9000-01-01T00:00:00Z",
    )
    ages = ((upcoming[0], 360), (upcoming[1], 355), (over, 300), (endless, 200))
    for post, days in ages:
        Post.objects.filter(pk=post.pk).update(
            created=timezone.now() - datetime.timedelta(days=days)
        )
    enqueued.clear()
    with pytest.raises(SystemExit):
        call_command("pruneposts", number=1)
    assert not Post.objects.filter(pk=over.pk).exists()
    with pytest.raises(SystemExit):
        call_command("pruneposts", number=1)
    assert set(Post.objects.values_list("pk", flat=True)) == {p.pk for p in upcoming}
    assert [job[:2] for job in enqueued] == [
        ("takahe.ap_handlers.post_deleted", over.pk),
        ("takahe.ap_handlers.post_deleted", endless.pk),
    ]


def test_is_over_event():
    now = datetime.datetime(2026, 6, 1, 12, tzinfo=datetime.UTC)
    created = datetime.datetime(2026, 5, 1, tzinfo=datetime.UTC)

    def over(**obj) -> bool:
        post = Post(type=Post.Types.event, type_data={"object": obj})
        post.created = created
        return post.is_over_event(now)

    assert not over(startTime="2026-06-02T00:00:00Z")
    assert over(startTime="2026-05-31T00:00:00Z")
    # without an end, at the end of its start day in its zone, or in UTC
    assert not over(startTime="2026-06-01T01:00:00Z")
    assert not over(startTime="2026-06-01T02:00:00-05:00")
    assert over(startTime="2026-05-31T20:00:00Z")
    assert not over(startTime="2026-05-31T20:00:00Z", timezone="Asia/Tokyo")
    assert not over(
        startTime="2026-05-31T00:00:00Z", endTime="2026-06-01T13:00:00+00:00"
    )
    # an end that cannot be read, or not after the start, is none
    assert over(startTime="2026-05-31T00:00:00Z", endTime="soon")
    assert over(startTime="2026-05-31T00:00:00Z", endTime="2026-05-30T00:00:00Z")
    # the first of a list
    assert not over(startTime=["2026-06-02T00:00:00Z"])
    # at most 31 days after the start
    assert over(startTime="2026-04-30T00:00:00Z", endTime="2026-12-01T00:00:00Z")
    # no usable start: a year after the post was made
    assert not over(startTime="next week")
    post = Post(type=Post.Types.event, type_data={"object": {}})
    post.created = created - datetime.timedelta(days=366)
    assert post.is_over_event(now)
    # a start more than a year after the post is not usable either
    post.type_data = {"object": {"startTime": "2030-01-01T00:00:00Z"}}
    assert post.is_over_event(now)
    assert Post(type=Post.Types.note).is_over_event(now)


def _invite(actor: str, obj: dict, n: int = 1) -> InboxMessage:
    return InboxMessage(
        message={
            "type": "Invite",
            "id": f"https://remote.test/invites/{n}",
            "actor": actor,
            "object": copy.deepcopy(obj),
        }
    )


@pytest.mark.django_db
def test_invite_of_an_own_event_is_a_create(
    config_system, remote_identity: Identity, client, monkeypatch
):
    _capture_neodb_jobs(monkeypatch)
    # Hubzilla and Friendica publish an event as an Invite of it
    obj = _object(
        remote_identity, to="as:Public", location={"type": "Place", "name": "Hall"}
    )
    for n in (1, 2):
        msg = _invite(remote_identity.actor_uri, obj, n)
        assert InboxMessageStates.handle_received(msg) == InboxMessageStates.processed
    [post] = Post.objects.filter(object_uri=obj["id"])
    assert post.type == Post.Types.event
    response = client.get(f"/@{remote_identity.handle}/posts/{post.pk}/")
    assert response.status_code == 200
    assert 'class="converted-object-details"' in response.content.decode()
    updated = dict(obj, name="Book club, moved", updated="2026-02-01T00:00:00Z")
    msg = InboxMessage(
        message={
            "type": "Update",
            "id": "https://remote.test/updates/1",
            "actor": remote_identity.actor_uri,
            "object": updated,
        }
    )
    assert InboxMessageStates.handle_received(msg) == InboxMessageStates.processed
    post.refresh_from_db()
    assert post.type_data["object"]["name"] == "Book club, moved"
    msg = InboxMessage(
        message={
            "type": "Delete",
            "id": "https://remote.test/deletes/1",
            "actor": remote_identity.actor_uri,
            "object": obj["id"],
        }
    )
    assert InboxMessageStates.handle_received(msg) == InboxMessageStates.processed
    assert not Post.objects.filter(pk=post.pk).exists()


@pytest.mark.django_db
def test_invite_from_another_actor_is_refused(
    remote_identity: Identity, remote_identity2: Identity, monkeypatch
):
    _capture_neodb_jobs(monkeypatch)
    obj = _object(remote_identity)
    msg = _invite(remote_identity2.actor_uri, obj)
    with pytest.raises(ActivityPubError):
        Post.handle_create_ap(copy.deepcopy(msg.message))
    assert InboxMessageStates.handle_received(msg) == InboxMessageStates.errored
    assert not Post.objects.filter(object_uri=obj["id"]).exists()
    # an Invite of anything else waits for invitations
    note = _object(remote_identity, "Note", 2)
    msg = _invite(remote_identity.actor_uri, note)
    assert InboxMessageStates.handle_received(msg) == InboxMessageStates.errored
    assert not Post.objects.filter(object_uri=note["id"]).exists()
