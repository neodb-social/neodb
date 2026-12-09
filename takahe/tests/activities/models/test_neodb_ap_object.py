"""NeoDB ``relatedWith`` and tag extensions on Takahe posts."""

import copy

import pytest
from pyld import jsonld
from pytest_httpx import HTTPXMock

from core.ld import canonicalise

from activities.models import Emoji, Post
from activities.models.post_types import QuestionData
from users.models import Identity, InboxMessage
from users.models.inbox_message import InboxMessageStates


# ---------------------------------------------------------------------------
# Sample AP objects used across tests
# ---------------------------------------------------------------------------

_ITEM_URL = "https://neodb.example.com/books/01ABC"

_STATUS_AP = {
    "id": "https://neodb.example.com/~/shelf/01ABC",
    "type": "Status",
    "status": "complete",
    "published": "2024-01-01T00:00:00+00:00",
    "updated": "2024-01-01T00:00:00+00:00",
    "attributedTo": "https://remote.test/test-actor/",
    "withRegardTo": _ITEM_URL,
    "href": "https://neodb.example.com/~/shelf/01ABC",
}

_COMMENT_AP = {
    "id": "https://neodb.example.com/~/comment/01ABC",
    "type": "Comment",
    "content": "Really good read",
    "published": "2024-01-01T00:00:00+00:00",
    "updated": "2024-01-01T00:00:00+00:00",
    "attributedTo": "https://remote.test/test-actor/",
    "withRegardTo": _ITEM_URL,
    "href": "https://neodb.example.com/~/comment/01ABC",
}

_RATING_AP = {
    "id": "https://neodb.example.com/~/rating/01ABC",
    "type": "Rating",
    "best": 10,
    "worst": 1,
    "value": 8,
    "published": "2024-01-01T00:00:00+00:00",
    "updated": "2024-01-01T00:00:00+00:00",
    "attributedTo": "https://remote.test/test-actor/",
    "withRegardTo": _ITEM_URL,
    "href": "https://neodb.example.com/~/rating/01ABC",
}

_REVIEW_AP = {
    "id": "https://neodb.example.com/~/review/01ABC",
    "type": "Review",
    "name": "My Review Title",
    "content": "A fantastic book.",
    "mediaType": "text/markdown",
    "published": "2024-01-01T00:00:00+00:00",
    "updated": "2024-01-01T00:00:00+00:00",
    "attributedTo": "https://remote.test/test-actor/",
    "withRegardTo": _ITEM_URL,
    "href": "https://neodb.example.com/~/review/01ABC",
}

_NOTE_AP = {
    "id": "https://neodb.example.com/~/note/01ABC",
    "type": "Note",
    "title": "Reading notes",
    "content": "At chapter 5",
    "sensitive": False,
    "progress": {"type": "chapter", "value": "5"},
    "published": "2024-01-01T00:00:00+00:00",
    "updated": "2024-01-01T00:00:00+00:00",
    "attributedTo": "https://remote.test/test-actor/",
    "withRegardTo": _ITEM_URL,
    "href": "https://neodb.example.com/~/note/01ABC",
}

_ITEM_TAG = {
    "type": "Link",
    "href": _ITEM_URL,
    "mediaType": "application/activity+json",
}


def _make_incoming_ap(
    remote_identity: Identity,
    related_with: list,
    extra_tag: list | None = None,
    uri_suffix: str = "test-post",
) -> dict:
    """Build a minimal AP Note object as NeoDB sends it for journal entries."""
    obj: dict = {
        "id": f"https://remote.test/test-actor/{uri_suffix}",
        "type": "Note",
        "published": "2024-01-01T00:00:00+00:00",
        "attributedTo": remote_identity.actor_uri,
        "content": "<p>marked a book</p>",
        "relatedWith": related_with,
    }
    tag = list(extra_tag or [])
    obj["tag"] = tag
    return obj


# ===========================================================================
# Outgoing: to_ap / to_create_ap
# ===========================================================================


@pytest.mark.django_db
def test_to_ap_includes_related_with(identity: Identity, config_system):
    """to_ap() merges type_data['object'] so relatedWith appears in output."""
    post = Post.create_local(author=identity, content="<p>marked a book</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_STATUS_AP],
        }
    }
    post.save()

    ap = post.to_ap()
    assert "relatedWith" in ap
    assert ap["relatedWith"] == [_STATUS_AP]


@pytest.mark.django_db
def test_related_with_jsonld_on_post_and_delivery(identity: Identity, config_system):
    post = Post.create_local(author=identity, content="<p>Rated a book</p>")
    post.type_data = {
        "object": {
            "tag": [{"type": "Edition", "href": _ITEM_URL}],
            "relatedWith": [_RATING_AP],
        }
    }
    ns = "https://neodb.net/ns#"
    as_ns = "https://www.w3.org/ns/activitystreams#"
    outbox = {"type": "OrderedCollection", "orderedItems": [post.to_ap()]}
    for document in (post.to_ap(), post.to_create_ap(), post.to_update_ap(), outbox):
        wire = canonicalise(document, include_security=True)
        expanded = jsonld.expand(wire)[0]
        # ActivityStreams consumers can use the JSON-LD 1.0 processor.
        assert jsonld.expand(wire, {"processingMode": "json-ld-1.0"}) == [expanded]
        if document is outbox:
            obj = expanded[as_ns + "items"][0]["@list"][0]
        else:
            obj = expanded.get(as_ns + "object", [expanded])[0]
        assert obj["@type"] == [as_ns + "Note"]
        assert obj[as_ns + "tag"][0]["@type"] == [ns + "Edition"]
        rating = obj[ns + "relatedWith"][0]
        assert rating["@type"] == [ns + "Rating"]
        assert rating[ns + "withRegardTo"] == [{"@id": _ITEM_URL}]
        assert rating[ns + "value"] == [{"@value": 8}]
        # Direct deliveries use the sender's context. Relays authenticated
        # by LD signature use the receiver's trusted vocabulary instead.
        for trusted in (False, True):
            received = canonicalise(wire, outbound=False, trusted=trusted)
            if document is outbox:
                received = received["orderedItems"][0]
            assert received.get("object", received)["relatedWith"] == [_RATING_AP]


@pytest.mark.django_db
def test_place_tag_is_activitystreams_place(identity: Identity, config_system):
    """A place item is tagged with the AS core Place type, not a NeoDB term."""
    place_url = "https://neodb.example.com/place/01ABC"
    post = Post.create_local(author=identity, content="<p>Been there</p>")
    post.type_data = {
        "object": {
            "tag": [{"type": "Place", "href": place_url, "name": "Le Grand Rex"}],
            "relatedWith": [{**_STATUS_AP, "withRegardTo": place_url}],
        }
    }
    as_ns = "https://www.w3.org/ns/activitystreams#"
    wire = canonicalise(post.to_create_ap(), include_security=True)
    tag = jsonld.expand(wire)[0][as_ns + "object"][0][as_ns + "tag"][0]
    assert tag["@type"] == [as_ns + "Place"]
    # one tag compacts to an object rather than a list
    assert wire["object"]["tag"]["type"] == "Place"
    for trusted in (False, True):
        received = canonicalise(copy.deepcopy(wire), outbound=False, trusted=trusted)
        tag = received["object"]["tag"]
        assert tag["type"] == "Place"
        assert tag["href"] == place_url


@pytest.mark.django_db
def test_exhibition_tag_survives_canonicalise(identity: Identity, config_system):
    item_url = "https://neodb.example.com/exhibition/01ABC"
    post = Post.create_local(author=identity, content="<p>Saw it</p>")
    post.type_data = {
        "object": {
            "tag": [{"type": "Exhibition", "href": item_url, "name": "Matisse"}],
            "relatedWith": [{**_STATUS_AP, "withRegardTo": item_url}],
        }
    }
    ns = "https://neodb.net/ns#"
    as_ns = "https://www.w3.org/ns/activitystreams#"
    wire = canonicalise(post.to_create_ap(), include_security=True)
    tag = jsonld.expand(wire)[0][as_ns + "object"][0][as_ns + "tag"][0]
    assert tag["@type"] == [ns + "Exhibition"]
    assert wire["object"]["tag"]["type"] == "Exhibition"
    for trusted in (False, True):
        received = canonicalise(copy.deepcopy(wire), outbound=False, trusted=trusted)
        tag = received["object"]["tag"]
        assert tag["type"] == "Exhibition"
        assert tag["href"] == item_url


_PLACE_URL = "https://neodb.example.com/place/01ABC"

_CHECKIN_AP = {
    "id": "https://neodb.example.com/checkin/01ABC",
    "type": "Checkin",
    "content": "Front row",
    "published": "2024-01-01T00:00:00+00:00",
    "updated": "2024-01-01T00:00:00+00:00",
    "attributedTo": "https://remote.test/test-actor/",
    "withRegardTo": _PLACE_URL,
    "relatedItem": "https://neodb.example.com/performance/01ABC",
    "href": "https://neodb.example.com/checkin/01ABC",
}

_CHECKIN_LOCATION = {
    "type": "Place",
    "name": "Le Grand Rex",
    "url": _PLACE_URL,
    "latitude": 48.8705,
    "longitude": 2.3478,
}


@pytest.mark.django_db
def test_checkin_location_and_piece_reach_the_wire(identity: Identity, config_system):
    post = Post.create_local(author=identity, content="<p>checked in</p>")
    post.type_data = {
        "object": {
            "tag": [{"type": "Place", "href": _PLACE_URL, "name": "Le Grand Rex"}],
            "relatedWith": [_CHECKIN_AP],
            "location": _CHECKIN_LOCATION,
        }
    }
    ap = post.to_ap()
    assert ap["location"] == _CHECKIN_LOCATION
    assert ap["relatedWith"] == [_CHECKIN_AP]
    ns = "https://neodb.net/ns#"
    as_ns = "https://www.w3.org/ns/activitystreams#"
    wire = canonicalise(post.to_create_ap(), include_security=True)
    obj = jsonld.expand(wire)[0][as_ns + "object"][0]
    location = obj[as_ns + "location"][0]
    assert location["@type"] == [as_ns + "Place"]
    assert location[as_ns + "url"] == [{"@id": _PLACE_URL}]
    assert location[as_ns + "latitude"][0]["@value"] == 48.8705
    checkin = obj[ns + "relatedWith"][0]
    assert checkin["@type"] == [ns + "Checkin"]
    assert checkin[ns + "withRegardTo"] == [{"@id": _PLACE_URL}]
    assert checkin[ns + "relatedItem"] == [{"@id": _CHECKIN_AP["relatedItem"]}]
    for trusted in (False, True):
        received = canonicalise(copy.deepcopy(wire), outbound=False, trusted=trusted)
        assert received["object"]["location"] == _CHECKIN_LOCATION
        assert received["object"]["relatedWith"] == [_CHECKIN_AP]


@pytest.mark.django_db
def test_review_article_carries_checkin_and_location(identity: Identity, config_system):
    """A review with a place posts as an Article whose relatedWith holds the
    Review and the Checkin, with the place as its location."""
    post = Post.create_local(author=identity, content="<p>reviewed a show</p>")
    post.type = Post.Types.article
    post.type_data = {
        "object": {
            "name": "My Review Title",
            "tag": [_ITEM_TAG],
            "relatedWith": [_REVIEW_AP, _CHECKIN_AP],
            "location": _CHECKIN_LOCATION,
        }
    }
    post.save()
    ns = "https://neodb.net/ns#"
    as_ns = "https://www.w3.org/ns/activitystreams#"
    wire = canonicalise(post.to_create_ap(), include_security=True)
    obj = jsonld.expand(wire)[0][as_ns + "object"][0]
    assert obj["@type"] == [as_ns + "Article"]
    assert [p["@type"] for p in obj[ns + "relatedWith"]] == [
        [ns + "Review"],
        [ns + "Checkin"],
    ]
    assert obj[as_ns + "location"][0][as_ns + "url"] == [{"@id": _PLACE_URL}]
    for trusted in (False, True):
        received = canonicalise(copy.deepcopy(wire), outbound=False, trusted=trusted)
        assert received["object"]["type"] == "Article"
        assert received["object"]["location"] == _CHECKIN_LOCATION
        assert received["object"]["relatedWith"] == [_REVIEW_AP, _CHECKIN_AP]


@pytest.mark.django_db
def test_to_ap_includes_multiple_related_with(identity: Identity, config_system):
    """All objects (Status + Comment + Rating) appear in the relatedWith list."""
    post = Post.create_local(author=identity, content="<p>marked a book</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_STATUS_AP, _COMMENT_AP, _RATING_AP],
        }
    }
    post.save()

    ap = post.to_ap()
    assert "relatedWith" in ap
    related_types = {obj["type"] for obj in ap["relatedWith"]}
    assert related_types == {"Status", "Comment", "Rating"}
    rating = next(o for o in ap["relatedWith"] if o["type"] == "Rating")
    assert rating["value"] == 8


@pytest.mark.django_db
def test_to_ap_merges_item_tag_with_hashtags(identity: Identity, config_system):
    """type_data tag (item reference) is merged with hashtag tags from the post."""
    post = Post.create_local(author=identity, content="<p>marked #scifi</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_STATUS_AP],
        }
    }
    post.save()

    ap = post.to_ap()
    tag_types = {t.get("type") for t in ap["tag"]}
    # both the item Link tag and the Hashtag tag must be present
    assert "Link" in tag_types
    assert "Hashtag" in tag_types
    link_tags = [t for t in ap["tag"] if t.get("type") == "Link"]
    assert any(t.get("href") == _ITEM_URL for t in link_tags)


@pytest.mark.django_db
def test_to_ap_without_type_data_has_no_related_with(identity: Identity, config_system):
    """A plain post with no type_data must not have relatedWith in its AP JSON."""
    post = Post.create_local(author=identity, content="<p>just a note</p>")

    ap = post.to_ap()
    assert "relatedWith" not in ap


@pytest.mark.django_db
def test_to_create_ap_propagates_related_with(identity: Identity, config_system):
    """to_create_ap() wraps to_ap(), so relatedWith must survive in the object."""
    post = Post.create_local(author=identity, content="<p>marked a book</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_STATUS_AP],
        }
    }
    post.save()

    create_ap = post.to_create_ap()
    assert create_ap["type"] == "Create"
    assert "relatedWith" in create_ap["object"]
    assert create_ap["object"]["relatedWith"] == [_STATUS_AP]


@pytest.mark.django_db
def test_to_ap_review_related_with(identity: Identity, config_system):
    """Review ap_object is preserved intact through to_ap()."""
    post = Post.create_local(author=identity, content="<p>reviewed a book</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_REVIEW_AP],
        }
    }
    post.save()

    ap = post.to_ap()
    assert "relatedWith" in ap
    review = ap["relatedWith"][0]
    assert review["type"] == "Review"
    assert review["name"] == "My Review Title"
    assert review["content"] == "A fantastic book."
    assert review["mediaType"] == "text/markdown"


@pytest.mark.django_db
def test_to_ap_note_related_with_with_progress(identity: Identity, config_system):
    """Note ap_object including progress field is preserved intact through to_ap()."""
    post = Post.create_local(author=identity, content="<p>reading note</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_NOTE_AP],
        }
    }
    post.save()

    ap = post.to_ap()
    assert "relatedWith" in ap
    note = ap["relatedWith"][0]
    assert note["type"] == "Note"
    assert note["title"] == "Reading notes"
    assert note["progress"]["type"] == "chapter"
    assert note["progress"]["value"] == "5"


# ===========================================================================
# Incoming: by_ap
# ===========================================================================


@pytest.mark.django_db
def test_by_ap_with_related_with_stores_object_in_type_data(
    remote_identity: Identity,
):
    """Incoming AP with relatedWith stores the full AP object in type_data['object']."""
    data = _make_incoming_ap(remote_identity, [_STATUS_AP])

    post = Post.by_ap(data=data, create=True)

    assert isinstance(post.type_data, dict)
    assert "object" in post.type_data
    obj = post.type_data["object"]
    assert "relatedWith" in obj
    assert obj["relatedWith"] == [_STATUS_AP]


@pytest.mark.django_db
def test_by_ap_with_multiple_related_with_preserves_all(
    remote_identity: Identity,
):
    """All relatedWith objects (Status, Comment, Rating) are preserved in type_data."""
    data = _make_incoming_ap(
        remote_identity,
        [_STATUS_AP, _COMMENT_AP, _RATING_AP],
        uri_suffix="test-post-multi",
    )

    post = Post.by_ap(data=data, create=True)

    related = post.type_data["object"]["relatedWith"]
    assert len(related) == 3
    types = {o["type"] for o in related}
    assert types == {"Status", "Comment", "Rating"}

    status = next(o for o in related if o["type"] == "Status")
    assert status["status"] == "complete"

    comment = next(o for o in related if o["type"] == "Comment")
    assert comment["content"] == "Really good read"

    rating = next(o for o in related if o["type"] == "Rating")
    assert rating["value"] == 8
    assert rating["best"] == 10
    assert rating["worst"] == 1


@pytest.mark.django_db
def test_by_ap_with_review_related_with(remote_identity: Identity):
    """Review ap_object in relatedWith is preserved in type_data."""
    data = _make_incoming_ap(
        remote_identity, [_REVIEW_AP], uri_suffix="test-post-review"
    )

    post = Post.by_ap(data=data, create=True)

    related = post.type_data["object"]["relatedWith"]
    assert len(related) == 1
    review = related[0]
    assert review["type"] == "Review"
    assert review["name"] == "My Review Title"
    assert review["content"] == "A fantastic book."
    assert review["mediaType"] == "text/markdown"


@pytest.mark.django_db
def test_by_ap_with_note_related_with_preserves_progress(remote_identity: Identity):
    """Note ap_object with progress field is fully preserved in type_data."""
    data = _make_incoming_ap(remote_identity, [_NOTE_AP], uri_suffix="test-post-note")

    post = Post.by_ap(data=data, create=True)

    related = post.type_data["object"]["relatedWith"]
    note = related[0]
    assert note["type"] == "Note"
    assert note["title"] == "Reading notes"
    assert note["progress"]["type"] == "chapter"
    assert note["progress"]["value"] == "5"


@pytest.mark.django_db
def test_by_ap_keeps_checkin_and_location(remote_identity: Identity):
    data = _make_incoming_ap(
        remote_identity, [_CHECKIN_AP], uri_suffix="test-post-checkin"
    )
    data["location"] = _CHECKIN_LOCATION

    post = Post.by_ap(data=data, create=True)

    assert post.type_data["object"]["relatedWith"] == [_CHECKIN_AP]
    assert post.type_data["object"]["location"] == _CHECKIN_LOCATION


@pytest.mark.django_db
def test_by_ap_without_related_with_leaves_type_data_alone(
    remote_identity: Identity,
):
    """A plain incoming AP Note without relatedWith must NOT create a dict type_data."""
    data = {
        "id": "https://remote.test/test-actor/test-plain-post",
        "type": "Note",
        "published": "2024-01-01T00:00:00+00:00",
        "attributedTo": remote_identity.actor_uri,
        "content": "<p>just a plain post</p>",
    }

    post = Post.by_ap(data=data, create=True)

    # type_data may be None or a non-dict (e.g. QuestionData) but never a
    # dict containing an "object" key with relatedWith
    assert not (
        isinstance(post.type_data, dict)
        and "relatedWith" in post.type_data.get("object", {})
    )


@pytest.mark.django_db
def test_by_ap_update_preserves_related_with(remote_identity: Identity):
    """Updating an existing post via by_ap keeps relatedWith in type_data."""
    data = _make_incoming_ap(
        remote_identity, [_STATUS_AP], uri_suffix="test-post-update"
    )
    post = Post.by_ap(data=data, create=True)
    assert "relatedWith" in post.type_data["object"]

    # Now simulate an update with a new status
    updated_status = dict(_STATUS_AP)
    updated_status["updated"] = "2024-06-01T00:00:00+00:00"
    updated_data = _make_incoming_ap(
        remote_identity, [updated_status], uri_suffix="test-post-update"
    )
    updated_data["updated"] = "2024-06-01T00:00:00+00:00"
    updated_post = Post.by_ap(data=updated_data, create=False, update=True)

    assert isinstance(updated_post.type_data, dict)
    assert "relatedWith" in updated_post.type_data["object"]
    related = updated_post.type_data["object"]["relatedWith"]
    assert related[0]["updated"] == "2024-06-01T00:00:00+00:00"


@pytest.mark.django_db
def test_by_ap_preserves_item_tag(remote_identity: Identity):
    """The tag list (including the item reference Link) is preserved in type_data."""
    data = _make_incoming_ap(
        remote_identity,
        [_STATUS_AP],
        extra_tag=[_ITEM_TAG],
        uri_suffix="test-post-tag",
    )

    post = Post.by_ap(data=data, create=True)

    obj = post.type_data["object"]
    assert "tag" in obj
    link_tags = [t for t in obj["tag"] if t.get("type") == "Link"]
    assert any(t.get("href") == _ITEM_URL for t in link_tags)


# ===========================================================================
# Mastodon API: to_mastodon_json
# ===========================================================================


@pytest.mark.django_db
def test_to_mastodon_json_exposes_ext_neodb(identity: Identity, config_system):
    """When type_data has 'object', to_mastodon_json exposes it as ext_neodb."""
    post = Post.create_local(author=identity, content="<p>marked a book</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_STATUS_AP],
        }
    }
    post.save()

    json_out = post.to_mastodon_json(identity=identity)
    assert "ext_neodb" in json_out
    assert "relatedWith" in json_out["ext_neodb"]
    assert json_out["ext_neodb"]["relatedWith"] == [_STATUS_AP]


@pytest.mark.django_db
def test_to_mastodon_json_no_ext_neodb_without_type_data(
    identity: Identity, config_system
):
    """A plain post without NeoDB type_data must not expose ext_neodb."""
    post = Post.create_local(author=identity, content="<p>just a note</p>")

    json_out = post.to_mastodon_json(identity=identity)
    assert "ext_neodb" not in json_out


@pytest.mark.django_db
def test_to_mastodon_json_ext_neodb_includes_all_related_with(
    identity: Identity, config_system
):
    """All relatedWith objects are exposed intact through ext_neodb."""
    post = Post.create_local(author=identity, content="<p>marked a book</p>")
    post.type_data = {
        "object": {
            "tag": [_ITEM_TAG],
            "relatedWith": [_STATUS_AP, _RATING_AP],
        }
    }
    post.save()

    json_out = post.to_mastodon_json(identity=identity)
    related = json_out["ext_neodb"]["relatedWith"]
    assert len(related) == 2
    types = {o["type"] for o in related}
    assert types == {"Status", "Rating"}


def _capture_neodb_jobs(monkeypatch) -> list:
    enqueued: list = []
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: enqueued.append(a)})(),
    )
    return enqueued


_BOOKWYRM_REVIEW = {
    "type": "Article",
    "name": 'Review of "The Geomagician" (4 stars): Come for the dinos',
    "content": "<p>Good.</p>",
    "published": "2026-10-01T12:00:00.000000+00:00",
    "inReplyToBook": "https://remote.test/book/2183082",
    "rating": 4.0,
    "sensitive": False,
    "tag": [],
    "to": ["https://www.w3.org/ns/activitystreams#Public"],
}


@pytest.mark.django_db
def test_by_ap_article_hands_over_to_neodb(remote_identity: Identity, monkeypatch):
    """Every remote Article reaches NeoDB, which picks the ones it maps."""
    enqueued = _capture_neodb_jobs(monkeypatch)
    data = {
        **_BOOKWYRM_REVIEW,
        "id": "https://remote.test/test-actor/review/1",
        "attributedTo": remote_identity.actor_uri,
    }

    post = Post.by_ap(data=data, create=True)

    assert post.type_data == {"object": data}
    assert [a[:2] for a in enqueued] == [("takahe.ap_handlers.post_fetched", post.pk)]


@pytest.mark.django_db
def test_by_ap_note_with_book_link_not_handed_over(
    remote_identity: Identity, monkeypatch
):
    """BookWyrm comments and quotes arrive as Notes and stay out of NeoDB."""
    enqueued = _capture_neodb_jobs(monkeypatch)
    data = {
        **_BOOKWYRM_REVIEW,
        "type": "Note",
        "id": "https://remote.test/test-actor/comment/1",
        "attributedTo": remote_identity.actor_uri,
    }

    Post.by_ap(data=data, create=True)

    assert enqueued == []


# ===========================================================================
# Incoming: relayed pieces outside the signed graph
# ===========================================================================

_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def _direct(remote_identity: Identity) -> dict:
    obj = _make_incoming_ap(remote_identity, [_STATUS_AP])
    obj["to"] = ["as:Public"]
    return obj


def _relayed(obj: dict) -> dict:
    """The object as the inbox reads a relayed copy from a sender with no
    relatedWith term: the pieces are not signed and keep a blank-node key."""
    relayed = {k: v for k, v in obj.items() if k != "relatedWith"}
    relayed["_:relatedWith"] = {
        "id": _STATUS_AP["id"],
        "type": "_:Status",
        "_:status": "complete",
    }
    return relayed


def _activity(verb: str, obj: dict) -> dict:
    return {"type": verb, "actor": obj["attributedTo"], "object": dict(obj)}


def _origin_refreshes() -> list[str]:
    return [
        m.message["object"]["object"]
        for m in InboxMessage.objects.filter(message__object__type="RefreshPost")
    ]


@pytest.mark.django_db
def test_relayed_create_without_signed_pieces_queues_origin_fetch(
    remote_identity: Identity, config_system, monkeypatch
):
    _capture_neodb_jobs(monkeypatch)
    obj = _relayed(_direct(remote_identity))

    Post.handle_create_ap(_activity("Create", obj))

    post = Post.objects.get(object_uri=obj["id"])
    assert post.type_data is None
    assert _origin_refreshes() == [obj["id"]]


@pytest.mark.django_db
def test_relayed_copy_keeps_stored_pieces_until_origin_fetch(
    remote_identity: Identity, config_system, monkeypatch, httpx_mock: HTTPXMock
):
    jobs = _capture_neodb_jobs(monkeypatch)
    obj = _direct(remote_identity)
    Post.handle_create_ap(_activity("Create", obj))
    assert _origin_refreshes() == []

    # a relay delivers the same Create again
    Post.handle_create_ap(_activity("Create", _relayed(obj)))
    post = Post.objects.get(object_uri=obj["id"])
    assert post.type_data["object"]["relatedWith"] == [_STATUS_AP]
    refresh = InboxMessage.objects.get(message__object__type="RefreshPost")

    httpx_mock.add_response(
        url=obj["id"],
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": "https://www.w3.org/ns/activitystreams",
            **obj,
            "to": [_PUBLIC],
        },
    )
    jobs.clear()
    assert InboxMessageStates.handle_received(refresh) == InboxMessageStates.processed
    post.refresh_from_db()
    assert post.type_data["object"]["relatedWith"]["type"] == "Status"
    assert [a[:2] for a in jobs] == [("takahe.ap_handlers.post_fetched", post.pk)]


@pytest.mark.django_db
def test_relayed_update_without_signed_pieces_queues_origin_fetch(
    remote_identity: Identity, config_system, monkeypatch
):
    _capture_neodb_jobs(monkeypatch)
    obj = _direct(remote_identity)
    Post.by_ap(dict(obj), create=True)

    edited = _relayed(
        {**obj, "content": "<p>edited</p>", "updated": "2024-01-02T00:00:00+00:00"}
    )
    Post.handle_update_ap(_activity("Update", edited))

    post = Post.objects.get(object_uri=obj["id"])
    assert "edited" in post.content
    assert post.type_data["object"]["relatedWith"] == [_STATUS_AP]
    assert "_:relatedWith" not in post.type_data["object"]
    assert _origin_refreshes() == [obj["id"]]


@pytest.mark.django_db
def test_relayed_article_update_takes_new_fields_and_keeps_pieces(
    remote_identity: Identity, config_system, monkeypatch
):
    _capture_neodb_jobs(monkeypatch)
    obj = {**_direct(remote_identity), "type": "Article", "name": "Old title"}
    Post.by_ap(dict(obj), create=True)

    edited = _relayed(
        {**obj, "name": "New title", "updated": "2024-01-02T00:00:00+00:00"}
    )
    Post.handle_update_ap(_activity("Update", edited))

    stored = Post.objects.get(object_uri=obj["id"]).type_data["object"]
    assert stored["name"] == "New title"
    assert stored["relatedWith"] == [_STATUS_AP]


@pytest.mark.django_db
def test_relayed_question_update_of_note_with_pieces_is_read_as_question(
    remote_identity: Identity, config_system, monkeypatch
):
    _capture_neodb_jobs(monkeypatch)
    obj = _direct(remote_identity)
    Post.by_ap(dict(obj), create=True)
    option = {"type": "Note", "replies": {"type": "Collection", "totalItems": 0}}

    question = _relayed(
        {
            **obj,
            "type": "Question",
            "updated": "2024-01-02T00:00:00+00:00",
            "oneOf": [{**option, "name": "Yes"}, {**option, "name": "No"}],
        }
    )
    Post.handle_update_ap(_activity("Update", question))

    post = Post.objects.get(object_uri=obj["id"])
    assert post.type == Post.Types.question
    assert isinstance(post.type_data, QuestionData)


@pytest.mark.django_db
def test_origin_gone_after_relayed_copy_still_cleans_up_pieces(
    remote_identity: Identity, config_system, monkeypatch, httpx_mock: HTTPXMock
):
    jobs = _capture_neodb_jobs(monkeypatch)
    obj = _direct(remote_identity)
    Post.handle_create_ap(_activity("Create", obj))
    post_pk = Post.objects.get(object_uri=obj["id"]).pk
    Post.handle_create_ap(_activity("Create", _relayed(obj)))
    refresh = InboxMessage.objects.get(message__object__type="RefreshPost")
    httpx_mock.add_response(url=obj["id"], status_code=410)
    jobs.clear()

    assert InboxMessageStates.handle_received(refresh) == InboxMessageStates.processed

    assert not Post.objects.filter(object_uri=obj["id"]).exists()
    assert [a[:2] for a in jobs] == [("takahe.ap_handlers.post_deleted", post_pk)]


@pytest.mark.django_db
def test_relayed_update_of_unknown_post_queues_nothing(
    remote_identity: Identity, config_system, monkeypatch
):
    _capture_neodb_jobs(monkeypatch)
    obj = _relayed(_direct(remote_identity))

    Post.handle_update_ap(_activity("Update", obj))

    assert not Post.objects.filter(object_uri=obj["id"]).exists()
    assert _origin_refreshes() == []


@pytest.mark.django_db
def test_origin_copy_with_blank_node_pieces_queues_no_second_fetch(
    remote_identity: Identity, config_system, monkeypatch, httpx_mock: HTTPXMock
):
    _capture_neodb_jobs(monkeypatch)
    obj = _relayed(_direct(remote_identity))
    Post.handle_create_ap(_activity("Create", obj))
    body = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            {"relatedWith": "https://remote.test/ns#other"},
        ],
        **obj,
        "to": [_PUBLIC],
        "content": "<p>edited</p>",
        "updated": "2024-01-02T00:00:00+00:00",
    }
    # an origin context that gives relatedWith another IRI keeps the
    # blank-node key, so only the call site stops a loop
    assert "_:relatedWith" in canonicalise(
        copy.deepcopy(body), include_security=True, outbound=False
    )
    httpx_mock.add_response(
        url=obj["id"],
        headers={"Content-Type": "application/activity+json"},
        json=body,
    )

    Post.refresh_from_origin(obj["id"])

    assert "edited" in Post.objects.get(object_uri=obj["id"]).content
    assert _origin_refreshes() == [obj["id"]]


_EVENT_AP = {
    "type": "Event",
    "name": "Book club",
    "summary": "Cancelled: Sat, Dec. 12, 2026 7 p.m. (EST) \u00b7 Cafe Lalo",
    "content": "<p>We read it.</p>",
    "source": {"content": "We read it.", "mediaType": "text/markdown"},
    "startTime": "2026-12-12T19:00:00-05:00",
    "endTime": "2026-12-12T23:59:59-05:00",
    "displayEndTime": False,
    "isAllDayEvent": False,
    "timezone": "America/New_York",
    "eventStatus": "EventCancelled",
    "ical:status": "CANCELLED",
    "joinMode": "external",
    "externalParticipationUrl": "https://neodb.example.com/event/01ABC",
    "isOnline": False,
    "published": "2026-11-01T10:00:00Z",
    "updated": "2026-11-02T10:00:00.250000Z",
    "href": "https://neodb.example.com/event/01ABC",
    "relatedItem": _ITEM_URL,
    "tag": [{"type": "Hashtag", "name": "#books"}],
    "attachment": [
        {
            "type": "Link",
            "href": "https://meet.example/room",
            "mediaType": "text/html",
            "name": "Website",
        }
    ],
    "location": [
        {
            "id": _PLACE_URL,
            "type": "Place",
            "name": "Cafe Lalo",
            "url": _PLACE_URL,
            "latitude": 40.78,
            "longitude": -73.97,
            "address": {
                "type": "PostalAddress",
                "streetAddress": "201 W 83rd St",
                "addressLocality": "New York",
                "addressCountry": "US",
            },
            "alsoKnownAs": "https://www.openstreetmap.org/node/1",
        },
        {
            "type": "VirtualLocation",
            "name": "meet.example",
            "url": "https://meet.example/room",
        },
    ],
}


def _undefined_terms(expanded: object) -> set[str]:
    """Keys and types that only the catch-all vocabulary maps."""
    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            types = node.get("@type", [])
            for t in [types] if isinstance(types, str) else types:
                if t.startswith("_:"):
                    found.add(t)
            for key, value in node.items():
                if key.startswith("_:"):
                    found.add(key)
                walk(value)

    walk(expanded)
    return found


@pytest.mark.django_db
def test_event_terms_reach_the_wire(identity: Identity, config_system):
    """The Event of a NeoDB member carries FEP-8a8e and Schema.org terms with
    their IRIs, so that no key falls to the catch-all vocabulary."""
    post = Post.create_local(author=identity, content="<p>Book club</p>")
    post.type = Post.Types.event
    post.type_data = {"object": _EVENT_AP}
    post.save()
    fep = "https://w3id.org/fep/8a8e/"
    sc = "http://schema.org/"
    mz = "https://mobilizon.org/ns#"
    as_ns = "https://www.w3.org/ns/activitystreams#"
    xsd_boolean = "http://www.w3.org/2001/XMLSchema#boolean"
    outbox = {"type": "OrderedCollection", "orderedItems": [post.to_ap()]}
    for document in (post.to_create_ap(), post.to_update_ap(), outbox):
        wire = canonicalise(copy.deepcopy(document), include_security=True)
        expanded = jsonld.expand(copy.deepcopy(wire))
        assert _undefined_terms(expanded) == set()
        # ActivityStreams consumers can use the JSON-LD 1.0 processor
        assert (
            jsonld.expand(copy.deepcopy(wire), {"processingMode": "json-ld-1.0"})
            == expanded
        )
        if document is outbox:
            obj = expanded[0][as_ns + "items"][0]["@list"][0]
        else:
            obj = expanded[0][as_ns + "object"][0]
        assert obj["@type"] == [as_ns + "Event"]
        assert obj[fep + "timezone"] == [{"@value": "America/New_York"}]
        assert obj[fep + "eventStatus"] == [{"@id": fep + "EventCancelled"}]
        # as Mobilizon defines them
        assert obj[mz + "joinMode"] == [
            {"@value": "external", "@type": mz + "joinModeType"}
        ]
        assert obj[mz + "externalParticipationUrl"] == [
            {"@value": _EVENT_AP["href"], "@type": "http://schema.org#URL"}
        ]
        assert obj[mz + "isOnline"] == [
            {"@value": False, "@type": "http://schema.org#Boolean"}
        ]
        assert obj["https://neodb.net/ns#relatedItem"] == [{"@id": _ITEM_URL}]
        assert obj[fep + "displayEndTime"] == [{"@value": False, "@type": xsd_boolean}]
        assert obj["http://www.w3.org/2002/12/cal/ical#status"] == [
            {"@value": "CANCELLED"}
        ]
        place, online = obj[as_ns + "location"]
        assert place["@id"] == _PLACE_URL
        address = place[sc + "address"][0]
        assert address["@type"] == [sc + "PostalAddress"]
        assert address[sc + "streetAddress"] == [{"@value": "201 W 83rd St"}]
        assert online["@type"] == [sc + "VirtualLocation"]
        assert online[as_ns + "url"] == [{"@id": "https://meet.example/room"}]
        for trusted in (False, True):
            received = canonicalise(
                copy.deepcopy(wire), outbound=False, trusted=trusted
            )
            if document is outbox:
                received = received["orderedItems"][0]
            event = received.get("object", received)
            for key in (
                "timezone",
                "eventStatus",
                "ical:status",
                "joinMode",
                "externalParticipationUrl",
                "isOnline",
                "relatedItem",
                "displayEndTime",
                "startTime",
                "endTime",
            ):
                assert event[key] == _EVENT_AP[key], (trusted, key)
            assert event["location"] == _EVENT_AP["location"], trusted


_GANCIO_EVENT_STATUSES = {
    "EventCancelled",
    "EventScheduled",
    "EventTentative",
    "EventMovedOnline",
    "EventPostponed",
    "EventRescheduled",
}


@pytest.mark.django_db
@pytest.mark.parametrize("visibility", [0, 2])
def test_event_wire_meets_gancio_schema(identity: Identity, config_system, visibility):
    """Gancio drops a whole Event when its to, cc, tag or attachment is not a
    list, a tag is not a Mention or Hashtag, a location has no name, a
    status is not one of FEP-8a8e, or published and updated do not end in Z.
    A list of one compacts to its value, so the wire keeps them lists."""
    post = Post.create_local(
        author=identity, content="<p>Book club</p>", visibility=visibility
    )
    post.type = Post.Types.event
    post.type_data = {"object": _EVENT_AP}
    post.save()
    for document in (post.to_create_ap(), post.to_update_ap()):
        event = canonicalise(copy.deepcopy(document), include_security=True)["object"]
        for key in ("to", "cc", "tag", "attachment"):
            if key in event:
                assert isinstance(event[key], list), key
        assert event["to"]
        assert all(isinstance(v, str) for v in event["to"] + event.get("cc", []))
        assert {t["type"] for t in event["tag"]} <= {"Mention", "Hashtag"}
        locations = event["location"]
        for location in locations if isinstance(locations, list) else [locations]:
            assert location["name"]
        assert event["eventStatus"] in _GANCIO_EVENT_STATUSES
        assert event["published"].endswith("Z")
        assert event["updated"].endswith("Z")
        assert event["attachment"] == _EVENT_AP["attachment"]
        # Mastodon shows the summary, which tells when and where; the content
        # stays the description, as event software reads it
        assert event["summary"] == _EVENT_AP["summary"]
        assert event["content"] == _EVENT_AP["content"]


@pytest.mark.django_db
def test_event_carries_no_emoji_tag(identity: Identity, config_system):
    """Gancio drops an Event with a tag other than a Mention or a Hashtag, so
    an Event post leaves out the Emoji tags that a Note carries."""
    emoji = Emoji.by_ap_tag(
        identity.domain,
        {
            "icon": {
                "type": "Image",
                "url": "https://example.com/emoji/custom/party.png",
                "mediaType": "image/png",
            },
            "id": "https://example.com/emoji/custom/party.png",
            "name": ":party:",
            "type": "Emoji",
            "updated": "1970-01-01T00:00:00Z",
        },
        create=True,
    )
    post = Post.create_local(author=identity, content="<p>Book club :party:</p>")
    post.emojis.add(emoji)
    assert "Emoji" in {t["type"] for t in post.to_ap()["tag"]}
    post.type = Post.Types.event
    post.type_data = {"object": {"type": "Event", "name": "Book club"}}
    post.hashtags = ["books"]
    post.save()
    tags = post.to_ap()["tag"]
    assert {t["type"] for t in tags} == {"Hashtag"}
    for document in (post.to_create_ap(), post.to_update_ap()):
        event = canonicalise(copy.deepcopy(document), include_security=True)["object"]
        assert {t["type"] for t in event["tag"]} == {"Hashtag"}


@pytest.mark.django_db
@pytest.mark.parametrize("trusted", [None, False, True])
def test_peer_event_is_stored_as_neodb_reads_it(
    identity: Identity, remote_identity: Identity, config_system, monkeypatch, trusted
):
    """The Event of a NeoDB peer, read as delivered (plain keys) or
    canonicalised as a relayed copy is, keeps in type_data the keys that the
    NeoDB mirror reads: times, zone, flags, status and the place URLs."""
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )
    local = Post.create_local(author=identity, content="<p>Book club</p>")
    local.type = Post.Types.event
    local.type_data = {"object": _EVENT_AP}
    local.save()
    wire = canonicalise(copy.deepcopy(local.to_create_ap()), include_security=True)
    if trusted is not None:
        wire = canonicalise(copy.deepcopy(wire), outbound=False, trusted=trusted)
    obj = dict(
        wire["object"],
        id="https://remote.test/events/9",
        attributedTo=remote_identity.actor_uri,
    )
    post = Post.by_ap(obj, create=True)
    assert post.type == Post.Types.event
    assert post.type_data is not None
    stored = post.type_data["object"]
    for key in (
        "startTime",
        "endTime",
        "timezone",
        "isAllDayEvent",
        "displayEndTime",
        "eventStatus",
        "ical:status",
        "location",
    ):
        assert stored[key] == _EVENT_AP[key], key
    assert stored["location"][0]["id"] == _PLACE_URL
    assert stored["location"][0]["alsoKnownAs"] == (
        "https://www.openstreetmap.org/node/1"
    )


@pytest.mark.django_db
def test_event_address_stays_undefined_outside_a_location(config_system):
    """The trusted context gives address its Schema.org IRI within a location
    only."""
    document = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": "https://remote.test/notes/1",
        "type": "Note",
        "address": "Somewhere",
        "timezone": "Europe/Rome",
    }
    received = canonicalise(document, outbound=False, trusted=True)
    assert "address" not in received
    assert "timezone" not in received
