"""The locations of a plain Note of a peer, kept for NeoDB to show."""

from typing import Any

import pytest

from activities.models import Post
from users.models import Identity


def _note(remote: Identity, n: int = 1, **extra: Any) -> dict:
    return {
        "id": f"https://remote.test/notes/{n}",
        "type": "Note",
        "attributedTo": remote.actor_uri,
        "content": "<p>Here now</p>",
        "published": "2026-01-01T00:00:00Z",
        "to": ["as:Public"],
        **extra,
    }


@pytest.mark.django_db
def test_note_keeps_locations(remote_identity: Identity, config_system: Any) -> None:
    post = Post.by_ap(
        _note(
            remote_identity,
            location=[
                {
                    "type": "Place",
                    "id": "https://www.openstreetmap.org/node/1",
                    "url": {"type": "Link", "href": "https://pixel.test/places/1"},
                    "name": "<b>Cafe</b> & bar",
                    "latitude": 1.5,
                    "address": {"streetAddress": "1 Main St"},
                },
                {"type": "VirtualLocation", "url": "https://meet.test/x"},
                {"type": "Place", "id": "javascript:alert(1)", "name": "x" * 500},
                "https://not.an.object/",
                {"type": "Place"},
            ],
        ),
        create=True,
    )
    assert post.type == "Note"
    assert post.type_data == {
        "location": [
            {
                "type": "Place",
                "id": "https://www.openstreetmap.org/node/1",
                "url": "https://pixel.test/places/1",
                "name": "Cafe & bar",
            },
            {"type": "Place", "name": "x" * 200},
        ]
    }
    assert "ext_neodb" not in post.to_mastodon_json()


@pytest.mark.django_db
def test_note_without_location(remote_identity: Identity, config_system: Any) -> None:
    post = Post.by_ap(_note(remote_identity, 2), create=True)
    assert post.type_data is None
    post = Post.by_ap(
        _note(remote_identity, 3, location={"type": "Place", "name": "Hall"}),
        create=True,
    )
    assert post.type_data == {"location": [{"type": "Place", "name": "Hall"}]}
    post = Post.by_ap(
        _note(remote_identity, 3, updated="2026-01-02T00:00:00Z"),
        update=True,
    )
    assert post.type_data is None
