"""Several comments by one owner on one item: the mark's and standalone ones."""

import json
from importlib import import_module

import pytest
from django.apps import apps
from django.test import Client
from django.urls import resolve, reverse
from lxml import html

from catalog.models import Edition
from journal.models import Comment, Mark, ShelfMember, ShelfType
from journal.models.utils import update_journal_for_merged_item
from journal.search import JournalIndex
from takahe.models import Post
from takahe.utils import Takahe
from users.models import User

pytestmark = pytest.mark.django_db(databases="__all__")


@pytest.fixture
def reader():
    user = User.register(email="commenter@example.com", username="commenter")
    book = Edition.objects.create(title="The Commented Book")
    client = Client()
    client.force_login(user, backend="mastodon.auth.OAuth2Backend")
    return user, book, client


def _comments(user: User, book: Edition) -> list[Comment]:
    return list(Comment.objects.filter(owner=user.identity, item=book).order_by("pk"))


def test_new_entry_with_another_comment_keeps_the_earlier_one(reader):
    user, book, _ = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "want it", None, [], 0)
    first = Mark(user.identity, book).comment
    assert first is not None and not first.standalone
    first_post = first.latest_post_id

    Mark(user.identity, book).update(ShelfType.COMPLETE, "loved it", 8, [], 0)

    mark = Mark(user.identity, book)
    assert mark.comment is not None
    assert (mark.comment.text, mark.comment.standalone) == ("loved it", False)
    assert mark.comment.pk != first.pk
    assert [c.pk for c in mark.other_comments] == [first.pk]
    first.refresh_from_db()
    # the earlier comment keeps the post of its entry, and nothing else
    assert first.standalone and first.text == "want it"
    assert list(first.all_post_ids) == [first_post]
    assert mark.shelfmember is not None
    assert mark.comment.latest_post_id == mark.shelfmember.latest_post_id != first_post
    assert first.mark_entry is not None
    assert first.mark_entry.shelf_type == ShelfType.WISHLIST


def test_new_entry_with_the_same_comment_moves_it(reader):
    user, book, _ = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "same words", None, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "same words", 8, [], 0)
    (only,) = _comments(user, book)
    assert not only.standalone
    assert len(only.all_post_ids) == 2


def test_new_entry_without_a_comment_keeps_the_earlier_one(reader):
    user, book, _ = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "want it", None, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "", 8, [], 0)
    mark = Mark(user.identity, book)
    assert mark.comment is None
    assert [c.text for c in mark.other_comments] == ["want it"]


def test_edit_within_an_entry_changes_the_comment_in_place(reader):
    user, book, _ = reader
    Mark(user.identity, book).update(ShelfType.COMPLETE, "first words", 8, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "better words", 8, [], 0)
    (only,) = _comments(user, book)
    assert (only.text, only.standalone) == ("better words", False)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "", 8, [], 0)
    assert _comments(user, book) == []


def test_removing_the_mark_keeps_standalone_comments(reader):
    user, book, _ = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "want it", None, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "loved it", 8, [], 0)
    Mark(user.identity, book).delete()
    assert [c.text for c in _comments(user, book)] == ["want it"]


def test_add_edit_and_delete_a_standalone_comment(reader):
    user, book, client = reader
    Mark(user.identity, book).update(ShelfType.COMPLETE, "of the mark", 8, [], 0)
    url = reverse("journal:comment", args=[book.uuid])
    assert client.get(url).status_code == 200
    assert (
        client.post(url, {"text": "one more thing", "visibility": "0"}).status_code
        == 302
    )
    mark = Mark(user.identity, book)
    assert mark.comment is not None and mark.comment.text == "of the mark"
    (extra,) = mark.other_comments
    assert extra.text == "one more thing"
    post = extra.latest_post
    assert post is not None and "one more thing" in post.content
    # its post is its own: the mark's post is another one
    assert mark.shelfmember is not None
    assert post.pk != mark.shelfmember.latest_post_id

    edit_url = reverse("journal:comment", args=[book.uuid, extra.uuid])
    assert client.get(edit_url).context["comment"] == extra
    assert (
        client.post(edit_url, {"text": "reworded", "visibility": "0"}).status_code
        == 302
    )
    extra.refresh_from_db()
    assert extra.text == "reworded"
    assert list(extra.all_post_ids) == [post.pk]
    assert "reworded" in Post.objects.get(pk=post.pk).content

    document = html.fromstring(client.get(book.url).content)
    assert document.xpath(f'//a[@hx-get="{edit_url}"]')
    assert document.xpath(f'//a[@hx-get="{url}"]')

    assert client.post(edit_url, {"delete": "1"}).status_code == 302
    assert [c.text for c in _comments(user, book)] == ["of the mark"]
    assert Post.objects.get(pk=post.pk).state in ("deleted", "deleted_fanned_out")
    assert Post.objects.get(pk=mark.shelfmember.latest_post_id).state not in (
        "deleted",
        "deleted_fanned_out",
    )


def test_comment_dialog_sends_the_marks_comment_to_the_mark_dialog(reader):
    user, book, client = reader
    Mark(user.identity, book).update(ShelfType.COMPLETE, "of the mark", 8, [], 0)
    comment = Mark(user.identity, book).comment
    assert comment is not None
    response = client.get(reverse("journal:comment", args=[book.uuid, comment.uuid]))
    assert response.status_code == 302
    assert response["Location"] == reverse("journal:mark", args=[book.uuid])


def test_comment_of_another_owner_is_not_found(reader):
    user, book, client = reader
    other = User.register(email="other-commenter@example.com", username="othercmt")
    theirs = Comment.objects.create(
        owner=other.identity, item=book, text="theirs", standalone=True
    )
    url = reverse("journal:comment", args=[book.uuid, theirs.uuid])
    assert client.get(url).status_code == 404
    assert client.post(url, {"delete": "1"}).status_code == 404
    assert Comment.objects.filter(pk=theirs.pk).exists()


def test_editing_an_earlier_entrys_comment_keeps_its_entry(reader):
    user, book, client = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "want it", None, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "loved it", 8, [], 0)
    (earlier,) = Mark(user.identity, book).other_comments
    post_id = earlier.latest_post_id
    url = reverse("journal:comment", args=[book.uuid, earlier.uuid])
    assert (
        client.post(url, {"text": "wanted it badly", "visibility": "0"}).status_code
        == 302
    )
    post = Post.objects.get(pk=post_id)
    assert "wanted it badly" in post.content
    logs = {log.shelf_type: log.comment_text for log in Mark(user.identity, book).logs}
    assert logs[ShelfType.WISHLIST] == "wanted it badly"
    assert logs[ShelfType.COMPLETE] == "loved it"
    assert Mark(user.identity, book).comment_text == "loved it"

    assert client.post(url, {"delete": "1"}).status_code == 302
    logs = {log.shelf_type: log.comment_text for log in Mark(user.identity, book).logs}
    assert logs[ShelfType.WISHLIST] is None
    assert Mark(user.identity, book).comment_text == "loved it"


def test_merged_item_keeps_one_comment_for_the_mark(reader):
    user, book, _ = reader
    other_book = Edition.objects.create(title="The Same Book")
    Mark(user.identity, book).update(ShelfType.COMPLETE, "on the first", 8, [], 0)
    Mark(user.identity, other_book).update(
        ShelfType.COMPLETE, "on the second", 8, [], 0
    )
    other_book.merge_to(book)
    update_journal_for_merged_item(other_book.uuid)
    mark = Mark(user.identity, book)
    assert mark.comment is not None and mark.comment.text == "on the first"
    assert [c.text for c in mark.other_comments] == ["on the second"]
    assert ShelfMember.objects.filter(owner=user.identity, item=book).count() == 1


def test_comment_api(reader):
    user, book, _ = reader
    other = User.register(email="api-other@example.com", username="apiother")
    app = Takahe.get_or_create_app(
        "Comment API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    auth = {
        "HTTP_AUTHORIZATION": f"Bearer {Takahe.refresh_token(app, user.identity.pk, user.pk)}"
    }
    other_auth = {
        "HTTP_AUTHORIZATION": f"Bearer {Takahe.refresh_token(app, other.identity.pk, other.pk)}"
    }
    client = Client()
    Mark(user.identity, book).update(ShelfType.COMPLETE, "of the mark", 8, [], 0)

    def send(method: str, path: str, content: str, **extra):
        return getattr(client, method)(
            path,
            data=json.dumps({"content": content, "visibility": 0}),
            content_type="application/json",
            **extra,
        )

    collection = f"/api/me/comment/item/{book.uuid}/"
    created = send("post", collection, "one more", **auth)
    assert created.status_code == 200
    extra = created.json()
    assert extra["standalone"] is True and extra["post_id"]
    listed = client.get(collection, **auth).json()["data"]
    assert {(c["content"], c["standalone"]) for c in listed} == {
        ("of the mark", False),
        ("one more", True),
    }
    of_mark = next(c for c in listed if not c["standalone"])

    one = f"/api/me/comment/{extra['uuid']}"
    assert send("put", one, "hijacked", **other_auth).status_code == 404
    assert client.delete(one, **other_auth).status_code == 404
    assert send("put", one, "one more, edited", **auth).json()["content"] == (
        "one more, edited"
    )
    # the mark's comment is changed through the mark, and stays its comment
    updated = send(
        "put", f"/api/me/comment/{of_mark['uuid']}", "of the mark, edited", **auth
    )
    assert updated.status_code == 200 and updated.json()["standalone"] is False
    mark_api = client.get(f"/api/me/shelf/item/{book.uuid}", **auth).json()
    assert mark_api["comment_text"] == "of the mark, edited"

    logs = client.get(f"/api/me/shelf/item/{book.uuid}/logs", **auth).json()["data"]
    assert [log["comment_uuid"] for log in logs] == [of_mark["uuid"]]

    assert client.delete(one, **auth).status_code == 200
    assert (
        client.delete(f"/api/me/comment/{of_mark['uuid']}", **auth).status_code == 200
    )
    assert _comments(user, book) == []
    assert ShelfMember.objects.filter(owner=user.identity, item=book).exists()
    assert (
        client.get(f"/api/me/shelf/item/{book.uuid}", **auth).json()["comment_text"]
        is None
    )


def test_item_posts_api_lists_standalone_comments_of_a_marked_item(reader):
    user, book, client = reader
    Mark(user.identity, book).update(ShelfType.COMPLETE, "of the mark", 8, [], 0)
    url = reverse("journal:comment", args=[book.uuid])
    assert (
        client.post(url, {"text": "one more thing", "visibility": "0"}).status_code
        == 302
    )
    mark = Mark(user.identity, book)
    assert mark.shelfmember is not None
    (extra,) = mark.other_comments
    payload = Client().get(f"/api/item/{book.uuid}/posts/?type=comment").json()
    assert {int(p["id"]) for p in payload["data"]} == {
        mark.shelfmember.latest_post_id,
        extra.latest_post_id,
    }


def _legacy_comment(user: User, book: Edition, text: str) -> Comment:
    """A row from before the flag: no mark on the item, flag still unset."""
    c = Comment.objects.create(owner=user.identity, item=book, text=text)
    assert c.standalone is False and c.sibling_shelfmember is None
    return c


def test_comment_from_before_the_flag_is_edited_as_its_own_piece(reader):
    user, book, client = reader
    old = _legacy_comment(user, book, "from before")
    url = reverse("journal:comment", args=[book.uuid])
    response = client.get(url)
    assert old in response.context["earlier_comments"]
    # a short list is open, so the comment to fix is in view at once
    (earlier,) = html.fromstring(response.content).xpath(
        '//details[@class="comment-earlier"]'
    )
    assert earlier.get("open") is not None

    edit_url = reverse("journal:comment", args=[book.uuid, old.uuid])
    response = client.get(edit_url)
    assert response.status_code == 200
    assert response.context["comment"] == old
    assert (
        client.post(edit_url, {"text": "reworded", "visibility": "0"}).status_code
        == 302
    )
    (saved,) = _comments(user, book)
    assert saved.standalone is True
    assert saved.text == "reworded"
    post = saved.latest_post
    assert post is not None and "reworded" in post.content

    assert client.post(edit_url, {"delete": "1"}).status_code == 302
    assert _comments(user, book) == []


def test_comment_from_before_the_flag_in_the_api(reader):
    user, book, client = reader
    old = _legacy_comment(user, book, "from before")
    app = Takahe.get_or_create_app(
        "Comment API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    auth = {
        "HTTP_AUTHORIZATION": f"Bearer {Takahe.refresh_token(app, user.identity.pk, user.pk)}"
    }
    listed = client.get(f"/api/me/comment/item/{book.uuid}/", **auth).json()
    assert [c["uuid"] for c in listed["data"]] == [old.uuid]
    response = client.put(
        f"/api/me/comment/{old.uuid}",
        data=json.dumps(
            {"content": "reworded", "visibility": 0, "post_to_fediverse": False}
        ),
        content_type="application/json",
        **auth,
    )
    assert response.status_code == 200
    (saved,) = _comments(user, book)
    assert saved.standalone is True
    assert saved.latest_post is not None
    assert client.delete(f"/api/me/comment/{old.uuid}", **auth).status_code == 200
    assert _comments(user, book) == []


def test_migration_flags_comments_that_have_no_mark(reader):
    user, book, _ = reader
    other = Edition.objects.create(title="The Marked Book")
    lone = _legacy_comment(user, book, "no mark here")
    Mark(user.identity, other).update(ShelfType.COMPLETE, "of the mark", 8, [], 0)
    (marked,) = _comments(user, other)

    migration = import_module("journal.migrations.0024_comment_standalone")
    migration._mark_lone_comments(apps, None)
    lone.refresh_from_db()
    marked.refresh_from_db()
    assert lone.standalone is True
    assert marked.standalone is False


def test_index_docs_of_a_detached_comment_and_its_mark(reader):
    user, book, _ = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "on the first", 8, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "on the second", 9, [], 0)
    mark = Mark(user.identity, book)
    (earlier,) = mark.other_comments
    assert mark.comment is not None and mark.shelfmember is not None
    index = JournalIndex.instance()
    own = index.piece_to_doc(earlier)
    assert own["content"] == ["on the first"]
    assert own["piece_id"] == [earlier.pk]
    of_mark = index.piece_to_doc(mark.shelfmember)
    assert of_mark["content"] == ["on the second"]
    assert own["id"] != of_mark["id"]
    assert index.piece_to_doc(mark.comment) == {}


def test_item_page_shows_each_comment_with_its_own_entry(reader):
    user, book, client = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "on the first", None, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "on the second", 9, [], 0)
    mark = Mark(user.identity, book)
    (earlier,) = mark.other_comments
    assert mark.comment is not None
    assert str(earlier.action_label) == "want to read"
    assert earlier.rating_grade is None
    assert str(mark.comment.action_label) == "finish reading"
    assert mark.comment.rating_grade == 9

    response = client.get(reverse("catalog:comments", args=[book.url_path, book.uuid]))
    by_text = {c.text: c for c in response.context["comments"]}
    assert str(by_text["on the first"].action_label) == "want to read"
    assert by_text["on the first"].rating_grade is None
    assert by_text["on the second"].rating_grade == 9


def test_translate_route_is_not_taken_by_the_comment_route(reader):
    user, book, _ = reader
    c = Comment.objects.create(owner=user.identity, item=book, text="bonjour")
    match = resolve(reverse("journal:comment_translate", args=[c.uuid]))
    assert match.url_name == "comment_translate"
    match = resolve(reverse("journal:comment", args=[book.uuid, c.uuid]))
    assert match.url_name == "comment"


def test_changing_visibility_keeps_the_comment_with_its_entry(reader):
    user, book, client = reader
    Mark(user.identity, book).update(ShelfType.WISHLIST, "on the first", None, [], 0)
    Mark(user.identity, book).update(ShelfType.COMPLETE, "on the second", 9, [], 0)
    (earlier,) = Mark(user.identity, book).other_comments
    first_post = earlier.latest_post_id
    edit_url = reverse("journal:comment", args=[book.uuid, earlier.uuid])
    assert (
        client.post(edit_url, {"text": "on the first", "visibility": "1"}).status_code
        == 302
    )
    (earlier,) = Mark(user.identity, book).other_comments
    # the post was replaced, and the new one still leads to the entry
    assert earlier.latest_post_id != first_post
    assert earlier.mark_entry is not None
    assert str(earlier.action_label) == "want to read"
