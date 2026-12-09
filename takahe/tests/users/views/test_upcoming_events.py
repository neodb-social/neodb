"""The FEP-8a8e upcomingEvents collection of a local actor."""

import datetime
from collections.abc import Iterator
from typing import Any

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from activities.models import Post
from core.ld import canonicalise
from users.models import Identity

URL = "/@test@example.com/collections/events/"


@pytest.fixture(autouse=True)
def _enable_federation(settings: Any) -> Iterator[None]:
    original = settings.SETUP.NO_FEDERATION
    settings.SETUP.NO_FEDERATION = False
    yield
    settings.SETUP.NO_FEDERATION = original


def _event(identity: Identity, name: str, start: datetime.datetime, **kw: Any) -> Post:
    post = Post.create_local(
        author=identity,
        content=f"<p>{name}</p>",
        visibility=kw.pop("visibility", Post.Visibilities.public),
    )
    post.type = Post.Types.event
    post.type_data = {
        "object": {
            "type": "Event",
            "name": name,
            "startTime": start.isoformat(),
            "endTime": (start + datetime.timedelta(hours=2)).isoformat(),
            "timezone": "Europe/Berlin",
            **kw,
        }
    }
    post.save()
    return post


def _get(client: Client) -> dict:
    response = client.get(URL, HTTP_ACCEPT="application/activity+json")
    assert response.status_code == 200
    return response.json()


@pytest.mark.django_db
def test_upcoming_events(
    client: Client, identity: Identity, config_system: Any
) -> None:
    identity.indexable = True
    identity.save()
    now = timezone.now()
    later = _event(identity, "Later", now + datetime.timedelta(days=9))
    soon = _event(identity, "Soon", now + datetime.timedelta(days=2))
    running = _event(identity, "Running", now - datetime.timedelta(hours=1))
    _event(identity, "Over", now - datetime.timedelta(days=2))
    _event(
        identity,
        "Followers",
        now + datetime.timedelta(days=1),
        visibility=Post.Visibilities.followers,
    )
    _event(
        identity,
        "Local only",
        now + datetime.timedelta(days=1),
        visibility=Post.Visibilities.local_only,
    )
    Post.create_local(author=identity, content="<p>A note</p>")
    data = _get(client)
    assert data["type"] == "OrderedCollection"
    assert data["id"] == identity.actor_uri + "collections/events/"
    assert data["totalItems"] == 3
    items = data["orderedItems"]
    assert [i["id"] for i in items] == [
        running.object_uri,
        soon.object_uri,
        later.object_uri,
    ]
    assert all(i["type"] == "Event" for i in items)
    assert all(not k.startswith("_:") for i in items for k in i)
    # one who keeps out of search lists none
    identity.indexable = False
    identity.save()
    assert _get(client)["totalItems"] == 0
    identity.indexable = True
    identity.restriction = Identity.Restriction.limited
    identity.save()
    assert _get(client)["totalItems"] == 0
    identity.restriction = Identity.Restriction.blocked
    identity.save()
    assert client.get(URL, HTTP_ACCEPT="application/activity+json").status_code == 404


@pytest.mark.django_db
def test_actor_links_upcoming_events(
    client: Client, identity: Identity, remote_identity: Identity, config_system: Any
) -> None:
    identity.public_key_id = identity.actor_uri + "#main-key"
    document = canonicalise(identity.to_ap(), include_security=True)
    assert document["upcomingEvents"] == identity.actor_uri + "collections/events/"
    assert all(not k.startswith("_:") for k in document)
    assert "upcomingEvents" not in remote_identity.to_ap()


@pytest.mark.django_db
def test_upcoming_events_bounded_queries(
    client: Client, identity: Identity, config_system: Any
) -> None:
    identity.indexable = True
    identity.save()
    now = timezone.now()
    _event(identity, "First", now + datetime.timedelta(days=1))

    def queries() -> int:
        with CaptureQueriesContext(connection) as ctx:
            _get(client)
        return len(ctx)

    queries()
    few = queries()
    for i in range(5):
        _event(identity, f"More {i}", now + datetime.timedelta(days=2 + i))
        _event(identity, f"Over {i}", now - datetime.timedelta(days=2 + i))
    assert _get(client)["totalItems"] == 6
    assert queries() == few
