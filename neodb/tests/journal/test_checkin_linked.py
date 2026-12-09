from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from catalog.models import Exhibition, Movie, Place
from journal.models import (
    Checkin,
    Mark,
    Review,
    ShelfType,
    make_post_private,
    update_journal_for_merged_item,
)
from journal.models.checkin import MADE_BY_CHECKIN_KEY, UNCHANGED
from journal.models.utils import cleanup_deleted_post, reset_journal_visibility_for_user
from journal.search import JournalIndex
from takahe.models import Post
from takahe.utils import Takahe
from tests.conftest import mark_member, settle_posts
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")


def _obj(post: Post) -> dict:
    post.refresh_from_db()
    assert post.type_data is not None
    return post.type_data["object"]


def _types(post: Post) -> list[str]:
    return [o["type"] for o in _obj(post)["relatedWith"]]


def _live(user: User) -> list[Post]:
    return list(
        Post.objects.filter(author_id=user.identity.pk)
        .exclude(state__in=["deleted", "deleted_fanned_out"])
        .order_by("pk")
    )


def _assert_place_gone(post: Post, place: Place) -> None:
    obj = _obj(post)
    assert "Checkin" not in [o["type"] for o in obj["relatedWith"]]
    assert "location" not in obj
    assert "neodb-place" not in post.content
    assert place.url not in post.content


@pytest.fixture
def user() -> User:
    return User.register(email="where@example.com", username="where")


@pytest.fixture
def movie() -> Movie:
    return Movie.objects.create(localized_title=[{"lang": "en", "text": "Dune"}])


@pytest.fixture
def amc() -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": "AMC Lincoln Square"}],
        latitude=40.7756,
        longitude=-73.9817,
    )


@pytest.fixture
def rex() -> Place:
    return Place.objects.create(
        localized_title=[{"lang": "en", "text": "Le Grand Rex"}]
    )


def test_mark_with_place(user, movie, amc):
    when = timezone.now() - timedelta(days=3)
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "great", 8, [], 0, created_time=when, place=amc
    )
    member = mark_member(user, movie)
    checkin = Checkin.objects.get(source_id=member.pk)
    assert checkin.item == amc
    assert checkin.related_item == movie
    assert checkin.visibility == 0
    assert checkin.created_time == member.created_time == when
    post = member.latest_post
    assert post is not None
    assert checkin.latest_post_id == post.pk
    assert _types(post) == ["Status", "Comment", "Rating", "Checkin"]
    obj = _obj(post)
    assert obj["location"]["url"] == amc.absolute_url
    assert obj["relatedWith"][-1] == checkin.ap_object
    assert obj["relatedWith"][-1]["relatedItem"] == movie.absolute_url
    assert "neodb-place" in post.content and amc.url in post.content
    # one post: the place is told in the mark post, and the been-there mark
    # of the place has none
    assert _live(user) == [post]
    assert Mark(user.identity, amc).shelf_type == ShelfType.COMPLETE
    doc = member.to_indexable_doc()
    assert doc["item_id"] == [movie.pk, amc.pk]
    assert "Checkin" in doc["piece_class"]
    assert checkin.to_indexable_doc() == {}


def test_edit_place_keeps_the_visit(user, movie, amc, rex):
    mark = Mark(user.identity, movie)
    mark.update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    checkin = Checkin.objects.get(owner=user.identity, source__isnull=False)
    post = mark_member(user, movie).latest_post
    assert post
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=rex)
    assert Checkin.objects.filter(source__isnull=False).get().pk == checkin.pk
    checkin.refresh_from_db()
    assert checkin.item == rex
    assert _live(user) == [post]
    assert _obj(post)["location"]["url"] == rex.absolute_url
    assert amc.url not in post.content and rex.url in post.content


def test_mark_again_adds_a_visit(user, movie, amc, rex):
    first = timezone.now() - timedelta(days=30)
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, created_time=first, place=amc
    )
    old_post = mark_member(user, movie).latest_post
    assert old_post
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, again=True, place=rex
    )
    member = mark_member(user, movie)
    new_post = member.latest_post
    assert new_post and new_post.pk != old_post.pk
    visits = list(Checkin.objects.filter(source_id=member.pk).order_by("pk"))
    assert [c.item for c in visits] == [amc, rex]
    assert visits[0].latest_post_id == old_post.pk
    assert visits[0].created_time == first
    assert visits[1].latest_post_id == new_post.pk
    # the earlier visit is still true for the earlier post
    assert _obj(old_post)["location"]["url"] == amc.absolute_url
    assert _obj(new_post)["location"]["url"] == rex.absolute_url


def test_again_without_place_adds_no_visit(user, movie, amc, rex):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    old_post = mark_member(user, movie).latest_post
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, again=True)
    member = mark_member(user, movie)
    old = Checkin.objects.get(source_id=member.pk)
    assert old.past_visit
    assert Checkin.current_for(member) is None
    assert "Checkin" not in _types(member.latest_post)  # type: ignore
    # a later edit of the current finish leaves the past visit alone
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "x", None, [], 0)
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "x", None, [], 0, place=rex)
    old.refresh_from_db()
    assert old.item == amc and old.latest_post_id == old_post.pk  # type: ignore
    assert Checkin.current_for(member).item == rex  # type: ignore
    assert "Checkin" in _types(old_post)  # type: ignore


def test_earlier_finish_takes_no_place(user, movie, amc, rex):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE,
        "",
        None,
        [],
        0,
        again=True,
        created_time=timezone.now() - timedelta(days=300),
        place=rex,
    )
    assert [c.item for c in Checkin.objects.filter(source__isnull=False)] == [amc]


def test_remove_place_from_every_post(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.PROGRESS, "", None, [], 0, place=amc)
    watching = mark_member(user, movie).latest_post
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0)
    member = mark_member(user, movie)
    watched = member.latest_post
    assert watching and watched and watching.pk != watched.pk
    checkin = Checkin.objects.get(source_id=member.pk)
    # one visit, told by both posts
    assert set(checkin.all_post_ids) == {watching.pk, watched.pk}
    assert "Checkin" in _types(watching) and "Checkin" in _types(watched)
    # the scrub does not depend on the current title of the place
    amc.localized_title = [{"lang": "en", "text": "AMC Renamed"}]
    amc.save()

    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=None)

    assert not Checkin.objects.filter(pk=checkin.pk).exists()
    for post in (watching, watched):
        _assert_place_gone(post, amc)
    assert Post.objects.get(pk=watching.pk).state == "edited"
    assert mark_member(user, movie).latest_post_id == watched.pk


def test_change_place_on_new_status_scrubs_the_older_post(user, movie, amc, rex):
    Mark(user.identity, movie).update(ShelfType.PROGRESS, "", None, [], 0, place=amc)
    watching = mark_member(user, movie).latest_post
    assert watching
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=rex)
    watched = mark_member(user, movie).latest_post
    assert watched
    _assert_place_gone(watching, amc)
    assert _obj(watched)["location"]["url"] == rex.absolute_url


def test_private_place_on_public_mark(user, movie, amc):
    # a public place is told to everyone, as the control
    seen = Movie.objects.create(localized_title=[{"lang": "en", "text": "Arrival"}])
    Mark(user.identity, seen).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    fragment = reverse("catalog:checkins", args=["place", amc.uuid])
    assert "Arrival" in Client().get(fragment).content.decode()
    r = Client().get(f"/api/item/{amc.uuid}/posts/?type=checkin")
    assert r.status_code == 200
    assert len(r.json()["data"]) == 1

    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "fine", None, [], 0, place=amc, place_private=True
    )
    member = mark_member(user, movie)
    post = member.latest_post
    assert post
    checkin = Checkin.objects.get(source_id=member.pk)
    assert checkin.visibility == 2
    assert checkin.latest_post_id and checkin.latest_post_id != post.pk
    assert checkin.latest_post.visibility == Takahe.Visibilities.mentioned  # type: ignore
    assert post.visibility == Takahe.Visibilities.public
    _assert_place_gone(post, amc)
    assert amc.display_title not in post.content
    # nobody else sees the visit
    assert "Dune" not in Client().get(fragment).content.decode()
    r = Client().get(f"/api/item/{amc.uuid}/posts/?type=checkin")
    assert r.status_code == 200
    assert len(r.json()["data"]) == 1
    assert "Dune" not in r.content.decode()
    # nor through the mark
    assert member.embedded_checkin is None


def test_narrowing_the_place_takes_it_out(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    post = mark_member(user, movie).latest_post
    assert post
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, place=amc, place_private=True
    )
    _assert_place_gone(post, amc)
    checkin = Checkin.objects.get(source__isnull=False)
    assert checkin.visibility == 2
    assert checkin.latest_post_id != post.pk
    # and back
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, place=amc, place_private=False
    )
    checkin = Checkin.objects.get(pk=checkin.pk)
    assert checkin.visibility == 0
    assert checkin.latest_post_id == post.pk
    assert _live(user) == [post]
    assert "Checkin" in _types(post)


def test_visibility_of_mark_moves_the_place_along(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 1)
    member = mark_member(user, movie)
    checkin = Checkin.objects.get(source_id=member.pk)
    assert checkin.visibility == 1
    assert checkin.latest_post_id == member.latest_post_id
    assert "Checkin" in _types(member.latest_post)  # type: ignore


def test_absent_place_keeps_a_private_place_private(user, movie, amc):
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 1, place=amc, place_private=True
    )
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0)
    member = mark_member(user, movie)
    assert Checkin.objects.get(source_id=member.pk).visibility == 2
    _assert_place_gone(member.latest_post, amc)  # type: ignore


def test_wish_and_place_items_take_no_place(user, movie, amc, rex):
    Mark(user.identity, movie).update(ShelfType.WISHLIST, "", None, [], 0, place=amc)
    Mark(user.identity, rex).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    assert not Checkin.objects.exists()


def test_a_wish_has_no_current_visit(user, movie, amc):
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "great", None, [], 0, place=amc
    )
    old_post = mark_member(user, movie).latest_post
    assert old_post
    Mark(user.identity, movie).update(ShelfType.WISHLIST, "great", None, [], 0)
    member = mark_member(user, movie)
    checkin = Checkin.objects.get(source_id=member.pk)
    assert checkin.past_visit
    # (a) the wish is not "at" the place, for anyone
    assert Checkin.current_for(member) is None
    assert Checkin.shown_for(member, user) is None
    assert Checkin.shown_for(mark_member(user, movie), None) is None
    assert "Checkin" not in _types(member.latest_post)  # type: ignore
    # the post of the complete mark still tells the visit
    assert "Checkin" in _types(old_post)
    # (b) the visit has a doc of its own, keyed by that post, which a
    # rebuild from the post gives again
    doc = JournalIndex.piece_to_doc(checkin)
    assert doc["id"] == str(old_post.pk)
    assert doc["piece_id"] == [checkin.pk]
    assert doc["item_id"] == [amc.pk, movie.pk]
    assert JournalIndex.post_to_doc(Post.objects.get(pk=old_post.pk)) == doc
    assert member.to_indexable_doc()["item_id"] == [movie.pk]
    # back to complete starts a new finish, with no place yet
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "great", None, [], 0)
    assert Checkin.current_for(mark_member(user, movie)) is None


def test_a_private_wish_narrows_its_visits(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    fragment = reverse("catalog:checkins", args=["place", amc.uuid])
    assert "Dune" in Client().get(fragment).content.decode()
    # (c) one save from a public complete mark to a private wish
    Mark(user.identity, movie).update(ShelfType.WISHLIST, "", None, [], 2)
    checkin = Checkin.objects.get(source__isnull=False)
    assert checkin.past_visit and checkin.visibility == 2
    assert "Dune" not in Client().get(fragment).content.decode()
    assert JournalIndex.piece_to_doc(checkin)["visibility"] == 2


def test_a_past_visit_is_never_wider_than_its_mark(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, again=True)
    past = Checkin.objects.get(source__isnull=False)
    assert past.past_visit and past.visibility == 0
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 1)
    assert Checkin.objects.get(pk=past.pk).visibility == 1
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 2)
    assert Checkin.objects.get(pk=past.pk).visibility == 2
    # and it does not follow a wider mark again
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0)
    assert Checkin.objects.get(pk=past.pk).visibility == 2
    review_place = Exhibition.objects.create(
        localized_title=[{"lang": "en", "text": "Show"}]
    )
    Review.update_item_review(review_place, user.identity, "T", "B", 0, place=amc)
    review = Review.objects.get(owner=user.identity)
    Checkin.objects.filter(source_id=review.pk).update(past_visit=True)
    Review.update_item_review(review_place, user.identity, "T", "B", 2)
    assert Checkin.objects.get(source_id=review.pk).visibility == 2


def test_unmark_removes_the_visits(user, movie, amc, rex):
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE,
        "",
        None,
        [],
        0,
        created_time=timezone.now() - timedelta(days=9),
        place=amc,
    )
    old_post = mark_member(user, movie).latest_post
    assert old_post
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, again=True, place=rex
    )
    Mark(user.identity, movie).delete()
    assert not Checkin.objects.filter(source__isnull=False).exists()
    assert Checkin.objects.filter(item=amc).count() == 0
    # the post of the earlier finish stays, without its place
    _assert_place_gone(old_post, amc)


def test_deleting_the_mark_post_keeps_mark_and_visit(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    member = mark_member(user, movie)
    post_pk = member.latest_post_id
    assert post_pk
    Takahe.delete_posts([post_pk])
    cleanup_deleted_post(post_pk)
    assert Mark(user.identity, movie).shelf_type == ShelfType.COMPLETE
    assert Checkin.objects.filter(source_id=member.pk).exists()


def test_deleting_the_visit_from_its_page(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    member = mark_member(user, movie)
    post = member.latest_post
    assert post
    checkin = Checkin.objects.get(source_id=member.pk)
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    r = client.post(reverse("journal:checkin_delete", args=[checkin.uuid]))
    assert r.status_code == 302
    assert not Checkin.objects.filter(pk=checkin.pk).exists()
    assert Mark(user.identity, movie).shelf_type == ShelfType.COMPLETE
    assert Post.objects.get(pk=post.pk).state != "deleted"
    _assert_place_gone(post, amc)


def test_a_linked_visit_is_changed_in_its_mark(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    checkin = Checkin.objects.get(source__isnull=False)
    with pytest.raises(ValueError):
        checkin.edit("moved", 0)
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    url = reverse("journal:checkin", args=[amc.uuid, checkin.uuid])
    assert client.get(url).status_code == 400


def test_stray_save_keeps_the_mark_post(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    member = mark_member(user, movie)
    post = member.latest_post
    assert post
    content = post.content
    other = Movie.objects.create(localized_title=[{"lang": "en", "text": "Dune 2"}])
    movie.merge_to(other)
    update_journal_for_merged_item(movie.uuid)
    checkin = Checkin.objects.get(source_id=member.pk)
    assert checkin.related_item == other
    post.refresh_from_db()
    assert post.content == content
    assert _live(user) == [post]


def test_make_private_takes_the_visit_along(user, movie, amc):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    settle_posts(user.identity.pk)
    member = mark_member(user, movie)
    checkin = Checkin.objects.get(source_id=member.pk)
    assert checkin.private_root() == member
    assert make_post_private(member.latest_post) == [member.latest_post_id]  # type: ignore
    assert Checkin.objects.get(pk=checkin.pk).visibility == 2
    member.refresh_from_db()
    assert member.visibility == 2
    # the mark of the place that the visit made follows it
    place_mark = mark_member(user, amc)
    assert place_mark.metadata[MADE_BY_CHECKIN_KEY] == checkin.uuid
    assert place_mark.visibility == 2


def test_made_marks_follow_the_visits_of_a_source(user, movie, amc, rex):
    first = timezone.now() - timedelta(days=30)
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, created_time=first, place=amc
    )
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, again=True, place=rex
    )
    assert mark_member(user, amc).visibility == 0
    assert mark_member(user, rex).visibility == 0
    # "only me" for the place of the current visit
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, place_private=True
    )
    assert mark_member(user, rex).visibility == 2
    assert mark_member(user, amc).visibility == 0
    # a more private source narrows its past visit, and the mark it made
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 1)
    past = Checkin.objects.get(item=amc)
    assert past.past_visit and past.visibility == 1
    assert mark_member(user, amc).visibility == 1
    assert mark_member(user, rex).visibility == 2


def test_reset_visibility_never_widens_a_made_mark(user, amc):
    Checkin.check_in(user.identity, amc, "", visibility=2)
    assert mark_member(user, amc).visibility == 2
    reset_journal_visibility_for_user(user.identity, 0)
    assert mark_member(user, amc).visibility == 2


def test_reset_visibility_never_widens_the_visit(user, movie, amc):
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, place=amc, place_private=True
    )
    reset_journal_visibility_for_user(user.identity, 0)
    assert Checkin.objects.get(source__isnull=False).visibility == 2
    reset_journal_visibility_for_user(user.identity, 1)
    assert Checkin.objects.get(source__isnull=False).visibility == 2
    Mark(user.identity, movie).update(
        ShelfType.COMPLETE, "", None, [], 0, place=amc, place_private=False
    )
    reset_journal_visibility_for_user(user.identity, 2)
    assert Checkin.objects.get(source__isnull=False).visibility == 2


def test_review_with_place(user, amc):
    show = Exhibition.objects.create(localized_title=[{"lang": "en", "text": "Show"}])
    review = Review.update_item_review(
        show, user.identity, "Title", "Body", 0, place=amc
    )
    assert review
    post = review.latest_post
    assert post
    assert post.type == "Article"
    assert post.edited is None
    checkin = Checkin.objects.get(source_id=review.pk)
    assert checkin.related_item == show
    assert _types(post) == ["Review", "Checkin"]
    assert _obj(post)["location"]["url"] == amc.absolute_url
    assert "neodb-place" in post.content
    assert _live(user) == [post]
    # unchanged when the place is not given
    Review.update_item_review(show, user.identity, "Title", "Body 2", 0)
    assert Checkin.objects.get(source_id=review.pk).pk == checkin.pk
    assert "Checkin" in _types(post)
    Review.update_item_review(show, user.identity, "Title", "Body 2", 0, place=None)
    _assert_place_gone(post, amc)
    Review.update_item_review(show, user.identity, "Title", "Body 3", 0, place=amc)
    assert Checkin.objects.filter(source_id=review.pk).count() == 1
    Review.update_item_review(show, user.identity, None, None)
    assert not Checkin.objects.filter(source_id=review.pk).exists()


def test_one_current_visit_per_source(user, movie, amc, rex):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    member = mark_member(user, movie)
    with pytest.raises(IntegrityError), transaction.atomic():
        Checkin.objects.create(owner=user.identity, item=rex, source=member)
    # an imported visit of a wish is a past one
    wish = Movie.objects.create(localized_title=[{"lang": "en", "text": "Wish"}])
    Mark(user.identity, wish).update(ShelfType.WISHLIST, "", None, [], 0)
    visit = Checkin(owner=user.identity, item=rex, source=mark_member(user, wish))
    visit.settle_import()
    assert visit.past_visit


def test_imported_private_visit_takes_the_past_one_out_of_the_post(
    user, movie, amc, rex
):
    Mark(user.identity, movie).update(ShelfType.COMPLETE, "", None, [], 0, place=amc)
    member = mark_member(user, movie)
    assert member.latest_post_id
    old = Checkin.objects.get(source_id=member.pk)
    visit = Checkin(
        owner=user.identity,
        item=rex,
        source=member,
        visibility=2,
        created_time=timezone.now(),
    )
    visit.settle_import()
    assert not visit.past_visit
    old = Checkin.objects.get(pk=old.pk)
    assert old.past_visit
    # no post tells about the private visit, so nothing renders this post again
    assert member.latest_post_id not in old.all_post_ids
    _assert_place_gone(Post.objects.get(pk=member.latest_post_id), amc)


def test_concurrent_review_save_changes_the_visit(user, amc, rex, monkeypatch):
    show = Exhibition.objects.create(localized_title=[{"lang": "en", "text": "Show"}])
    Review.update_item_review(show, user.identity, "T", "B", 0, place=amc)
    review = Review.objects.get(owner=user.identity)
    # as a second submit that read no visit before the first one saved it
    monkeypatch.setattr(Checkin, "_settle_past_visits", lambda source, new: None)
    Review.update_item_review(show, user.identity, "T", "B2", 0, place=rex)
    visit = Checkin.objects.get(source_id=review.pk)
    assert visit.item == rex and not visit.past_visit
    review.refresh_from_db()
    assert review.body == "B2"


def test_review_place_unchanged_value(user, amc):
    show = Exhibition.objects.create(localized_title=[{"lang": "en", "text": "Show"}])
    review = Review.update_item_review(
        show, user.identity, "Title", "Body", 0, place=UNCHANGED
    )
    assert review and not Checkin.objects.exists()
