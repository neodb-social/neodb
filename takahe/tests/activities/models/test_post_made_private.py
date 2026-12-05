from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.utils import timezone

from activities.models import (
    FanOut,
    Post,
    PostInteraction,
    PostStates,
    QuoteAuthorization,
    TimelineEvent,
)
from activities.models.fan_out import FanOutStates
from activities.services import PostService
from core.signatures import LDSignature
from users.models import Bookmark, Follow, FollowStates


def _public_post(author) -> Post:
    post = Post.create_local(author=author, content="Hello", visibility=0)
    Post.objects.filter(pk=post.pk).update(state=str(PostStates.fanned_out))
    return Post.objects.get(pk=post.pk)


def _narrow(post: Post) -> Post:
    """What NeoDB does before the stator runs."""
    Post.objects.filter(pk=post.pk).update(
        visibility=Post.Visibilities.mentioned,
        state=str(PostStates.made_private),
        state_changed=timezone.now(),
        state_next_attempt=None,
        state_locked_until=None,
    )
    return Post.objects.get(pk=post.pk)


@pytest.fixture
def follower(remote_identity, identity):
    Follow.objects.create(
        source=remote_identity, target=identity, state=str(FollowStates.accepted)
    )
    return remote_identity


@pytest.mark.django_db
def test_retraction_reaches_old_audience_with_signed_tombstone(
    identity, follower, remote_identity2, keypair, config_system
):
    post = _public_post(identity)
    remote_identity2.inbox_uri = "https://remote2.test/inbox/"
    remote_identity2.save()
    PostInteraction.objects.create(
        identity=remote_identity2, post=post, type="like", state="fanned_out"
    )
    post.mentions.add(remote_identity2)
    post = _narrow(post)

    assert PostStates.handle_made_private(post) == PostStates.retracted

    fan_outs = FanOut.objects.filter(subject_post=post, type="post_deleted")
    assert {f.identity_id for f in fan_outs} == {follower.pk, remote_identity2.pk}
    document = fan_outs.first().subject_document
    assert document["type"] == "Delete"
    assert document["actor"] == identity.actor_uri
    assert document["object"] == {"id": post.object_uri, "type": "Tombstone"}
    LDSignature.verify_signature(document, keypair["public_key"])
    post.refresh_from_db()
    assert not post.mentions.exists()
    assert post.get_targets() == {identity}


@pytest.mark.django_db
def test_retraction_skips_pending_create_and_update(identity, follower, config_system):
    post = _public_post(identity)
    pending = FanOut.objects.create(
        identity=follower, type="post", subject_post=post, state="new"
    )
    sent = FanOut.objects.create(
        identity=follower, type="post_edited", subject_post=post, state="sent"
    )
    PostStates.handle_made_private(_narrow(post))
    pending.refresh_from_db()
    sent.refresh_from_db()
    assert pending.state == str(FanOutStates.skipped)
    assert sent.state == str(FanOutStates.sent)


@pytest.mark.django_db
def test_retraction_waits_for_a_delivery_in_flight(identity, follower, config_system):
    post = _public_post(identity)
    sending = FanOut.objects.create(
        identity=follower,
        type="post",
        subject_post=post,
        state="new",
        state_locked_until=timezone.now() + timedelta(minutes=5),
    )
    post = _narrow(post)

    assert PostStates.handle_made_private(post) is None

    sending.refresh_from_db()
    assert sending.state == str(FanOutStates.new)
    assert not FanOut.objects.filter(subject_post=post, type="post_deleted").exists()

    FanOut.objects.filter(pk=sending.pk).update(state="sent", state_locked_until=None)
    assert PostStates.handle_made_private(post) == PostStates.retracted
    assert FanOut.objects.filter(subject_post=post, type="post_deleted").exists()


@pytest.mark.django_db
def test_retraction_keeps_an_edit_made_meanwhile(identity, config_system):
    stale = _narrow(_public_post(identity))
    Post.objects.filter(pk=stale.pk).update(content="<p>Edited</p>")

    PostStates.handle_made_private(stale)

    assert Post.objects.get(pk=stale.pk).content == "<p>Edited</p>"


@pytest.mark.django_db
def test_quote_shows_a_narrowed_post_to_its_author_only(
    identity, other_identity, config_system
):
    original = _public_post(identity)
    quote = Post.create_local(author=other_identity, content="Look", quote=original)
    assert quote.to_mastodon_json()["quote"]["quoted_status"]["id"] == str(original.pk)

    _narrow(original)

    assert quote.to_mastodon_json()["quote"] is None
    assert quote.to_mastodon_json(identity=other_identity)["quote"] is None
    own = quote.to_mastodon_json(identity=identity)["quote"]
    assert own["quoted_status"]["id"] == str(original.pk)


@pytest.mark.django_db
def test_retraction_clears_other_people_and_keeps_author(
    identity, other_identity, config_system
):
    post = _public_post(identity)
    TimelineEvent.add_post(identity, post)
    TimelineEvent.add_post(other_identity, post)
    Bookmark.objects.create(identity=identity, post=post)
    Bookmark.objects.create(identity=other_identity, post=post)
    boost = PostInteraction.objects.create(
        identity=other_identity, post=post, type="boost", state="fanned_out"
    )
    pin = PostInteraction.objects.create(
        identity=identity, post=post, type="pin", state="fanned_out"
    )
    like = PostInteraction.objects.create(
        identity=other_identity, post=post, type="like", state="fanned_out"
    )
    QuoteAuthorization.objects.create(
        target_post=post, interacting_object_uri="https://remote.test/q/1"
    )

    PostStates.handle_made_private(_narrow(post))

    assert list(
        TimelineEvent.objects.filter(subject_post=post).values_list(
            "identity_id", flat=True
        )
    ) == [identity.pk]
    assert list(
        Bookmark.objects.filter(post=post).values_list("identity_id", flat=True)
    ) == [identity.pk]
    for interaction in (boost, pin):
        interaction.refresh_from_db()
        assert interaction.state == "undone"
    like.refresh_from_db()
    assert like.state == "fanned_out"
    assert not QuoteAuthorization.objects.filter(target_post=post).exists()


@pytest.mark.django_db
def test_followers_only_post_is_retracted_from_followers(
    identity, follower, config_system
):
    post = _public_post(identity)
    Post.objects.filter(pk=post.pk).update(visibility=Post.Visibilities.followers)
    PostStates.handle_made_private(_narrow(post))
    assert FanOut.objects.filter(
        subject_post=post, type="post_deleted", identity=follower
    ).exists()


@pytest.mark.django_db
def test_delivery_sends_stored_document(identity, follower, config_system):
    post = _narrow(_public_post(identity))
    fan_out = FanOut.objects.create(
        identity=follower,
        type="post_deleted",
        subject_post=post,
        subject_document={"type": "Delete", "id": "stored"},
    )
    with patch.object(FanOutStates, "_deliver", return_value=None) as deliver:
        FanOutStates.handle_new(fan_out)
    assert deliver.call_args.args[2] == {"type": "Delete", "id": "stored"}


@pytest.mark.django_db
def test_stator_runs_retraction(identity, follower, stator):
    post = _narrow(_public_post(identity))
    stator.run_single_cycle()
    post.refresh_from_db()
    assert post.state == str(PostStates.retracted)
    assert post.visibility == Post.Visibilities.mentioned
    assert FanOut.objects.filter(subject_post=post, type="post_deleted").exists()


@pytest.mark.django_db
def test_streaming_delete_is_routed_as_public_and_spares_author(
    identity, other_identity, config_system, monkeypatch
):
    monkeypatch.setattr(settings.SETUP, "STREAMING_ENABLED", True)
    post = _public_post(identity)
    TimelineEvent.add_post(identity, post)
    TimelineEvent.add_post(other_identity, post)
    with patch("api.streaming_events.publish_many") as messages:
        PostStates.handle_made_private(_narrow(post))
    delete_call, update_call = (dict(c.args[0]) for c in messages.call_args_list)
    assert delete_call["posts"]["visibility"] == Post.Visibilities.public
    assert delete_call[f"user:{other_identity.pk}"]["kind"] == "delete"
    assert f"user:{identity.pk}" not in delete_call
    assert update_call[f"user:{identity.pk}"]["kind"] == "user_post"
    assert f"user:{other_identity.pk}" not in update_call


@pytest.mark.django_db
def test_edit_keeps_pending_retraction(identity, config_system, monkeypatch):
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )
    post = _narrow(_public_post(identity))

    post.edit_local(content="Edited")

    post.refresh_from_db()
    assert post.state == str(PostStates.made_private)
    assert "Edited" in post.content


@pytest.mark.django_db
def test_edit_adds_no_one_to_a_narrowed_post(
    identity, remote_identity, config_system, monkeypatch
):
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )
    post = _narrow(_public_post(identity))
    Post.objects.filter(pk=post.pk).update(state=str(PostStates.retracted))
    post.refresh_from_db()

    post.edit_local(content="Hello @test@remote.test")

    assert not post.mentions.exists()
    shared = _public_post(identity)
    shared.edit_local(content="Hello @test@remote.test")
    assert list(shared.mentions.all()) == [remote_identity]


@pytest.mark.django_db
def test_edit_after_retraction_reaches_no_parent_author(
    identity, remote_identity, config_system, monkeypatch
):
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )
    parent = Post.objects.create(
        content="<p>Parent</p>",
        author=remote_identity,
        local=False,
        object_uri="https://remote.test/posts/1/",
    )
    reply = Post.create_local(
        author=identity, content="Reply", visibility=0, reply_to=parent
    )
    Post.objects.filter(pk=reply.pk).update(state=str(PostStates.fanned_out))
    reply = _narrow(reply)
    reply.transition_perform(PostStates.handle_made_private(reply))
    reply.refresh_from_db()
    assert remote_identity in reply.get_targets()

    reply.edit_local(content="Edited")

    reply.refresh_from_db()
    assert reply.state == str(PostStates.retracted)


@pytest.mark.django_db
def test_edit_of_a_copy_loaded_before_narrowing_keeps_it(
    identity, config_system, monkeypatch
):
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )
    stale = _public_post(identity)
    _narrow(stale)

    stale.edit_local(content="Edited")

    post = Post.objects.get(pk=stale.pk)
    assert post.visibility == Post.Visibilities.mentioned
    assert post.state == str(PostStates.made_private)
    assert "Edited" in post.content


@pytest.mark.django_db
def test_api_delete_sends_pending_retraction_first(
    identity, follower, config_system, monkeypatch
):
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: None})(),
    )
    post = _narrow(_public_post(identity))
    FanOut.objects.create(
        identity=follower,
        type="post",
        subject_post=post,
        state="new",
        state_locked_until=timezone.now() + timedelta(minutes=5),
    )

    PostService(post).delete()

    post.refresh_from_db()
    assert post.state == str(PostStates.deleted)
    retraction = FanOut.objects.get(subject_post=post, type="post_deleted")
    assert retraction.identity_id == follower.pk
    assert retraction.subject_document["type"] == "Delete"
