from datetime import timedelta

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from catalog.models import Edition, Place
from journal.jobs.make_private import MakePostsPrivate
from journal.models import (
    Checkin,
    Event,
    Collection,
    Comment,
    Mark,
    PiecePost,
    Review,
    ShelfType,
)
from journal.search import JournalIndex
from takahe.models import Post
from takahe.utils import Takahe
from tests.conftest import FakeQueue, latest_post, mark_member, settle_posts
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")

OLD = timedelta(days=400)


def _age(post: Post | None) -> None:
    assert post
    Post.objects.filter(pk=post.pk).update(published=timezone.now() - OLD)


def _old_post(user: User, content: str = "old") -> Post:
    post = Takahe.post(user.identity.pk, content, Takahe.Visibilities.public)
    assert post
    _age(post)
    settle_posts(user.identity.pk)
    return post


def _steps(queue: FakeQueue) -> list[tuple]:
    return [(args, kw) for f, args, kw in queue.jobs if f == MakePostsPrivate._step]


def _run(task: MakePostsPrivate) -> MakePostsPrivate:
    for _ in range(50):
        settle_posts(task.user.identity.pk)
        MakePostsPrivate._step(task.pk)
        task.refresh_from_db()
        if task.state != MakePostsPrivate.States.started:
            return task
    raise AssertionError("task did not finish")


@pytest.fixture
def user():
    return User.register(email="bulk@example.com", username="bulker")


@pytest.fixture
def book():
    return Edition.objects.create(title="Bulk Book")


def test_older_posts_go_private_and_newer_pieces_keep_theirs(user, book, fake_queue):
    identity = user.identity
    old_book = Edition.objects.create(title="Old Book")
    review = Review.update_item_review(old_book, identity, "Old", "Body", 0)
    assert review
    _age(review.latest_post)
    Review.objects.filter(pk=review.pk).update(created_time=timezone.now() - OLD)
    mark = Mark(identity, book)
    mark.update(ShelfType.WISHLIST, "want it", None, [], 0)
    wished = latest_post(mark_member(user, book))
    _age(wished)
    Mark(identity, book).update(ShelfType.COMPLETE, "read it", None, [], 0)
    member = mark_member(user, book)
    completed = latest_post(member)
    assert wished.pk != completed.pk
    collection = Collection.objects.create(owner=identity, title="Imported")
    # like an imported piece, which never posted
    PiecePost.objects.filter(piece=collection).delete()
    Collection.objects.filter(pk=collection.pk).update(
        created_time=timezone.now() - OLD
    )
    old_post = _old_post(user)
    new_post = Takahe.post(identity.pk, "new", Takahe.Visibilities.public)
    assert new_post

    task = _run(MakePostsPrivate.start(user, "1y"))

    assert task.state == MakePostsPrivate.States.complete
    assert task.metadata["skipped"] == 0
    private = Takahe.Visibilities.mentioned
    public = Takahe.Visibilities.public
    for post, visibility in [
        (review.latest_post, private),
        (wished, private),
        (old_post, private),
        (completed, public),
        (new_post, public),
    ]:
        assert post
        assert Post.objects.get(pk=post.pk).visibility == visibility, post.content
    assert Review.objects.get(pk=review.pk).visibility == 2
    assert Collection.objects.get(pk=collection.pk).visibility == 2
    member.refresh_from_db()
    assert member.visibility == 0
    assert task.metadata["posts"] == 3
    assert task.metadata["pieces"] == 2
    assert "3" in task.message


def test_an_old_checkin_goes_private(user, fake_queue):
    place = Place.objects.create(localized_title=[{"lang": "en", "text": "Old Cafe"}])
    old = Checkin.check_in(
        user.identity, place, "long ago", created_time=timezone.now() - OLD
    )
    new = Checkin.check_in(user.identity, place, "today")
    settle_posts(user.identity.pk)

    task = _run(MakePostsPrivate.start(user, "1y"))

    assert task.state == MakePostsPrivate.States.complete
    assert task.metadata["skipped"] == 0
    assert Checkin.objects.get(pk=old.pk).visibility == 2
    assert Checkin.objects.get(pk=new.pk).visibility == 0
    private = Takahe.Visibilities.mentioned
    assert Post.objects.get(pk=old.latest_post_id).visibility == private
    assert Post.objects.get(pk=new.latest_post_id).visibility != private


def test_an_unchanged_comment_does_not_keep_an_old_post(user, book, fake_queue):
    mark = Mark(user.identity, book)
    mark.update(ShelfType.WISHLIST, "same words", 6, [], 0)
    wished = latest_post(mark_member(user, book))
    _age(wished)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "same words", 6, [], 0)
    completed = latest_post(mark_member(user, book))
    assert completed.pk != wished.pk

    _run(MakePostsPrivate.start(user, "1y"))

    assert Post.objects.get(pk=wished.pk).visibility == Takahe.Visibilities.mentioned
    assert Post.objects.get(pk=completed.pk).visibility == Takahe.Visibilities.public


def test_an_old_mark_post_with_a_comment_link_is_reindexed(
    user, book, fake_queue, monkeypatch
):
    Mark(user.identity, book).update(ShelfType.WISHLIST, "same words", 6, [], 0)
    wished = latest_post(mark_member(user, book))
    _age(wished)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "same words", 6, [], 0)
    assert PiecePost.objects.filter(post_id=wished.pk).exists()
    docs: dict[str, dict] = {}

    def record(self, batch):
        docs.update({doc["id"]: doc for doc in batch})
        return len(batch)

    monkeypatch.setattr(JournalIndex, "replace_docs", record)

    _run(MakePostsPrivate.start(user, "1y"))

    doc = docs[str(wished.pk)]
    assert doc["piece_class"] == ["Post"]
    assert doc["visibility"] == 2


def test_refused_index_writes_are_retried(user, fake_queue, monkeypatch):
    review = Review.update_item_review(
        Edition.objects.create(title="Indexed"), user.identity, "Old", "Body", 0
    )
    assert review
    _age(review.latest_post)
    loose = _old_post(user, "loose")
    calls: list[tuple] = []
    replace_docs = JournalIndex.replace_docs

    def refuse_once(self, docs):
        # like a busy Typesense: logged and left out of the count
        key = tuple(sorted(doc["id"] for doc in docs))
        calls.append(key)
        if calls.count(key) == 1:
            return 0
        return replace_docs(self, docs)

    monkeypatch.setattr(JournalIndex, "replace_docs", refuse_once)

    task = _run(MakePostsPrivate.start(user, "1y"))

    assert task.state == MakePostsPrivate.States.complete
    assert loose and (str(loose.pk),) in calls
    assert len(set(calls)) == 2
    assert all(calls.count(key) == 2 for key in calls)
    assert task.metadata["unindexed_pieces"] == []
    assert task.metadata["unindexed_posts"] == []


def test_index_retries_are_capped_per_step(user, fake_queue, monkeypatch):
    sent: list[int] = []

    def reindex(post_ids):
        sent.append(len(post_ids))
        return True

    monkeypatch.setattr("journal.jobs.make_private.reindex_loose_posts", reindex)
    task = MakePostsPrivate.start(user, "1y")
    task.metadata.update(unindexed_posts=list(range(1, 251)), index_tries=4)

    task._retry_index()

    assert sent == [MakePostsPrivate.INDEX_RETRY_BATCH]
    assert task.metadata["unindexed_posts"] == list(range(201, 251))
    assert task.metadata["index_tries"] == 0


def test_all_posts_includes_recent_ones(user, book, fake_queue):
    Mark(user.identity, book).update(ShelfType.COMPLETE, "fine", None, [], 0)
    post = Takahe.post(user.identity.pk, "today", Takahe.Visibilities.public)
    assert post

    task = _run(MakePostsPrivate.start(user, "all"))

    assert task.state == MakePostsPrivate.States.complete
    assert not Post.objects.filter(author_id=user.identity.pk).exclude(
        visibility=Takahe.Visibilities.mentioned
    )
    assert mark_member(user, book).visibility == 2


def test_next_step_waits_for_the_retraction(user, fake_queue):
    post = _old_post(user)
    task = MakePostsPrivate.start(user, "1y")
    MakePostsPrivate._step(task.pk)
    MakePostsPrivate._step(task.pk)
    assert Post.objects.get(pk=post.pk).state == "made_private"

    MakePostsPrivate._step(task.pk)

    task.refresh_from_db()
    assert task.state == MakePostsPrivate.States.started
    assert "Waiting" in task.message
    args, kw = _steps(fake_queue)[-1]
    assert kw["delay"] == MakePostsPrivate.WAIT_DELAY
    job_ids = [kw["job_id"] for _args, kw in _steps(fake_queue)]
    assert len(job_ids) == len(set(job_ids))


def test_stopped_task_does_no_more_work(user, fake_queue):
    post = _old_post(user)
    task = MakePostsPrivate.start(user, "1y")
    task.stop()

    MakePostsPrivate._step(task.pk)

    task.refresh_from_db()
    assert task.state == MakePostsPrivate.States.failed
    assert task.message == "Cancelled."
    assert Post.objects.get(pk=post.pk).visibility == Takahe.Visibilities.public
    assert len(_steps(fake_queue)) == 1


def test_a_post_still_being_sent_is_reported(user, fake_queue):
    post = _old_post(user)
    task = MakePostsPrivate.start(user, "1y")
    Post.objects.filter(pk=post.pk).update(state="new")
    MakePostsPrivate._step(task.pk)
    MakePostsPrivate._step(task.pk)
    MakePostsPrivate._step(task.pk)

    task.refresh_from_db()
    assert task.state == MakePostsPrivate.States.complete
    assert task.metadata["skipped"] == 1
    assert "Try again later" in task.message


def test_a_piece_still_being_sent_is_reported(user, fake_queue):
    review = Review.update_item_review(
        Edition.objects.create(title="Sending"), user.identity, "Old", "Body", 0
    )
    assert review
    post = review.latest_post
    assert post
    _age(post)
    task = MakePostsPrivate.start(user, "1y")
    Post.objects.filter(pk=post.pk).update(state="new")
    MakePostsPrivate._step(task.pk)
    MakePostsPrivate._step(task.pk)
    MakePostsPrivate._step(task.pk)

    task.refresh_from_db()
    assert task.state == MakePostsPrivate.States.complete
    assert task.metadata["pieces"] == 0
    assert task.metadata["skipped"] == 1
    assert Review.objects.get(pk=review.pk).visibility == 0
    assert Post.objects.get(pk=post.pk).visibility == Takahe.Visibilities.public


def test_a_task_that_cannot_be_queued_is_not_left_running(
    user, fake_queue, monkeypatch
):
    def refuse(*args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(fake_queue, "enqueue", refuse)

    with pytest.raises(ConnectionError):
        MakePostsPrivate.start(user, "1y")

    task = MakePostsPrivate.objects.get(user=user)
    assert task.state == MakePostsPrivate.States.failed
    assert MakePostsPrivate.running(user) is None


def test_a_task_that_cannot_queue_its_next_step_fails(user, fake_queue, monkeypatch):
    task = MakePostsPrivate.start(user, "1y")

    def refuse(*args, **kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(fake_queue, "enqueue_in", refuse)

    with pytest.raises(ConnectionError):
        MakePostsPrivate._step(task.pk)

    task.refresh_from_db()
    assert task.state == MakePostsPrivate.States.failed
    assert MakePostsPrivate.running(user) is None


def test_a_step_stops_after_its_row_budget(user, fake_queue, monkeypatch):
    for n in range(3):
        Mark(user.identity, Edition.objects.create(title=f"Book {n}")).update(
            ShelfType.COMPLETE, "fine", 6, [], 0
        )
    monkeypatch.setattr(MakePostsPrivate, "PIECES_PER_STEP", 1)
    monkeypatch.setattr(MakePostsPrivate, "ROWS_PER_STEP", 2)
    comments = MakePostsPrivate.ROOT_MODELS.index(Comment)
    task = MakePostsPrivate.start(user, "1y")
    task.metadata.update(model=comments, total=6)
    task.save(update_fields=["metadata"])

    MakePostsPrivate._step(task.pk)

    task.refresh_from_db()
    assert task.metadata["model"] == comments
    assert task.metadata["processed"] == 2
    assert task.state == MakePostsPrivate.States.started


def test_views_start_stop_and_report(user, fake_queue):
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    hx = {"HTTP_HX_REQUEST": "true"}

    assert (
        "Make past posts private" in client.get(reverse("users:data")).content.decode()
    )
    url = reverse("users:make_posts_private")
    assert client.post(url, {"scope": "forever"}, **hx).status_code == 400
    response = client.post(url, {"scope": "3m"}, **hx)
    assert reverse("users:make_posts_private_stop") in response.content.decode()
    client.post(url, {"scope": "all"}, **hx)
    task = MakePostsPrivate.objects.get(user=user)
    assert task.metadata["scope"] == "3m"
    assert len(_steps(fake_queue)) == 1

    response = client.post(reverse("users:make_posts_private_stop"), **hx)
    assert url in response.content.decode()
    task.refresh_from_db()
    assert task.state == MakePostsPrivate.States.failed

    status = client.get(
        reverse("users:user_task_status", args=["journal.makepostsprivate"]), **hx
    )
    assert status["HX-Retarget"] == "#make-private-section"
    assert "Cancelled." in status.content.decode()


def test_an_old_event_goes_private(user, fake_queue):
    old = Event.update_local_event(
        user.identity,
        title="Old meetup",
        start_time=timezone.now() - OLD,
        timezone="UTC",
    )
    Event.objects.filter(pk=old.pk).update(created_time=timezone.now() - OLD)
    _age(Post.objects.get(pk=old.latest_post_id))
    new = Event.update_local_event(
        user.identity, title="Next meetup", start_time=timezone.now(), timezone="UTC"
    )
    settle_posts(user.identity.pk)

    task = _run(MakePostsPrivate.start(user, "1y"))

    assert task.state == MakePostsPrivate.States.complete
    assert Event.objects.get(pk=old.pk).visibility == 2
    assert Event.objects.get(pk=new.pk).visibility == 0
    private = Takahe.Visibilities.mentioned
    assert Post.objects.get(pk=old.latest_post_id).visibility == private
    assert Post.objects.get(pk=new.latest_post_id).visibility != private
