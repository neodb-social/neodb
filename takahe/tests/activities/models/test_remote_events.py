"""Remote Events: handed to NeoDB, deleted when embedded in a Delete, kept from
the prune until they are over."""

import datetime

import pytest
from django.core.management import call_command
from django.utils import timezone

from activities.models import Post, PostStates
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
def test_prune_keeps_an_event_until_it_is_over(remote_identity: Identity, monkeypatch):
    enqueued = _capture_neodb_jobs(monkeypatch)
    soon = timezone.now() + datetime.timedelta(days=3)
    running = _old_post(
        remote_identity,
        1,
        startTime=(soon - datetime.timedelta(days=7)).isoformat(),
        endTime=soon.isoformat(),
    )
    upcoming = _old_post(remote_identity, 2, startTime=soon.isoformat())
    over = _old_post(remote_identity, 3, startTime="2020-01-01T10:00:00")
    over_pk = over.pk
    enqueued.clear()
    assert PostStates.handle_fanned_out(running) is None
    assert PostStates.handle_fanned_out(upcoming) is None
    assert PostStates.handle_fanned_out(over) == PostStates.deleted_fanned_out
    assert set(Post.objects.values_list("pk", flat=True)) == {running.pk, upcoming.pk}
    assert [job[:2] for job in enqueued] == [
        ("takahe.ap_handlers.post_deleted", over_pk)
    ]


@pytest.mark.django_db
def test_prune_command_keeps_an_event_until_it_is_over(
    remote_identity: Identity, monkeypatch
):
    enqueued = _capture_neodb_jobs(monkeypatch)
    soon = timezone.now() + datetime.timedelta(days=3)
    upcoming = _old_post(remote_identity, 1, startTime=soon.isoformat())
    over = _old_post(remote_identity, 2, endTime="2020-01-01T12:00:00Z")
    enqueued.clear()
    with pytest.raises(SystemExit):
        call_command("pruneposts")
    assert list(Post.objects.values_list("pk", flat=True)) == [upcoming.pk]
    assert [job[:2] for job in enqueued] == [
        ("takahe.ap_handlers.post_deleted", over.pk)
    ]


def test_is_over_event():
    now = datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)

    def post(**obj) -> Post:
        return Post(type=Post.Types.event, type_data={"object": obj})

    assert not post(startTime="2026-06-02T00:00:00Z").is_over_event(now)
    assert post(startTime="2026-05-31T00:00:00Z").is_over_event(now)
    assert not post(
        startTime="2026-05-31T00:00:00Z", endTime="2026-06-01T01:00:00+00:00"
    ).is_over_event(now)
    # an unreadable end falls back to the start
    assert post(startTime="2026-05-31T00:00:00Z", endTime="soon").is_over_event(now)
    assert post(startTime=["x"]).is_over_event(now)
    assert Post(type=Post.Types.note).is_over_event(now)
