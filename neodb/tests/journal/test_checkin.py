from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace

import pytest
from django.core.files.base import ContentFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from catalog.models import Movie, Place, PlaceType
from journal.models import (
    Attachment,
    Checkin,
    Comment,
    Mark,
    ShelfMember,
    ShelfType,
    journal_exists_for_item,
    update_journal_for_merged_item,
)
from journal.models.checkin import MADE_BY_CHECKIN_KEY
from journal.models.utils import cleanup_deleted_post, remove_data_by_identity
from journal.search import JournalIndex
import mastodon.models.mastodon as mastodon_module
from mastodon.models import BlueskyAccount, MastodonAccount, ThreadsAccount
from takahe.models import Post
from users.models import User


def _photo(owner) -> Attachment:
    buf = BytesIO()
    Image.new("RGB", (4, 4), "blue").save(buf, format="PNG")
    return Attachment.register(
        owner, ContentFile(buf.getvalue()), "png", mimetype="image/png"
    )


def _post(checkin: Checkin) -> Post:
    post = checkin.latest_post
    assert post is not None
    return post


def _live_posts(identity) -> list[Post]:
    return list(
        Post.objects.filter(author_id=identity.pk).exclude(
            state__in=["deleted", "deleted_fanned_out"]
        )
    )


@pytest.mark.django_db(databases="__all__")
class TestCheckin:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.place = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Le Grand Rex"}],
            place_type=PlaceType.CINEMA,
            latitude=48.8705334,
            longitude=2.3476486,
        )
        self.movie = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "A movie"}]
        )
        self.user = User.register(email="checkin@test.com", username="checkin")
        self.identity = self.user.identity

    def test_post(self):
        checkin = Checkin.check_in(
            self.identity, self.place, "Front row", related_item=self.movie
        )
        post = _post(checkin)
        assert post.type_data is not None
        assert "checked in at" in post.content
        assert f">{self.place.display_title}</a>" in post.content
        assert "Front row" in post.content
        obj = post.type_data["object"]
        assert obj["tag"] == [self.place.ap_object_ref]
        assert obj["relatedWith"] == [checkin.ap_object]
        assert obj["location"] == {
            "type": "Place",
            "name": "Le Grand Rex",
            "url": self.place.absolute_url,
            "latitude": 48.8705334,
            "longitude": 2.3476486,
        }

    def test_ap_object(self):
        checkin = Checkin.check_in(
            self.identity, self.place, "Front row", related_item=self.movie
        )
        obj = checkin.ap_object
        assert obj["type"] == "Checkin"
        assert obj["id"] == checkin.absolute_url
        assert obj["content"] == "Front row"
        assert obj["withRegardTo"] == self.place.absolute_url
        assert obj["relatedItem"] == self.movie.absolute_url
        assert obj["attributedTo"] == self.identity.actor_uri
        assert obj["published"] == checkin.created_time.isoformat()
        checkin.related_item = None
        assert "relatedItem" not in checkin.ap_object

    def test_location_without_coordinates(self):
        self.place.latitude = self.place.longitude = None
        self.place.save()
        checkin = Checkin.check_in(self.identity, self.place)
        location = checkin.get_ap_data()["object"]["location"]
        assert "latitude" not in location and "longitude" not in location
        assert location["name"] == "Le Grand Rex"

    def test_only_place(self):
        with pytest.raises(ValueError):
            Checkin.check_in(self.identity, self.movie)
        assert not Checkin.objects.exists()

    def test_many_per_place(self):
        first = Checkin.check_in(self.identity, self.place, "one")
        second = Checkin.check_in(self.identity, self.place, "two")
        assert Checkin.objects.filter(owner=self.identity, item=self.place).count() == 2
        assert first.latest_post_id != second.latest_post_id

    def test_backdated(self):
        past = timezone.now() - timedelta(days=400)
        checkin = Checkin.check_in(self.identity, self.place, created_time=past)
        assert checkin.created_time == past
        assert _post(checkin).published == past
        future = Checkin.check_in(
            self.identity, self.place, created_time=timezone.now() + timedelta(days=1)
        )
        assert future.created_time <= timezone.now()
        later = timezone.now() - timedelta(days=2)
        checkin.edit("moved", 0, created_time=later)
        checkin.refresh_from_db()
        assert checkin.created_time == later

    def test_been_there_without_mark(self):
        past = timezone.now() - timedelta(days=3)
        checkin = Checkin.check_in(
            self.identity, self.place, visibility=1, created_time=past
        )
        mark = Mark(self.identity, self.place)
        assert mark.shelf_type == ShelfType.COMPLETE
        assert mark.visibility == 1
        assert mark.shelfmember is not None
        assert mark.shelfmember.created_time == past
        assert mark.shelfmember.latest_post_id is None
        assert [p.pk for p in _live_posts(self.identity)] == [checkin.latest_post_id]

    @pytest.mark.parametrize(
        "wish,visit,expected", [(0, 0, 0), (0, 2, 2), (2, 0, 2), (2, 2, 2), (1, 2, 2)]
    )
    def test_been_there_from_wishlist(self, wish, visit, expected):
        Mark(self.identity, self.place).update(
            ShelfType.WISHLIST, "Must see", 8, visibility=wish
        )
        wishlist_posts = {p.pk for p in _live_posts(self.identity)}
        assert len(wishlist_posts) == 1
        checkin = Checkin.check_in(self.identity, self.place, visibility=visit)
        mark = Mark(self.identity, self.place)
        assert mark.shelf_type == ShelfType.COMPLETE
        # the more private of the two, with the comment and rating
        assert mark.visibility == expected
        assert mark.comment is not None and mark.comment.visibility == expected
        assert mark.rating is not None and mark.rating.visibility == expected
        assert mark.shelfmember is not None
        assert mark.shelfmember.metadata[MADE_BY_CHECKIN_KEY] == checkin.uuid
        new_posts = {p.pk for p in _live_posts(self.identity)} - wishlist_posts
        assert new_posts == {checkin.latest_post_id}

    def test_been_there_keeps_a_lone_comment_private(self):
        Comment.comment_item(self.place, self.identity, "Secret", visibility=2)
        Checkin.check_in(self.identity, self.place, "Here", visibility=0)
        mark = Mark(self.identity, self.place)
        assert mark.shelf_type == ShelfType.COMPLETE
        assert mark.visibility == 2
        assert mark.comment is not None and mark.comment.visibility == 2

    def test_been_there_keeps_a_private_wish_private(self):
        Mark(self.identity, self.place).update(
            ShelfType.WISHLIST, "Must see", 8, visibility=2
        )
        Checkin.check_in(self.identity, self.place, "Here", visibility=0)
        mark = Mark(self.identity, self.place)
        assert mark.shelf_type == ShelfType.COMPLETE
        assert mark.visibility == 2
        assert mark.comment is not None and mark.comment.visibility == 2
        assert mark.rating is not None and mark.rating.visibility == 2
        assert mark.shelfmember is not None
        assert JournalIndex.piece_to_doc(mark.shelfmember)["visibility"] == 2
        url = reverse("catalog:mark_list", args=[self.place.url_path, self.place.uuid])
        # the list needs a login, so a member who does not follow stands in
        # for anyone
        assert Client().get(url).status_code == 302
        client = Client()
        client.force_login(User.register(email="other@test.com", username="other"))
        r = client.get(url)
        assert r.status_code == 200
        html = r.content.decode()
        assert "Must see" not in html and self.user.username not in html

    def test_made_mark_follows_a_more_private_checkin(self):
        Mark(self.identity, self.place).update(
            ShelfType.WISHLIST, "Must see", 8, visibility=0
        )
        checkin = Checkin.check_in(self.identity, self.place, visibility=0)
        checkin.edit("", 1)
        mark = Mark(self.identity, self.place)
        assert mark.visibility == 1
        assert mark.comment and mark.comment.visibility == 1
        assert mark.rating and mark.rating.visibility == 1
        assert mark.shelfmember and mark.shelfmember.latest_post is None
        # never wider again
        checkin.edit("", 0)
        assert Mark(self.identity, self.place).visibility == 1
        checkin.edit("", 2)
        member = ShelfMember.objects.get(owner=self.identity, item=self.place)
        assert member.visibility == 2
        assert JournalIndex.piece_to_doc(member)["visibility"] == 2
        checkin.delete()
        member.refresh_from_db()
        assert member.visibility == 2
        assert member.shelf_type == ShelfType.COMPLETE

    def test_a_posted_mark_does_not_follow_the_checkin(self):
        checkin = Checkin.check_in(self.identity, self.place, visibility=0)
        # the owner posts the mark on its own
        Mark(self.identity, self.place).update(ShelfType.COMPLETE, "Great", 9)
        member = ShelfMember.objects.get(owner=self.identity, item=self.place)
        assert MADE_BY_CHECKIN_KEY not in member.metadata
        assert member.latest_post is not None
        checkin.edit("", 2)
        member.refresh_from_db()
        assert member.visibility == 0

    def test_a_new_mark_takes_the_checkin_visibility(self):
        checkin = Checkin.check_in(self.identity, self.place, visibility=2)
        member = ShelfMember.objects.get(owner=self.identity, item=self.place)
        assert member.visibility == 2
        assert member.metadata[MADE_BY_CHECKIN_KEY] == checkin.uuid

    def test_complete_mark_left_alone(self):
        past = timezone.now() - timedelta(days=30)
        Mark(self.identity, self.place).update(
            ShelfType.COMPLETE, visibility=1, created_time=past
        )
        member = ShelfMember.objects.get(owner=self.identity, item=self.place)
        Checkin.check_in(self.identity, self.place, visibility=0)
        member.refresh_from_db()
        assert member.created_time == past
        assert member.visibility == 1

    def test_only_first_checkin_marks(self):
        Checkin.check_in(self.identity, self.place)
        Mark(self.identity, self.place).delete()
        Checkin.check_in(self.identity, self.place)
        assert Mark(self.identity, self.place).shelf_type is None

    def test_delete_removes_post_keeps_mark(self):
        checkin = Checkin.check_in(self.identity, self.place)
        post_id = checkin.latest_post_id
        checkin.delete()
        post = Post.objects.get(pk=post_id)
        assert post.state in ("deleted", "deleted_fanned_out")
        assert Mark(self.identity, self.place).shelf_type == ShelfType.COMPLETE

    def test_photos(self):
        photo = _photo(self.identity)
        checkin = Checkin.check_in(
            self.identity, self.place, "look", visibility=0, attachments=[photo]
        )
        assert checkin.attachment_list == [photo]
        post = _post(checkin)
        assert post.attachments.count() == 1
        # a new visibility makes a new post, which keeps the photo
        checkin.edit("look", 1)
        new_post = _post(checkin)
        assert new_post.pk != post.pk
        assert new_post.attachments.count() == 1
        checkin.edit("look", 1, attachments=[])
        assert checkin.attachment_list == []
        post = Post.objects.get(pk=checkin.latest_post_id)
        assert post.attachments.count() == 0

    def test_index_doc(self):
        checkin = Checkin.check_in(
            self.identity, self.place, "Front row", related_item=self.movie
        )
        doc = checkin.to_indexable_doc()
        assert doc["item_id"] == [self.place.pk, self.movie.pk]
        assert doc["item_class"] == ["Place", "Movie"]
        assert doc["content"] == ["Front row"]

    def test_crosspost(self, monkeypatch):
        self.user.preference.mastodon_repost_mode = 1
        self.user.preference.save(update_fields=["mastodon_repost_mode"])
        MastodonAccount.objects.create(
            handle="checkin@mast.social", user=self.user, domain="mast.social", uid="1"
        )
        ThreadsAccount.objects.create(
            handle="checkin", user=self.user, domain="threads.net", uid="2"
        )
        BlueskyAccount.objects.create(
            handle="checkin.bsky.social", user=self.user, domain="bsky.social", uid="3"
        )
        toots: list[str] = []
        calls: dict[str, dict] = {}

        def toot(domain, token, content, *args, **kwargs):
            toots.append(content)
            return SimpleNamespace(
                status_code=200, json=lambda: {"id": "9", "url": "u"}
            )

        def recorder(platform: str):
            def post(account, **kwargs):
                calls[platform] = kwargs
                return {"id": platform}

            return post

        monkeypatch.setattr(mastodon_module, "post_toot2", toot)
        monkeypatch.setattr(ThreadsAccount, "post", recorder("threads"))
        monkeypatch.setattr(BlueskyAccount, "post", recorder("bluesky"))
        checkin = Checkin.check_in(
            self.identity, self.place, "Front row", attachments=[_photo(self.identity)]
        )
        checkin._sync_to_social_accounts(0)
        assert toots and toots[0].startswith("checked in at Le Grand Rex\n")
        assert self.place.absolute_url in toots[0]
        assert "Front row" in toots[0]
        for platform in ("threads", "bluesky"):
            params = calls[platform]
            assert params["content"].startswith("checked in at ##obj##")
            assert params["obj"] == self.place
            assert len(params["attachments"]) == 1
        checkin = Checkin.objects.get(pk=checkin.pk)
        assert checkin.metadata["mastodon_id"] == "9"
        assert checkin.metadata["threads_id"] == "threads"

    def test_merge(self):
        checkin = Checkin.check_in(
            self.identity, self.place, "Front row", related_item=self.movie
        )
        place2 = Place.objects.create(
            localized_title=[{"lang": "en", "text": "Grand Rex"}],
            place_type=PlaceType.CINEMA,
        )
        movie2 = Movie.objects.create(
            localized_title=[{"lang": "en", "text": "The movie"}]
        )
        self.place.merge_to(place2)
        update_journal_for_merged_item(self.place.uuid)
        self.movie.merge_to(movie2)
        update_journal_for_merged_item(self.movie.uuid)
        checkin = Checkin.objects.get(pk=checkin.pk)
        assert checkin.item == place2
        assert checkin.related_item == movie2
        type_data = _post(checkin).type_data
        assert type_data is not None
        obj = type_data["object"]
        assert obj["tag"] == [place2.ap_object_ref]
        assert obj["relatedWith"][0]["relatedItem"] == movie2.absolute_url

    def test_journal_exists(self):
        assert not journal_exists_for_item(self.place)
        Checkin.check_in(self.identity, self.place, related_item=self.movie)
        assert journal_exists_for_item(self.place)
        # a related item is a soft link, which must not lock a merge
        assert not journal_exists_for_item(self.movie)

    def test_place_recast(self):
        checkin = Checkin.check_in(self.identity, self.place, "x")
        item = self.place.recast_to(Movie)
        checkin = Checkin.objects.get(pk=checkin.pk)
        assert checkin.item_id == item.pk
        assert checkin.place is None
        assert checkin.ap_object["withRegardTo"] == item.absolute_url
        assert "location" not in checkin.get_ap_data()["object"]
        checkin.edit("y", 1)
        assert _post(checkin).visibility != Post.Visibilities.public

    def test_post_deleted(self):
        checkin = Checkin.check_in(self.identity, self.place)
        assert checkin.latest_post_id
        cleanup_deleted_post(checkin.latest_post_id)
        assert not Checkin.objects.filter(pk=checkin.pk).exists()

    def test_remove_data(self):
        Checkin.check_in(self.identity, self.place, attachments=[_photo(self.identity)])
        remove_data_by_identity(self.identity)
        assert not Checkin.objects.filter(owner=self.identity).exists()
