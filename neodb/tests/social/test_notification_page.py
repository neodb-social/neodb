import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from catalog.models import Movie, Place
from journal.models import Checkin, Event, Mark, ShelfType
from takahe.models import Post, TimelineEvent
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")


def _member(username: str) -> tuple[User, Client]:
    user = User.register(email=f"{username}@example.com", username=username)
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return user, client


def test_notification_page_header_and_filters():
    _, client = _member("notified")
    content = client.get(reverse("social:notification")).content.decode()

    assert 'class="dc-mh"' in content
    assert '<a class="on" aria-current="page">All</a>' in content
    assert f'href="{reverse("social:notification")}?type=mention"' in content
    assert f'href="{reverse("social:notification")}?type=follow"' in content
    # the same two column shell and sidebar the feed page uses
    assert "dc-column" not in content
    assert 'class="grid__main"' in content
    assert "grid__aside" in content

    content = client.get(
        reverse("social:notification") + "?type=follow"
    ).content.decode()
    assert '<a class="on" aria-current="page">Follows</a>' in content


def test_follow_notification_renders_as_card():
    user, client = _member("followee")
    follower = User.register(email="follower@example.com", username="follower")
    TimelineEvent.objects.create(
        identity_id=user.identity.pk,
        type=TimelineEvent.Types.followed,
        subject_identity_id=follower.identity.pk,
    )

    content = client.get(reverse("social:events")).content.decode()

    assert 'class="activity dc-surface dc-notice unread"' in content
    assert "followed you" in content
    assert "follower" in content


def test_feed_page_carries_the_profile_sidebar():
    user, client = _member("columnist")
    content = client.get(reverse("social:feed")).content.decode()

    # the same two column shell and sidebar the member's own page uses
    assert 'class="feed-page nav-page-feed"' in content
    assert "dc-column" not in content
    assert "grid__main" in content
    assert "grid__aside" in content
    assert user.identity.display_name is not None
    assert user.identity.display_name in content
    assert "Current targets" in content


def _post_by(author: User, text: str, reply_to: Post | None = None) -> Post:
    return Post.objects.create(
        author=author.identity.takahe_identity,
        local=True,
        object_uri=f"https://example.com/objects/{author.username}",
        content=f"<p>{text}</p>",
        visibility=Post.Visibilities.public,
        state="fanned_out",
        in_reply_to=reply_to.object_uri if reply_to else None,
    )


def test_post_author_handle_shows_in_timeline_and_notifications():
    user, client = _member("handleviewer")
    fan = User.register(email="handlefan@example.com", username="handlefan")
    post = _post_by(user, "handle post")
    reply = _post_by(fan, "fan reply", reply_to=post)
    TimelineEvent.objects.create(
        identity_id=user.identity.pk,
        type=TimelineEvent.Types.post,
        subject_post=post,
        subject_identity_id=user.identity.pk,
    )
    TimelineEvent.objects.create(
        identity_id=user.identity.pk,
        type=TimelineEvent.Types.liked,
        subject_post=post,
        subject_identity_id=fan.identity.pk,
    )
    TimelineEvent.objects.create(
        identity_id=user.identity.pk,
        type=TimelineEvent.Types.mentioned,
        subject_post=reply,
        subject_identity_id=fan.identity.pk,
    )
    handle_line = f'<div class="post_handle">@{post.author.handle}</div>'

    feed = client.get(reverse("social:data")).content.decode()
    assert "handle post" in feed
    assert handle_line in feed

    # the actor gets the handle inline; the viewer's own posts do not
    notifications = client.get(reverse("social:events")).content.decode()
    assert "liked your post" in notifications
    assert "fan reply" in notifications
    assert (
        f'<span class="post_handle">@{fan.identity.full_handle}</span>' in notifications
    )
    # the reply is by the actor, so its own byline would repeat the line above
    assert f'<div class="post_handle">@{reply.author.handle}</div>' not in notifications
    assert handle_line not in notifications

    single = client.get(f"/@{user.username}/posts/{post.pk}/").content.decode()
    assert "handle post" in single
    assert "post_handle" not in single


def _notify(user: User, actor: User, typ: str, post: Post) -> None:
    TimelineEvent.objects.create(
        identity_id=user.identity.pk,
        type=typ,
        subject_post=post,
        subject_identity_id=actor.identity.pk,
    )


def test_checkin_notifications():
    user, client = _member("visitor")
    fan = User.register(email="checkinfan@example.com", username="checkinfan")
    place = Place.objects.create(localized_title=[{"lang": "en", "text": "Rex"}])
    checkin = Checkin.check_in(user.identity, place, "Front row")
    post = checkin.latest_post
    assert post is not None
    _notify(user, fan, TimelineEvent.Types.liked, post)
    _notify(user, fan, TimelineEvent.Types.boosted, post)
    reply = _post_by(fan, "nice seat", reply_to=post)
    _notify(user, fan, TimelineEvent.Types.mentioned, reply)

    r = client.get(reverse("social:events"))
    assert r.status_code == 200
    content = r.content.decode()
    for action in ("liked", "boosted", "replied to"):
        assert f"{action} your check-in at" in content
    assert content.count(place.url) >= 3
    assert "Front row" in content
    assert "nice seat" in content


def test_mark_with_checkin_notification_is_of_the_mark():
    user, client = _member("markvisitor")
    fan = User.register(email="markfan@example.com", username="markfan")
    place = Place.objects.create(localized_title=[{"lang": "en", "text": "AMC"}])
    movie = Movie.objects.create(localized_title=[{"lang": "en", "text": "Dune"}])
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "great", None, [], 0, place=place
    )
    member = Mark(user.identity, movie).shelfmember
    assert member is not None
    post = member.latest_post
    assert post is not None
    assert Checkin.objects.get(owner=user.identity).latest_post_id == post.pk
    _notify(user, fan, TimelineEvent.Types.liked, post)

    content = client.get(reverse("social:events")).content.decode()
    assert "liked your mark on" in content
    assert "your check-in" not in content


def test_event_notifications():
    user, client = _member("organizer")
    fan = User.register(email="eventfan@example.com", username="eventfan")
    event = Event.update_local_event(
        user.identity, title="Film night", start_time=timezone.now(), timezone="UTC"
    )
    post = event.latest_post
    assert post is not None
    _notify(user, fan, TimelineEvent.Types.liked, post)
    _notify(user, fan, TimelineEvent.Types.boosted, post)
    reply = _post_by(fan, "count me in", reply_to=post)
    _notify(user, fan, TimelineEvent.Types.mentioned, reply)

    r = client.get(reverse("social:events"))
    assert r.status_code == 200
    content = r.content.decode()
    for action in ("liked", "boosted", "replied to"):
        assert f"{action} your event" in content
    assert content.count(event.url) >= 3
    assert "count me in" in content
