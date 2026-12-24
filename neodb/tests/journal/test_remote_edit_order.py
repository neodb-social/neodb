"""Remote pieces keep the remote version time, so edits are ordered by it.

edited_time is auto_now; it used to hold the local save time, and an edit
made before that moment was dropped as stale.
"""

from datetime import datetime
from typing import Any, Callable

import pytest
from django.utils import timezone

from catalog.models import Edition
from journal.models import Comment, Note, Rating, Review, ShelfMember
from takahe.ap_handlers import post_fetched
from takahe.models import Domain, Post
from takahe.models import Identity as TakaheIdentity
from takahe.utils import Takahe

T0 = "2026-01-01T00:00:00+00:00"
T1 = "2026-01-02T00:00:00+00:00"
T2 = "2026-01-03T00:00:00+00:00"


def _rating(n: int, value: int, updated: str) -> dict[str, Any]:
    return {
        "id": f"https://remote.example/rating/{n}",
        "type": "Rating",
        "best": 10,
        "worst": 1,
        "value": value,
        "published": T0,
        "updated": updated,
    }


def _review(n: int, text: str, updated: str) -> dict[str, Any]:
    return {
        "id": f"https://remote.example/review/{n}",
        "type": "Review",
        "name": text,
        "content": text,
        "mediaType": "text/markdown",
        "published": T0,
        "updated": updated,
    }


def _comment(n: int, text: str, updated: str) -> dict[str, Any]:
    return {
        "id": f"https://remote.example/comment/{n}",
        "type": "Comment",
        "content": text,
        "published": T0,
        "updated": updated,
    }


def _status(n: int, status: str, updated: str) -> dict[str, Any]:
    return {
        "id": f"https://remote.example/status/{n}",
        "type": "Status",
        "status": status,
        "published": T0,
        "updated": updated,
    }


# model, object builder, two versions, how to read the version back
CASES: list[tuple[Any, Callable[..., dict], Any, Any, Callable[[Any], Any]]] = [
    (Rating, _rating, 6, 8, lambda p: p.grade),
    (Review, _review, "first", "second", lambda p: p.title),
    (Comment, _comment, "first", "second", lambda p: p.text),
    (ShelfMember, _status, "wishlist", "complete", lambda p: p.shelf_type),
]


def _version_ids(cls: Any) -> tuple[int, int]:
    """AP ids of an older and a newer version of one piece.

    An owner may hold several reviews of and comments on an item, so these
    are matched by AP id and two ids are two pieces. A rating and a status
    are one per owner and item, whatever their id.
    """
    return (1, 1) if cls in (Review, Comment) else (1, 2)


@pytest.mark.django_db(databases="__all__")
class TestRemoteEditOrder:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        domain, _ = Domain.objects.get_or_create(
            domain="remote.example", defaults={"local": False}
        )
        identity = TakaheIdentity.objects.create(
            actor_uri="https://remote.example/users/reader/",
            local=False,
            username="reader",
            domain=domain,
        )
        self.owner = Takahe.get_or_create_remote_apidentity(identity)
        self.book = Edition.objects.create(title="A Book")

    def _post(self, obj: dict) -> Post:
        # two posts may carry versions of one object
        n = Post.objects.filter(object_uri__startswith=obj["id"]).count()
        return Post.objects.create(
            author_id=self.owner.pk,
            local=False,
            object_uri=obj["id"] + (f"#{n}" if n else ""),
            content="",
            type="Note",
            type_data={"object": {"relatedWith": [obj]}},
            visibility=Post.Visibilities.public,
            state="fanned_out",
        )

    def _apply(self, cls, obj: dict, post: Post | None = None):
        return cls.update_by_ap_object(
            self.owner, self.book, obj, post or self._post(obj)
        )

    @pytest.mark.parametrize("cls,build,old,new,read", CASES)
    def test_keeps_remote_version_time(self, cls, build, old, new, read):
        self._apply(cls, build(1, old, T1))
        piece = cls.objects.get(owner=self.owner, item=self.book)
        assert piece.edited_time == datetime.fromisoformat(T1)

    @pytest.mark.parametrize("cls,build,old,new,read", CASES)
    def test_delayed_edit_applies(self, cls, build, old, new, read):
        # both versions predate their delivery here
        obj = build(1, old, T1)
        post = self._post(obj)
        self._apply(cls, obj, post)
        self._apply(cls, build(1, new, T2), post)
        assert read(cls.objects.get(owner=self.owner, item=self.book)) == new

    @pytest.mark.parametrize("cls,build,old,new,read", CASES)
    def test_older_version_from_another_post_ignored(self, cls, build, old, new, read):
        older_id, newer_id = _version_ids(cls)
        self._apply(cls, build(newer_id, new, T2))
        # e.g. an older post refetched after takahe pruned it
        self._apply(cls, build(older_id, old, T1))
        assert read(cls.objects.get(owner=self.owner, item=self.book)) == new

    @pytest.mark.parametrize("cls,build,old,new,read", CASES)
    def test_legacy_row_keeps_old_behaviour(self, cls, build, old, new, read):
        self._apply(cls, build(1, old, T1))
        # a row saved before this change holds its local save time
        cls.objects.filter(owner=self.owner, item=self.book).update(
            edited_time=timezone.now()
        )
        self._apply(cls, build(_version_ids(cls)[1], new, T2))
        assert read(cls.objects.get(owner=self.owner, item=self.book)) == old

    def test_note_delayed_edit_applies(self):
        obj = {
            "id": "https://remote.example/note/1",
            "type": "Note",
            "content": "first",
            "published": T0,
            "updated": T1,
        }
        post = self._post(obj)
        Note.update_by_ap_object(self.owner, self.book, obj, post)
        note = Note.update_by_ap_object(
            self.owner, self.book, {**obj, "content": "second", "updated": T2}, post
        )
        assert note is not None
        note.refresh_from_db()
        assert note.content == "second"
        assert note.edited_time == datetime.fromisoformat(T2)

    def test_comment_sent_with_a_mark_replaces_the_marks_comment(self):
        first = Comment.update_by_ap_object(
            self.owner,
            self.book,
            _comment(1, "first read", T1),
            self._post(_comment(1, "first read", T1)),
            in_mark=True,
        )
        second = Comment.update_by_ap_object(
            self.owner,
            self.book,
            _comment(2, "second read", T2),
            self._post(_comment(2, "second read", T2)),
            in_mark=True,
        )
        assert first is not None and second is not None
        first.refresh_from_db()
        assert first.standalone is True
        assert first.text == "first read"
        assert second.standalone is False
        assert list(
            Comment.objects.filter(
                owner=self.owner, item=self.book, standalone=False
            ).values_list("pk", flat=True)
        ) == [second.pk]

    def test_comment_sent_alone_is_standalone(self):
        mine = Comment.update_by_ap_object(
            self.owner,
            self.book,
            _comment(1, "with the mark", T1),
            self._post(_comment(1, "with the mark", T1)),
            in_mark=True,
        )
        free = Comment.update_by_ap_object(
            self.owner,
            self.book,
            _comment(2, "a later thought", T2),
            self._post(_comment(2, "a later thought", T2)),
            in_mark=False,
        )
        assert mine is not None and free is not None
        mine.refresh_from_db()
        assert mine.standalone is False
        assert free.standalone is True
        assert Comment.objects.filter(owner=self.owner, item=self.book).count() == 2

    def _fetch(self, *pieces: dict, post: Post | None = None) -> Post:
        post = post or self._post(pieces[0])
        tag = [{"type": "Edition", "href": self.book.absolute_url}]
        post_fetched(post.pk, {"tag": tag, "relatedWith": list(pieces)})
        return post

    def _marks_comments(self) -> list[str]:
        return list(
            Comment.objects.filter(
                owner=self.owner, item=self.book, standalone=False
            ).values_list("text", flat=True)
        )

    def test_post_of_an_earlier_entry_arriving_late_does_not_take_the_mark(self):
        self._fetch(_status(2, "complete", T2), _comment(2, "second read", T2))
        self._fetch(_status(1, "wishlist", T1), _comment(1, "first read", T1))
        assert self._marks_comments() == ["second read"]
        late = Comment.objects.get(owner=self.owner, item=self.book, standalone=True)
        assert late.text == "first read"

    def test_late_post_does_not_take_the_mark_from_an_entry_with_no_comment(self):
        self._fetch(_status(2, "complete", T2))
        self._fetch(_status(1, "wishlist", T1), _comment(1, "first read", T1))
        assert self._marks_comments() == []
        assert Comment.objects.get(owner=self.owner, item=self.book).standalone

    def test_new_entry_with_no_comment_detaches_the_earlier_comment(self):
        self._fetch(_status(1, "wishlist", T1), _comment(1, "first read", T1))
        assert self._marks_comments() == ["first read"]
        self._fetch(_status(2, "complete", T2))
        assert self._marks_comments() == []
        assert Comment.objects.get(owner=self.owner, item=self.book).standalone

    def test_edit_of_the_entry_keeps_its_comment_with_the_mark(self):
        post = self._fetch(_status(1, "wishlist", T1), _comment(1, "first read", T1))
        self._fetch(_status(1, "complete", T2), post=post)
        assert self._marks_comments() == ["first read"]

    def test_fetched_mark_post_carries_the_marks_comment(self):
        tag = [{"type": "Edition", "href": self.book.absolute_url}]
        status = _status(1, "complete", T1)
        comment = _comment(1, "with the mark", T1)
        obj = {"tag": tag, "relatedWith": [status, comment]}
        post = self._post(status)
        post_fetched(post.pk, obj)
        mine = Comment.objects.get(owner=self.owner, item=self.book)
        assert mine.standalone is False
        assert mine.sibling_shelfmember is not None

        free = _comment(2, "a later thought", T2)
        post_fetched(self._post(free).pk, {"tag": tag, "relatedWith": [free]})
        mine.refresh_from_db()
        assert mine.standalone is False
        assert Comment.objects.get(remote_id=free["id"]).standalone is True
