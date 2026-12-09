from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from lxml import html

from catalog.models import Edition, Place
from journal.models import (
    Checkin,
    Event,
    Collection,
    Comment,
    Mark,
    Piece,
    Rating,
    Review,
    ShelfMember,
    ShelfType,
    make_post_private,
)
from takahe.models import Post
from takahe.utils import Takahe, delete_posts_later
from tests.conftest import FakeQueue, latest_post, mark_member, settle_posts
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")


def _post(
    user: User, content: str = "hello", visibility=Takahe.Visibilities.public
) -> Post:
    post = Takahe.post(user.identity.pk, content, visibility)
    assert post
    settle_posts(user.identity.pk)
    return post


@pytest.fixture
def user():
    return User.register(email="private@example.com", username="privateer")


@pytest.fixture
def book():
    return Edition.objects.create(title="Private Book")


@pytest.fixture
def withdrawn(monkeypatch) -> list[int]:
    pks: list[int] = []
    monkeypatch.setattr(Piece, "withdraw_crossposts", lambda self: pks.append(self.pk))
    return pks


def _two_mark_posts(user, book) -> tuple[ShelfMember, Post, Post]:
    mark = Mark(user.identity, book)
    mark.update(ShelfType.WISHLIST, "want it", None, [], 0)
    mark.update(ShelfType.COMPLETE, "loved it", 8, [], 0)
    settle_posts(user.identity.pk)
    member = mark_member(user, book)
    latest = latest_post(member)
    older = Post.objects.filter(author_id=user.identity.pk).exclude(pk=latest.pk).get()
    return member, latest, older


def test_mark_goes_private_with_its_siblings_and_earlier_posts(user, book):
    member, latest, older = _two_mark_posts(user, book)
    post_ids = {latest.pk, older.pk}

    changed, narrowed = member.make_private()

    assert changed
    assert set(narrowed) == post_ids
    assert Post.objects.filter(author_id=user.identity.pk).count() == 2
    for post in Post.objects.filter(pk__in=post_ids):
        assert post.visibility == Takahe.Visibilities.mentioned
        assert post.state == "made_private"
    member.refresh_from_db()
    assert member.visibility == 2
    assert Comment.objects.get(owner=user.identity, item=book).visibility == 2
    assert Rating.objects.get(owner=user.identity, item=book).visibility == 2
    assert member.make_private() == (False, [])


def test_a_comment_post_makes_the_whole_mark_private(user, book):
    Mark(user.identity, book).update(ShelfType.COMPLETE, "fine", 6, [], 0)
    settle_posts(user.identity.pk)
    member = mark_member(user, book)
    post = latest_post(member)

    assert make_post_private(post) == [post.pk]
    member.refresh_from_db()
    assert member.visibility == 2
    assert Rating.objects.get(owner=user.identity, item=book).visibility == 2


def test_a_post_still_being_delivered_is_left_alone(user, book, withdrawn):
    Mark(user.identity, book).update(ShelfType.COMPLETE, "fine", None, [], 0)
    member = mark_member(user, book)
    post = latest_post(member)
    Post.objects.filter(pk=post.pk).update(state="new")

    assert make_post_private(post, withdraw_crossposts=True) == []
    post.refresh_from_db()
    assert post.visibility == Takahe.Visibilities.public
    member.refresh_from_db()
    assert member.visibility == 0
    assert withdrawn == []


def test_an_edit_begun_after_the_check_keeps_the_piece_public(user, book, monkeypatch):
    member, latest, older = _two_mark_posts(user, book)
    monkeypatch.setattr(Takahe, "posts_in_delivery", staticmethod(lambda pks: False))
    Post.objects.filter(pk=latest.pk).update(state="edited")

    assert member.make_private() == (False, [older.pk])

    member.refresh_from_db()
    assert member.visibility == 0
    assert Post.objects.get(pk=latest.pk).visibility == Takahe.Visibilities.public


def test_an_older_post_begun_after_the_check_does_not_hold_the_piece(
    user, book, monkeypatch
):
    member, latest, older = _two_mark_posts(user, book)
    monkeypatch.setattr(Takahe, "posts_in_delivery", staticmethod(lambda pks: False))
    Post.objects.filter(pk=older.pk).update(state="edited")

    assert member.make_private() == (True, [latest.pk])

    member.refresh_from_db()
    assert member.visibility == 2
    assert Post.objects.get(pk=older.pk).visibility == Takahe.Visibilities.public


def test_plain_post_goes_private_alone(user):
    post = _post(user, visibility=Takahe.Visibilities.followers)
    other = _post(user, "still public")

    assert make_post_private(post) == [post.pk]
    post.refresh_from_db()
    other.refresh_from_db()
    assert post.visibility == Takahe.Visibilities.mentioned
    assert other.visibility == Takahe.Visibilities.public


def test_only_the_author_posts_are_narrowed(user):
    post = _post(user)
    assert Takahe.make_posts_private([post.pk], user.identity.pk + 1) == []


def test_withdraw_removes_crosspost_ids(user, book, monkeypatch):
    withdrawn = []
    monkeypatch.setattr(
        Piece, "delete_crossposts", lambda self: withdrawn.append(dict(self.metadata))
    )
    review = Review.update_item_review(book, user.identity, "Title", "Body", 0)
    assert review
    review.metadata.update(mastodon_id="111", mastodon_url="https://m.test/1")
    review.metadata.update(bluesky_id="at://x", bluesky_cid="c")
    review.save(update_fields=["metadata"], post_when_save=False)
    settle_posts(user.identity.pk)

    review.make_private(withdraw_crossposts=True)

    assert withdrawn and withdrawn[0]["mastodon_id"] == "111"
    review.refresh_from_db()
    assert review.visibility == 2
    for key in ("mastodon_id", "mastodon_url", "bluesky_id", "bluesky_cid"):
        assert key not in review.metadata


def test_editing_a_private_piece_keeps_its_post(user):
    collection = Collection.objects.create(owner=user.identity, title="Mine")
    collection.save(post_when_save=True)
    settle_posts(user.identity.pk)
    post = latest_post(collection)
    collection.make_private()

    collection = Collection.objects.get(pk=collection.pk)
    collection.title = "Renamed"
    collection.save(post_when_save=True)

    latest = latest_post(Collection.objects.get(pk=collection.pk))
    assert latest.pk == post.pk
    assert latest.visibility == Takahe.Visibilities.mentioned


def test_editing_a_private_mark_keeps_its_post(user, book):
    Mark(user.identity, book).update(ShelfType.COMPLETE, "fine", None, [], 0)
    settle_posts(user.identity.pk)
    member = mark_member(user, book)
    post = latest_post(member)
    member.make_private()

    Mark(user.identity, book).update(ShelfType.COMPLETE, "better now", None, [], 2)

    latest = latest_post(mark_member(user, book))
    assert latest.pk == post.pk
    assert latest.visibility == Takahe.Visibilities.mentioned
    assert latest.state == "made_private"
    assert "better now" in latest.content


def test_editing_a_copy_loaded_before_narrowing_keeps_it(user):
    post = _post(user)
    stale = Post.objects.get(pk=post.pk)
    make_post_private(post)

    stale.edit_local("edited", "", "")

    post = Post.objects.get(pk=stale.pk)
    assert post.visibility == Takahe.Visibilities.mentioned
    assert post.state == "made_private"


def test_stats_of_a_copy_loaded_before_narrowing_keep_it(user):
    post = _post(user)
    stale = Post.objects.get(pk=post.pk)
    make_post_private(post)

    stale.calculate_stats()
    stale.calculate_type_data()

    post = Post.objects.get(pk=stale.pk)
    assert post.visibility == Takahe.Visibilities.mentioned
    assert post.state == "made_private"


def _deferred_deletes(queue: FakeQueue) -> list[tuple]:
    return [(f, args) for f, args, _ in queue.jobs if f is delete_posts_later]


def test_delete_waits_for_the_retraction(user, fake_queue):
    post = _post(user)
    other = _post(user, "other")
    make_post_private(post)

    Takahe.delete_posts([post.pk, other.pk])

    assert Post.objects.get(pk=other.pk).state == "deleted"
    assert Post.objects.get(pk=post.pk).state == "made_private"
    [(job, args)] = _deferred_deletes(fake_queue)
    assert args == ([post.pk], 1)
    Post.objects.filter(pk=post.pk).update(state="fanned_out")
    job(*args)
    assert Post.objects.get(pk=post.pk).state == "deleted"
    assert len(_deferred_deletes(fake_queue)) == 1


def test_delete_stops_waiting_after_the_last_attempt(user, fake_queue):
    post = _post(user)
    make_post_private(post)

    Takahe.delete_posts([post.pk], Takahe.RETRACTION_WAIT_ATTEMPTS)

    assert Post.objects.get(pk=post.pk).state == "deleted"
    assert _deferred_deletes(fake_queue) == []


def test_delete_waits_longer_each_time(user, fake_queue):
    post = _post(user)
    make_post_private(post)

    for attempt in (0, 3, 9):
        Takahe.delete_posts([post.pk], attempt)

    delays = [kw["delay"] for f, _, kw in fake_queue.jobs if f is delete_posts_later]
    assert delays == [timedelta(minutes=m) for m in (1, 8, 60)]


def test_making_a_private_piece_public_publishes_a_new_post(user, book, fake_queue):
    review = Review.update_item_review(book, user.identity, "Title", "Body", 0)
    assert review
    settle_posts(user.identity.pk)
    old = latest_post(review)
    review.make_private()
    Post.objects.filter(pk=old.pk).update(state="edited_fanned_out")

    review = Review.update_item_review(book, user.identity, "Title", "Body", 0)
    assert review

    new = latest_post(review)
    assert new.pk != old.pk
    assert new.visibility == Takahe.Visibilities.public
    assert Post.objects.get(pk=old.pk).state == "deleted"
    assert _deferred_deletes(fake_queue) == []


def _menu_links(content: bytes) -> set[str]:
    menus = html.fromstring(content).xpath('//span[@class="post-action-menu"]')
    return {link for menu in menus for link in menu.xpath(".//a/@hx-post")}


@pytest.fixture
def clients(user):
    other = User.register(email="onlooker@example.com", username="onlooker")
    author_client = Client()
    author_client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    other_client = Client()
    other_client.force_login(other, backend="mastodon.auth.OAuth2Backend")
    return author_client, other_client


def test_menu_offers_make_private_on_own_shared_posts(user, clients):
    author_client, other_client = clients
    shared = _post(user, "shared")
    hidden = _post(user, "hidden", Takahe.Visibilities.mentioned)
    url = reverse("journal:user_post_list", kwargs={"user_name": user.identity.handle})
    links = _menu_links(author_client.get(url).content)
    assert reverse("journal:post_make_private", args=[shared.pk]) in links
    assert reverse("journal:post_make_private", args=[hidden.pk]) not in links
    links = _menu_links(other_client.get(url).content)
    assert reverse("journal:post_make_private", args=[shared.pk]) not in links


def test_checkin_post_menu_order(user, clients):
    author_client, other_client = clients
    place = Place.objects.create(localized_title=[{"lang": "en", "text": "Menu Cafe"}])
    checkin = Checkin.check_in(user.identity, place, "menu")
    settle_posts(user.identity.pk)
    url = reverse(
        "journal:post_view", args=[user.identity.handle, checkin.latest_post_id]
    )

    def labels(client: Client) -> list[str]:
        menu = html.fromstring(client.get(url).content).xpath(
            '//span[@class="post-action-menu"]'
        )[0]
        return [" ".join(li.text_content().split()) for li in menu.xpath(".//ul/li")]

    assert labels(author_client) == ["Pin", "Edit", "Make private", "Delete"]
    assert "Make private" not in labels(other_client)


def test_a_checkin_post_makes_the_checkin_private(user):
    place = Place.objects.create(localized_title=[{"lang": "en", "text": "Cafe"}])
    checkin = Checkin.check_in(user.identity, place, "coffee")
    settle_posts(user.identity.pk)
    post = latest_post(checkin)

    assert make_post_private(post) == [post.pk]

    post.refresh_from_db()
    assert post.visibility == Takahe.Visibilities.mentioned
    assert Checkin.objects.get(pk=checkin.pk).visibility == 2
    # the been-there mark that this check-in made would still tell the visit
    assert Mark(user.identity, place).visibility == 2


def test_make_private_view(user, clients):
    author_client, other_client = clients
    post = _post(user)
    url = reverse("journal:post_make_private", args=[post.pk])

    assert other_client.post(url).status_code == 403
    assert author_client.get(url).status_code == 405
    response = author_client.post(url)
    assert response.status_code == 200
    assert "Made private" in response.content.decode()
    post.refresh_from_db()
    assert post.visibility == Takahe.Visibilities.mentioned

    Post.objects.filter(pk=post.pk).update(state="deleted")
    assert author_client.post(url).status_code == 404


def test_make_private_view_asks_to_retry_while_delivering(user, clients):
    author_client, _ = clients
    post = _post(user)
    Post.objects.filter(pk=post.pk).update(state="new")
    response = author_client.post(reverse("journal:post_make_private", args=[post.pk]))
    assert "Try again" in response.content.decode()


def test_make_private_view_withdraws_piece_crossposts(user, book, clients, withdrawn):
    author_client, _ = clients
    review = Review.update_item_review(book, user.identity, "Title", "Body", 0)
    assert review
    settle_posts(user.identity.pk)

    author_client.post(
        reverse("journal:post_make_private", args=[latest_post(review).pk])
    )

    assert withdrawn == [review.pk]
    review.refresh_from_db()
    assert review.visibility == 2


def test_an_event_post_makes_the_event_private(user):
    event = Event.update_local_event(
        user.identity, title="Film night", start_time=timezone.now(), timezone="UTC"
    )
    settle_posts(user.identity.pk)
    post = latest_post(event)

    assert make_post_private(post) == [post.pk]

    post.refresh_from_db()
    assert post.visibility == Takahe.Visibilities.mentioned
    assert Event.objects.get(pk=event.pk).visibility == 2
