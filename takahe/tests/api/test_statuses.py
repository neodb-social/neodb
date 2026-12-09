import datetime
import hashlib

import pytest
from django.core.cache import cache
from django.utils import timezone

from activities.models import (
    Post,
    PostAttachment,
    PostAttachmentStates,
    PostInteraction,
    ScheduledStatus,
)
from users.models import Follow


@pytest.mark.django_db
def test_post_status(api_client, identity):
    """
    Tests posting, editing and deleting a status
    """
    # Create media attachment
    attachment = PostAttachment.objects.create(
        mimetype="image/webp",
        name=None,
        state=PostAttachmentStates.fetched,
        author=identity,
    )
    # Post new one
    response = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={
            "status": "Hello, world!",
            "visibility": "unlisted",
            "media_ids": [str(attachment.pk)],
        },
    ).json()
    assert response["content"] == "<p>Hello, world!</p>"
    assert response["visibility"] == "unlisted"
    assert response["media_attachments"][0]["description"] is None
    status_id = response["id"]
    # Retrieve "source" version an edit would use
    response = api_client.get(f"/api/v1/statuses/{status_id}/source").json()
    assert response["text"] == "Hello, world!"
    # Post an edit
    response = api_client.put(
        f"/api/v1/statuses/{status_id}",
        content_type="application/json",
        data={
            "status": "Hello, world! Again!",
            "media_ids": [str(attachment.pk)],
            "media_attributes": [
                {"id": str(attachment.pk), "description": "the alt text"},
            ],
        },
    ).json()
    # Check it stuck
    response = api_client.get(f"/api/v1/statuses/{status_id}").json()
    assert response["content"] == "<p>Hello, world! Again!</p>"
    assert response["media_attachments"][0]["description"] == "the alt text"
    # Delete it
    response = api_client.delete(f"/api/v1/statuses/{status_id}")
    assert response.status_code == 200
    # Check it's gone
    response = api_client.get(f"/api/v1/statuses/{status_id}")
    assert response.status_code == 404


@pytest.mark.django_db
def test_post_statusless(api_client, identity):
    """
    Tests we can post with media but no status
    """
    # Create media attachment
    attachment = PostAttachment.objects.create(
        mimetype="image/webp",
        name=None,
        state=PostAttachmentStates.fetched,
        author=identity,
    )
    # Post new one
    response = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={
            "media_ids": [str(attachment.pk)],
        },
    )
    assert 200 <= response.status_code < 300
    body = response.json()
    assert body["content"] == "<p></p>"
    assert body["media_attachments"][0]["description"] is None


@pytest.mark.django_db
def test_mention_format(api_client, identity, remote_identity):
    """
    Ensures mentions work, and only have one link around them.
    """
    # Make a local post and check it
    response = api_client.post(
        "/api/v1/statuses",
        data={
            "status": "Hello, @test!",
            "visibility": "unlisted",
        },
    ).json()
    assert (
        response["content"]
        == '<p>Hello, <span class="h-card"><a href="https://example.com/@test/" class="u-url mention" rel="nofollow noopener noreferrer" target="_blank">@<span>test</span></a></span>!</p>'
    )
    assert response["visibility"] == "unlisted"

    # Make a remote post and check it
    post = Post.objects.create(
        local=False,
        author=remote_identity,
        content='<p>Hey <a href="https://example.com/@test/" class="u-url mention" rel="nofollow">@test</a></p>',
        object_uri="https://remote.test/status/12345",
    )
    post.mentions.add(identity)
    response = api_client.get(
        f"/api/v1/statuses/{post.id}",
    ).json()
    assert (
        response["text"]
        == '<p>Hey <span class="h-card"><a href="https://example.com/@test/" class="u-url mention" rel="nofollow noopener noreferrer" target="_blank">@<span>test</span></a></span></p>'
    )


@pytest.mark.django_db
def test_post_question_status(api_client):
    response = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={
            "status": "Hello, world!",
            "poll": {
                "options": ["Option 1", "Option 2"],
                "expires_in": 300,
            },
        },
    ).json()

    assert response["poll"]["id"] == response["id"]
    assert response["poll"]["options"] == [
        {"title": "Option 1", "votes_count": 0},
        {"title": "Option 2", "votes_count": 0},
    ]
    assert not response["poll"]["expired"]
    assert not response["poll"]["multiple"]


@pytest.mark.django_db
def test_question_format(api_client, remote_identity):
    """
    Ensures incoming questions are property parsed.
    """
    # Make a remote question post and check it
    post = Post.objects.create(
        local=False,
        author=remote_identity,
        content="<p>Test Question</p>",
        object_uri="https://remote.test/status/123456",
        type=Post.Types.question,
        type_data={
            "type": "Question",
            "mode": "oneOf",
            "options": [
                {"name": "Option 1", "type": "Note", "votes": 10},
                {"name": "Option 2", "type": "Note", "votes": 20},
            ],
            "voter_count": 30,
            "end_time": "2022-01-01T23:04:45+00:00",
        },
    )
    response = api_client.get(f"/api/v1/statuses/{post.id}").json()
    assert response["text"] == "<p>Test Question</p>"
    assert response["poll"] == {
        "id": str(post.id),
        "expires_at": "2022-01-01T23:04:45.000Z",
        "expired": True,
        "multiple": False,
        "votes_count": 30,
        "voters_count": 30,
        "voted": False,
        "own_votes": [],
        "options": [
            {"title": "Option 1", "votes_count": 10},
            {"title": "Option 2", "votes_count": 20},
        ],
        "emojis": [],
    }


@pytest.mark.django_db
def test_content_link(api_client, identity, remote_identity):
    """
    Ensures mentions work, and only have one link around them.
    """
    # Make a local post and check it
    response = api_client.post(
        "/api/v1/statuses",
        data={
            "status": "Takahē - return to the wild - https://www.youtube.com/watch?v=IG423K3pmQI",
        },
    ).json()

    assert (
        response["content"]
        == '<p>Takahē - return to the wild - <a href="https://www.youtube.com/watch?v=IG423K3pmQI" rel="nofollow" class="ellipsis" title="www.youtube.com/watch?v=IG423K3pmQI"><span class="invisible">https://</span><span class="ellipsis">www.youtube.com/watch?v=IG423K</span><span class="invisible">3pmQI</span></a></p>'
    )


@pytest.mark.django_db
def test_post_status_with_quote(api_client, identity):
    """Creating a status with quoted_status_id."""
    original = Post.create_local(author=identity, content="Original post")
    response = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={
            "status": "Quoting this",
            "quoted_status_id": str(original.pk),
        },
    ).json()
    assert response["quote"] is not None
    assert response["quote"]["state"] == "accepted"
    assert response["quote"]["quoted_status"]["id"] == str(original.pk)


@pytest.mark.django_db
def test_post_status_trailing_url_is_not_a_quote(api_client, identity):
    """A trailing post URL stays plain text; quoting is explicit only."""
    original = Post.create_local(author=identity, content="Original post")
    status_id = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={"status": f"Look at this\n{original.object_uri}"},
    ).json()["id"]
    response = api_client.get(f"/api/v1/statuses/{status_id}").json()
    assert response["quote"] is None
    assert (
        original.object_uri
        in api_client.get(f"/api/v1/statuses/{status_id}/source").json()["text"]
    )


@pytest.mark.django_db
def test_post_status_with_unknown_quote_id(api_client, identity):
    """An unresolvable quoted_status_id is an error, not a silent no-op."""
    response = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={"status": "Quoting nothing", "quoted_status_id": "123456789"},
    )
    assert response.status_code == 404


@pytest.mark.django_db
def test_get_quotes_of_status(api_client, identity):
    """List quotes of a status."""
    original = Post.create_local(author=identity, content="Original post")
    quote = Post.create_local(author=identity, content="My quote", quote=original)
    response = api_client.get(f"/api/v1/statuses/{original.pk}/quotes").json()
    assert len(response) == 1
    assert response[0]["id"] == str(quote.pk)


@pytest.mark.django_db
def test_reply_to_invisible_post(api_client, identity, other_identity, config_system):
    hidden = Post.create_local(
        author=other_identity,
        content="Followers only",
        visibility=Post.Visibilities.followers,
    )
    response = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={"status": "Reply", "in_reply_to_id": str(hidden.pk)},
    )
    assert response.status_code == 404
    assert not Post.objects.filter(in_reply_to=hidden.object_uri).exists()

    visible = Post.create_local(author=other_identity, content="Public")
    response = api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={"status": "Reply", "in_reply_to_id": str(visible.pk)},
    )
    assert response.status_code == 200
    assert response.json()["in_reply_to_id"] == str(visible.pk)


@pytest.mark.django_db
def test_reblog_requires_public_visibility(
    api_client, identity, other_identity, config_system
):
    # Following makes the followers-only post visible, so the refusal is
    # what blocks the boost, not the lookup.
    Follow.objects.create(source=identity, target=other_identity, state="accepted")
    private = Post.create_local(
        author=other_identity,
        content="Followers only",
        visibility=Post.Visibilities.followers,
    )
    assert api_client.get(f"/api/v1/statuses/{private.pk}").status_code == 200
    response = api_client.post(f"/api/v1/statuses/{private.pk}/reblog")
    assert response.status_code == 403
    assert not PostInteraction.objects.filter(
        post=private, type=PostInteraction.Types.boost
    ).exists()

    own = Post.create_local(
        author=identity, content="Mine", visibility=Post.Visibilities.followers
    )
    response = api_client.post(f"/api/v1/statuses/{own.pk}/reblog")
    assert response.status_code == 200

    public = Post.create_local(author=other_identity, content="Public")
    response = api_client.post(f"/api/v1/statuses/{public.pk}/reblog")
    assert response.status_code == 200
    assert response.json()["reblogged"] is True


def _post_with_key(api_client, key: str, **data):
    return api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data=data,
        headers={"Idempotency-Key": key},
    )


@pytest.mark.django_db
def test_post_status_idempotency_key_returns_first_status(api_client, identity):
    first = _post_with_key(api_client, "key-1", status="Posted once")
    assert first.status_code == 200
    again = _post_with_key(api_client, "key-1", status="Posted once")
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert Post.objects.filter(author=identity).count() == 1
    # with a new key, or with none, every request posts
    _post_with_key(api_client, "key-2", status="Posted once")
    api_client.post(
        "/api/v1/statuses",
        content_type="application/json",
        data={"status": "Posted once"},
    )
    assert Post.objects.filter(author=identity).count() == 3


@pytest.mark.django_db
def test_post_status_idempotency_key_returns_first_scheduled(api_client, identity):
    when = (timezone.now() + datetime.timedelta(days=1)).isoformat()
    first = _post_with_key(api_client, "key-1", status="Later", scheduled_at=when)
    again = _post_with_key(api_client, "key-1", status="Later", scheduled_at=when)
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert ScheduledStatus.objects.filter(author=identity).count() == 1


@pytest.mark.django_db
def test_post_status_idempotency_key_released_on_error(api_client, identity):
    assert _post_with_key(api_client, "key-1", status="").status_code == 400
    response = _post_with_key(api_client, "key-1", status="Second try")
    assert response.status_code == 200
    assert Post.objects.filter(author=identity).count() == 1


@pytest.mark.django_db
def test_post_status_idempotency_key_in_progress(api_client, identity):
    digest = hashlib.sha256(b"key-1").hexdigest()
    cache.set(f"idempotency:status:{identity.pk}:{digest}", "", timeout=60)
    response = _post_with_key(api_client, "key-1", status="Racing")
    assert response.status_code == 409
    assert not Post.objects.filter(author=identity).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("post_type", ["Article", "Event"])
def test_neodb_object_post_is_not_edited(api_client, identity, post_type):
    """The text of an article or event post is made from its NeoDB piece, so
    an edit here would be lost or would corrupt the object."""
    post = Post.create_local(author=identity, content="Book club")
    content = post.content
    post.type = post_type
    post.type_data = {"object": {"type": post_type, "name": "Book club"}}
    post.save()
    response = api_client.put(
        f"/api/v1/statuses/{post.pk}",
        content_type="application/json",
        data={"status": "changed"},
    )
    assert response.status_code == 422
    post.refresh_from_db()
    assert post.content == content
