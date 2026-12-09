from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from catalog.models import Item, Movie, Place
from journal.models import Checkin, Review, ShelfMember, ShelfType
from journal.search import JournalIndex
from takahe import ap_handlers
from takahe.ap_handlers import post_fetched
from takahe.models import Post
from tests.journal.test_shelf_federation import _make_remote_identity
from users.models import User

PUBLISHED = "2025-03-01T20:00:00+00:00"
UNREACHABLE = "https://unreachable.example/place/0abc"


@pytest.mark.django_db(databases="__all__")
class TestCheckinInbound:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Le Grand Rex"}]
        )
        self.movie = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "A movie"}]
        )
        self.identity = _make_remote_identity("checkiner")
        self.actor = self.identity.actor_uri
        self.count = 0

    def _piece(self, typ: str, item: Item, **extra: Any) -> dict[str, Any]:
        self.count += 1
        return {
            "id": f"https://remote.example/{typ.lower()}/{self.count}",
            "type": typ,
            "published": PUBLISHED,
            "updated": PUBLISHED,
            "attributedTo": self.actor,
            "withRegardTo": item.absolute_url,
            **extra,
        }

    def _status(self, item: Item) -> dict[str, Any]:
        return self._piece("Status", item, status="complete")

    def _fetch(
        self, tag: Item, pieces: list[dict[str, Any]], typ: str = "Note"
    ) -> Post:
        self.count += 1
        obj = {
            "id": f"https://remote.example/post/{self.count}",
            "type": typ,
            "published": PUBLISHED,
            "attributedTo": self.actor,
            "content": "<p>checked in</p>",
            "tag": [tag.ap_object_ref],
            "relatedWith": pieces,
        }
        post = Post.objects.create(
            author_id=self.identity.pk,
            local=False,
            object_uri=obj["id"],
            content=obj["content"],
            type=typ,
            type_data={"object": obj},
            visibility=Post.Visibilities.public,
            state="fanned_out",
        )
        post_fetched(post.pk, obj)
        self.post_obj = obj
        return post

    def _refetch(self, post: Post, pieces: list[dict[str, Any]]) -> None:
        obj = {**post.type_data["object"], "relatedWith": pieces}  # type: ignore
        post.type_data = {"object": obj}
        post.save()
        post_fetched(post.pk, obj)

    def test_mark_post_with_place(self):
        status = self._status(self.movie)
        visit = self._piece("Checkin", self.place, relatedItem=self.movie.absolute_url)
        post = self._fetch(self.movie, [status, visit])
        member = ShelfMember.objects.get(owner=self.identity)
        checkin = Checkin.objects.get(owner=self.identity)
        assert checkin.item_id == self.place.pk
        assert checkin.related_item_id == self.movie.pk
        assert checkin.source_id == member.pk
        assert checkin.latest_post_id == member.latest_post_id == post.pk
        assert Checkin.current_for(member) == checkin
        # the peer takes the place out of the post
        self._refetch(post, [status])
        assert not Checkin.objects.filter(pk=checkin.pk).exists()
        assert ShelfMember.objects.filter(pk=member.pk).exists()

    def test_index_after_linking(self, monkeypatch):
        docs: dict[str, dict] = {}

        def replace(index, batch):
            docs.update({d["id"]: d for d in batch if d})
            return len(batch)

        def delete(index, piece_ids):
            for k in [
                k for k, d in docs.items() if set(d["piece_id"]) & set(piece_ids)
            ]:
                del docs[k]

        monkeypatch.setattr(JournalIndex, "replace_docs", replace)
        monkeypatch.setattr(JournalIndex, "delete_by_piece", delete)
        visit = self._piece("Checkin", self.place, relatedItem=self.movie.absolute_url)
        post = self._fetch(self.place, [visit])
        checkin = Checkin.objects.get(owner=self.identity)
        assert docs[str(post.pk)]["piece_id"] == [checkin.pk]
        assert docs[str(post.pk)]["item_id"] == [self.place.pk, self.movie.pk]

        movie_post = self._fetch(
            self.movie,
            [
                self._status(self.movie),
                self._piece("Checkin", self.place, relatedItem=self.movie.absolute_url),
            ],
        )
        member = ShelfMember.objects.get(owner=self.identity)
        doc = docs[str(movie_post.pk)]
        # one doc for the post: the visit is told within the mark
        assert doc["piece_id"] == [member.pk]
        assert doc["item_id"] == [self.movie.pk, self.place.pk]
        assert "Checkin" in doc["piece_class"]

    def test_mark_again_without_place(self):
        visit = self._piece("Checkin", self.place, relatedItem=self.movie.absolute_url)
        status = self._status(self.movie)
        old = self._fetch(self.movie, [status, visit])
        checkin = Checkin.objects.get(owner=self.identity)
        later = "2025-04-01T20:00:00+00:00"
        new = self._fetch(
            self.movie, [{**status, "published": later, "updated": later}]
        )
        member = ShelfMember.objects.get(owner=self.identity)
        assert member.latest_post_id == new.pk
        checkin.refresh_from_db()
        assert checkin.past_visit
        assert checkin.latest_post_id == old.pk
        assert Checkin.current_for(member) is None

    def test_mark_again_at_another_place(self):
        status = self._status(self.movie)
        first = self._piece("Checkin", self.place, relatedItem=self.movie.absolute_url)
        old = self._fetch(self.movie, [status, first])
        earlier = Checkin.objects.get(owner=self.identity)
        later = "2025-04-01T20:00:00+00:00"
        second = self._piece(
            "Checkin",
            self.place,
            relatedItem=self.movie.absolute_url,
            published=later,
            updated=later,
        )
        self._fetch(
            self.movie, [{**status, "published": later, "updated": later}, second]
        )
        member = ShelfMember.objects.get(owner=self.identity)
        current = Checkin.current_for(member)
        assert current and current.pk != earlier.pk
        earlier.refresh_from_db()
        assert earlier.past_visit and earlier.source_id == member.pk
        # a refetch of the older post keeps the later visit current
        self._refetch(old, [status, first])
        assert Checkin.current_for(member) == current
        assert Checkin.objects.get(pk=earlier.pk).past_visit

    def test_review_post_with_place(self):
        review = self._piece(
            "Review",
            self.movie,
            name="Title",
            content="Body",
            mediaType="text/markdown",
        )
        visit = self._piece("Checkin", self.place, relatedItem=self.movie.absolute_url)
        post = self._fetch(self.movie, [review, visit], typ="Article")
        r = Review.objects.get(owner=self.identity)
        checkin = Checkin.objects.get(owner=self.identity)
        assert checkin.item_id == self.place.pk
        assert checkin.related_item_id == self.movie.pk
        assert checkin.source_id == r.pk
        assert checkin.latest_post_id == post.pk
        self._refetch(post, [review])
        assert not Checkin.objects.filter(pk=checkin.pk).exists()
        assert Review.objects.filter(pk=r.pk).exists()

    def test_standalone(self):
        obj = self._piece(
            "Checkin",
            self.place,
            content="Front row",
            relatedItem=self.movie.absolute_url,
        )
        post = self._fetch(self.place, [obj])
        checkin = Checkin.objects.get(owner=self.identity)
        assert checkin.item_id == self.place.pk
        assert checkin.related_item_id == self.movie.pk
        assert checkin.content == "Front row"
        assert checkin.created_time == datetime.fromisoformat(PUBLISHED)
        assert checkin.remote_id == obj["id"]
        assert not checkin.local
        assert checkin.latest_post_id == post.pk
        # only a local check-in puts the place on a shelf
        assert not ShelfMember.objects.filter(owner=self.identity).exists()
        # a newer version of the object updates the check-in
        edited = {**obj, "content": "Back row", "updated": "2025-03-02T00:00:00+00:00"}
        post_obj = {**self.post_obj, "relatedWith": [edited]}
        post.type_data = {"object": post_obj}
        post.save()
        post_fetched(post.pk, post_obj)
        checkin.refresh_from_db()
        assert checkin.content == "Back row"
        assert Checkin.objects.filter(owner=self.identity).count() == 1

    @pytest.mark.parametrize(
        "future", ["2999-01-01T00:00:00+00:00", "2999-01-01T00:00:00"]
    )
    def test_future_visit_is_now(self, future):
        before = timezone.now()
        obj = {**self._piece("Checkin", self.place), "published": future}
        del obj["updated"]
        self._fetch(self.place, [obj])
        checkin = Checkin.objects.get(owner=self.identity)
        assert before <= checkin.created_time <= timezone.now()
        assert checkin.edited_time <= timezone.now()

    def test_past_visit_without_an_offset_is_utc(self):
        obj = {
            **self._piece("Checkin", self.place),
            "published": "2025-03-01T20:00:00",
            "updated": "2025-03-01T21:00:00",
        }
        self._fetch(self.place, [obj])
        checkin = Checkin.objects.get(owner=self.identity)
        assert checkin.created_time == datetime(2025, 3, 1, 20, tzinfo=UTC)
        assert checkin.edited_time == datetime(2025, 3, 1, 21, tzinfo=UTC)
        # an update that has no "updated" compares against the stored times
        again = {**obj, "content": "Later"}
        del again["updated"]
        self._fetch(self.place, [again])
        assert Checkin.objects.filter(owner=self.identity).count() == 1

    def test_place_page_shows_latest_visit_per_member(self):
        self._fetch(self.place, [self._piece("Checkin", self.place, content="First")])
        later = "2025-03-05T20:00:00+00:00"
        second = {
            **self._piece("Checkin", self.place, content="Second"),
            "published": later,
            "updated": later,
        }
        self._fetch(self.place, [second])
        assert Checkin.objects.filter(owner=self.identity).count() == 2
        url = reverse("catalog:checkins", args=["place", self.place.uuid])
        client = Client()
        client.force_login(User.register(email="viewer@test.com", username="viewer"))
        html = client.get(url).content.decode()
        assert "Second" in html and "First" not in html

    def test_pasted_url_opens_mirror(self):
        obj = self._piece("Checkin", self.place, content="Front row")
        self._fetch(self.place, [obj])
        checkin = Checkin.objects.get(owner=self.identity)
        viewer = User.register(email="ciview@test.com", username="ciview")
        client = Client()
        client.force_login(viewer, backend="mastodon.auth.OAuth2Backend")
        r = client.get("/search", {"q": obj["id"]})
        assert r.status_code == 302
        assert r["Location"] == checkin.url
        r = client.get(checkin.url)
        assert r.status_code == 200
        assert "Front row" in r.content.decode()

    def test_place_differs_from_tagged_item(self):
        checkin_obj = self._piece("Checkin", self.place)
        self._fetch(self.movie, [self._status(self.movie), checkin_obj])
        member = ShelfMember.objects.get(owner=self.identity)
        assert member.item_id == self.movie.pk
        assert member.parent.shelf_type == ShelfType.COMPLETE
        checkin = Checkin.objects.get(owner=self.identity)
        assert checkin.item_id == self.place.pk
        assert checkin.related_item_id == self.movie.pk

    def test_item_seen_is_never_a_place(self):
        other = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Another place"}]
        )
        # tagged with one place, at another
        self._fetch(other, [self._piece("Checkin", self.place)])
        # an item seen that is the place itself, or another place
        for related in (self.place, other):
            self._fetch(
                self.place,
                [self._piece("Checkin", self.place, relatedItem=related.absolute_url)],
            )
        checkins = list(Checkin.objects.filter(owner=self.identity))
        assert len(checkins) == 3
        assert all(c.item_id == self.place.pk for c in checkins)
        assert all(c.related_item_id is None for c in checkins)

    def test_unreachable_place_keeps_mark(self):
        resolve = Item.get_by_ap_object

        def fake(obj: dict[str, Any]) -> Item | None:
            if obj.get("href") == UNREACHABLE:
                raise ConnectionError("unreachable")
            return resolve(obj)

        checkin_obj = {
            **self._piece("Checkin", self.place),
            "withRegardTo": UNREACHABLE,
        }
        with patch.object(Item, "get_by_ap_object", side_effect=fake):
            self._fetch(self.movie, [checkin_obj, self._status(self.movie)])
        assert not Checkin.objects.filter(owner=self.identity).exists()
        assert ShelfMember.objects.get(owner=self.identity).item_id == self.movie.pk

    def test_unreachable_place_on_place_post(self):
        resolve = Item.get_by_ap_object

        def fake(obj: dict[str, Any]) -> Item | None:
            return None if obj.get("href") == UNREACHABLE else resolve(obj)

        checkin_obj = {
            **self._piece("Checkin", self.place),
            "withRegardTo": UNREACHABLE,
        }
        with patch.object(Item, "get_by_ap_object", side_effect=fake):
            self._fetch(self.place, [checkin_obj])
        assert Checkin.objects.get(owner=self.identity).item_id == self.place.pk

    def test_non_place_keeps_mark(self):
        other = Movie.objects.create(localized_title=[{"lang": "en", "text": "Other"}])
        for target in (self.movie, other):
            self._fetch(
                self.movie,
                [self._piece("Checkin", target), self._status(self.movie)],
            )
        assert not Checkin.objects.filter(owner=self.identity).exists()
        assert ShelfMember.objects.get(owner=self.identity).item_id == self.movie.pk

    def test_peer_without_checkin_support(self):
        # an older NeoDB peer meets a check-in next to the mark it knows
        with patch.dict(ap_handlers._supported_ap_journal_types):
            del ap_handlers._supported_ap_journal_types["Checkin"]
            self._fetch(
                self.movie,
                [self._piece("Checkin", self.place), self._status(self.movie)],
            )
        assert not Checkin.objects.filter(owner=self.identity).exists()
        assert ShelfMember.objects.get(owner=self.identity).item_id == self.movie.pk

    def test_unknown_piece_type(self):
        visit = self._piece("Visit", self.place)
        self._fetch(self.place, [visit, self._status(self.place)])
        member = ShelfMember.objects.get(owner=self.identity)
        assert member.item_id == self.place.pk
