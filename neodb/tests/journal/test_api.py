import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.utils import timezone
from PIL import Image

from catalog.models import Edition, Game, Movie
from common.models import SiteConfig
from common.models.misc import MISSING_COVER
from journal.models import (
    Article,
    Collection,
    Comment,
    FeaturedCollection,
    Mark,
    Note,
    PieceInteraction,
    Rating,
    Review,
    Tag,
    TagMember,
)
from journal.models.shelf import ShelfType
from takahe.models import Domain, Identity, Post
from takahe.utils import Takahe
from users.models import User


@pytest.mark.django_db(databases="__all__")
@pytest.mark.usefixtures("isolated_cache")
def test_calendar_api_returns_calendar_data():
    user = User.register(email="cal@example.com", username="caluser")
    book = Edition.objects.create(title="Calendar Book")
    Mark(user.identity, book).update(ShelfType.COMPLETE, visibility=0)

    app = Takahe.get_or_create_app(
        "Calendar API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)

    client = Client()
    response = client.get(
        f"/api/user/{user.username}/calendar",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    date_key = timezone.localtime(timezone.now()).strftime("%Y-%m-%d")
    assert date_key in payload
    assert "book" in payload[date_key]["items"]


@pytest.mark.django_db(databases="__all__")
@pytest.mark.usefixtures("isolated_cache")
def test_calendar_api_follower_view():
    owner = User.register(email="owner@example.com", username="owneruser")
    follower = User.register(email="follower@example.com", username="followeruser")
    book = Edition.objects.create(title="Follower Book")
    movie = Movie.objects.create(title="Follower Movie")
    game = Game.objects.create(title="Follower Game")
    Mark(owner.identity, book).update(ShelfType.COMPLETE, visibility=0)
    Mark(owner.identity, movie).update(ShelfType.COMPLETE, visibility=1)
    Mark(owner.identity, game).update(ShelfType.COMPLETE, visibility=2)
    follower.identity.follow(owner.identity, True)
    app = Takahe.get_or_create_app(
        "Calendar API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=follower.identity.pk,
    )
    token = Takahe.refresh_token(app, follower.identity.pk, follower.pk)
    client = Client()
    response = client.get(
        f"/api/user/{owner.username}/calendar",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    date_key = timezone.localtime(timezone.now()).strftime("%Y-%m-%d")
    assert date_key in payload
    items = payload[date_key]["items"]
    assert "book" in items
    assert "movie" in items
    assert "game" not in items


@pytest.mark.django_db(databases="__all__")
def test_collection_feature_toggle():
    owner = User.register(email="owner@example.com", username="owneruser")
    viewer = User.register(email="viewer@example.com", username="vieweruser")
    collection = Collection.objects.create(
        owner=owner.identity,
        title="Featured Collection",
        brief="",
        visibility=0,
    )
    book = Edition.objects.create(title="Featured Book")
    movie = Movie.objects.create(title="Featured Movie")
    collection.append_item(book)
    collection.append_item(movie)
    Mark(viewer.identity, book).update(ShelfType.WISHLIST, visibility=0)
    Mark(viewer.identity, movie).update(ShelfType.COMPLETE, visibility=0)

    app = Takahe.get_or_create_app(
        "Collection API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=viewer.identity.pk,
    )
    token = Takahe.refresh_token(app, viewer.identity.pk, viewer.pk)
    client = Client()

    response = client.post(
        f"/api/me/collection/featured/{collection.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert FeaturedCollection.objects.filter(
        owner=viewer.identity, target=collection
    ).exists()

    response = client.get(
        "/api/me/collection/featured/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["uuid"] == collection.uuid

    response = client.get(
        f"/api/me/collection/featured/{collection.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 302
    assert response["Location"] == f"/api/collection/{collection.uuid}"

    response = client.get(
        f"/api/me/collection/featured/{collection.uuid}/stats",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    stats = response.json()
    assert stats["total"] == 2
    assert stats["wishlist"] == 1
    assert stats["complete"] == 1
    assert stats["progress"] == 0
    assert stats["dropped"] == 0

    response = client.delete(
        f"/api/me/collection/featured/{collection.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert not FeaturedCollection.objects.filter(
        owner=viewer.identity, target=collection
    ).exists()


@pytest.mark.django_db(databases="__all__")
def test_item_collections_visibility():
    with (
        patch("catalog.models.item.Item.update_index"),
        patch("journal.models.collection.Collection.sync_to_timeline"),
        patch("journal.models.collection.Collection.update_index"),
    ):
        owner = User.register(email="owner2@example.com", username="owneruser2")
        viewer = User.register(email="viewer2@example.com", username="vieweruser2")
        item = Edition.objects.create(title="Collections Item")
        public = Collection.objects.create(
            owner=owner.identity, title="Public Collection", brief="", visibility=0
        )
        follower_only = Collection.objects.create(
            owner=owner.identity,
            title="Follower Collection",
            brief="",
            visibility=1,
        )
        private = Collection.objects.create(
            owner=owner.identity, title="Private Collection", brief="", visibility=2
        )
        public.append_item(item)
        follower_only.append_item(item)
        private.append_item(item)

    viewer.identity.follow(owner.identity, True)
    app = Takahe.get_or_create_app(
        "Item Collection API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=viewer.identity.pk,
    )
    token = Takahe.refresh_token(app, viewer.identity.pk, viewer.pk)
    client = Client()

    response = client.get(
        f"/api/item/{item.uuid}/collection/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 2
    assert payload["pages"] == 1
    uuids = {c["uuid"] for c in payload["data"]}
    assert uuids == {public.uuid, follower_only.uuid}


@pytest.mark.django_db(databases="__all__")
def test_item_collections_owner_without_takahe_row():
    """takahe drops a remote actor's row before neodb clears its APIdentity;
    the owner must still serialize in between."""
    domain, _ = Domain.objects.get_or_create(
        domain="gone.example", defaults={"local": False}
    )
    remote = Identity.objects.create(
        actor_uri="https://gone.example/users/gone",
        local=False,
        username="gone",
        domain=domain,
        name="Gone Person",
        icon_uri="https://gone.example/avatar.png",
    )
    owner = Takahe.get_or_create_remote_apidentity(remote)
    assert owner is not None
    viewer = User.register(email="orphanviewer@example.com", username="orphanviewer")
    with (
        patch("catalog.models.item.Item.update_index"),
        patch("journal.models.collection.Collection.sync_to_timeline"),
        patch("journal.models.collection.Collection.update_index"),
    ):
        item = Edition.objects.create(title="Orphan Owner Item")
        collection = Collection.objects.create(
            owner=owner, title="Orphaned", brief="", visibility=0, local=False
        )
        collection.append_item(item)
    Identity.objects.filter(pk=owner.pk).delete()

    app = Takahe.get_or_create_app(
        "Orphan Owner API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=viewer.identity.pk,
    )
    token = Takahe.refresh_token(app, viewer.identity.pk, viewer.pk)
    response = Client().get(
        f"/api/item/{item.uuid}/collection/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert [c["uuid"] for c in data] == [collection.uuid]
    icon = SiteConfig.system.user_icon
    if icon.startswith("/"):
        icon = settings.SITE_INFO["site_url"] + icon
    assert data[0]["owner"]["username"] == "gone@gone.example"
    assert data[0]["owner"]["display_name"] == "gone"
    assert data[0]["owner"]["avatar"] == icon


@pytest.mark.django_db(databases="__all__")
def test_user_collections_api_visibility():
    with (
        patch("journal.models.collection.Collection.sync_to_timeline"),
        patch("journal.models.collection.Collection.update_index"),
    ):
        owner = User.register(email="collowner@example.com", username="collowner")
        follower = User.register(
            email="collfollower@example.com", username="collfollower"
        )
        stranger = User.register(
            email="collstranger@example.com", username="collstranger"
        )
        public = Collection.objects.create(
            owner=owner.identity, title="Public Collection", brief="", visibility=0
        )
        follower_only = Collection.objects.create(
            owner=owner.identity, title="Follower Collection", brief="", visibility=1
        )
        private = Collection.objects.create(
            owner=owner.identity, title="Private Collection", brief="", visibility=2
        )
    follower.identity.follow(owner.identity, True)

    app = Takahe.get_or_create_app(
        "User Collection API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=owner.identity.pk,
    )

    def get_collections(user=None):
        headers = {}
        if user:
            token = Takahe.refresh_token(app, user.identity.pk, user.pk)
            headers["Authorization"] = f"Bearer {token}"
        response = Client().get(
            f"/api/user/{owner.username}/collection/", headers=headers
        )
        assert response.status_code == 200
        return response.json()

    payload = get_collections(owner)
    assert payload["count"] == 3
    # most recently edited first, same order as the web page
    assert [c["uuid"] for c in payload["data"]] == [
        private.uuid,
        follower_only.uuid,
        public.uuid,
    ]
    owner_info = payload["data"][0]["owner"]
    assert owner_info["username"] == "collowner"
    assert owner_info["url"] == "/users/collowner/"
    assert owner_info["display_name"]
    assert owner_info["avatar"].startswith("http")

    payload = get_collections(follower)
    assert {c["uuid"] for c in payload["data"]} == {public.uuid, follower_only.uuid}

    payload = get_collections(stranger)
    assert {c["uuid"] for c in payload["data"]} == {public.uuid}

    # a token is required, like the rest of the /user/{handle} family
    response = Client().get(f"/api/user/{owner.username}/collection/")
    assert response.status_code == 401

    token = Takahe.refresh_token(app, stranger.identity.pk, stranger.pk)
    response = Client().get(
        "/api/user/nosuchuser/collection/",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404


@pytest.mark.django_db(databases="__all__")
def test_user_liked_collections_api():
    with (
        patch("journal.models.collection.Collection.sync_to_timeline"),
        patch("journal.models.collection.Collection.update_index"),
    ):
        owner = User.register(email="lkowner@example.com", username="lkowner")
        liker = User.register(email="lkliker@example.com", username="lkliker")
        stranger = User.register(email="lkstranger@example.com", username="lkstranger")
        ofollower = User.register(
            email="lkofollower@example.com", username="lkofollower"
        )
        public = Collection.objects.create(
            owner=owner.identity, title="Public Collection", brief="", visibility=0
        )
        follower_only = Collection.objects.create(
            owner=owner.identity, title="Follower Collection", brief="", visibility=1
        )
        private = Collection.objects.create(
            owner=owner.identity, title="Private Collection", brief="", visibility=2
        )
        unliked = Collection.objects.create(
            owner=owner.identity, title="Unliked Collection", brief="", visibility=0
        )
    for c in (public, follower_only, private):
        PieceInteraction.objects.create(
            target=c,
            identity=liker.identity,
            interaction_type="like",
            target_type="Collection",
        )
    ofollower.identity.follow(owner.identity, True)

    app = Takahe.get_or_create_app(
        "Liked Collection API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=liker.identity.pk,
    )

    def get_liked(user=None):
        headers = {}
        if user:
            token = Takahe.refresh_token(app, user.identity.pk, user.pk)
            headers["Authorization"] = f"Bearer {token}"
        response = Client().get(
            f"/api/user/{liker.username}/collection/liked/", headers=headers
        )
        assert response.status_code == 200
        return response.json()

    # the liker sees everything they liked, but not what they didn't
    payload = get_liked(liker)
    assert {c["uuid"] for c in payload["data"]} == {
        public.uuid,
        follower_only.uuid,
        private.uuid,
    }
    assert unliked.uuid not in {c["uuid"] for c in payload["data"]}
    liked_owner = payload["data"][0]["owner"]
    assert liked_owner["username"] == "lkowner"

    # others see liked collections gated by their own visibility to each
    # collection's owner, not their relation to the liker
    payload = get_liked(stranger)
    assert {c["uuid"] for c in payload["data"]} == {public.uuid}

    payload = get_liked(ofollower)
    assert {c["uuid"] for c in payload["data"]} == {public.uuid, follower_only.uuid}

    payload = get_liked(owner)
    assert {c["uuid"] for c in payload["data"]} == {
        public.uuid,
        follower_only.uuid,
        private.uuid,
    }

    # a token is required, like the rest of the /user/{handle} family
    response = Client().get(f"/api/user/{liker.username}/collection/liked/")
    assert response.status_code == 401

    token = Takahe.refresh_token(app, stranger.identity.pk, stranger.pk)
    response = Client().get(
        "/api/user/nosuchuser/collection/liked/",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 404


@pytest.mark.django_db(databases="__all__")
def test_tag_api_lifecycle():
    user = User.register(email="tagger@example.com", username="tagger")
    item = Edition.objects.create(title="Tagged Book")

    app = Takahe.get_or_create_app(
        "Tag API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.post(
        "/api/me/tag/",
        data=json.dumps({"title": "Speculative", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    tag_payload = response.json()
    tag_uuid = tag_payload["uuid"]

    response = client.get(
        "/api/me/tag/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["uuid"] == tag_uuid

    response = client.get(
        f"/api/me/tag/{tag_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert response.json()["uuid"] == tag_uuid

    response = client.put(
        f"/api/me/tag/{tag_uuid}",
        data=json.dumps({"title": "Speculative", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.post(
        f"/api/me/tag/{tag_uuid}/item/",
        data=json.dumps({"item_uuid": item.uuid}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.get(
        f"/api/me/tag/{tag_uuid}/item/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["item"]["uuid"] == item.uuid

    response = client.delete(
        f"/api/me/tag/{tag_uuid}/item/{item.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.delete(
        f"/api/me/tag/{tag_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert Tag.get_by_url(tag_uuid) is None


@pytest.mark.django_db(databases="__all__")
def test_tag_api_sort_recent():
    user = User.register(email="recenttags@example.com", username="recenttags")
    other = User.register(email="othertags@example.com", username="othertags")
    books = [Edition.objects.create(title=f"Recent Tag Book {i}") for i in range(3)]
    now = timezone.now()

    def use(owner: User, title: str, item: Edition, days_ago: int) -> None:
        tag, _ = Tag.objects.get_or_create(
            owner=owner.identity, title=title, defaults={"visibility": 0}
        )
        member, _ = tag.append_item(item)
        TagMember.objects.filter(pk=member.pk).update(
            created_time=now - timedelta(days=days_ago)
        )

    # creation (pk) order differs from both directions of the expected order
    use(user, "middle", books[0], 5)
    Tag.objects.create(owner=user.identity, title="unused", visibility=0)
    use(user, "old", books[0], 30)
    use(user, "stale", books[2], 20)
    use(user, "old", books[1], 1)
    use(other, "stale", books[0], 0)

    app = Takahe.get_or_create_app(
        "Tag Sort API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    def get(query: str):
        return client.get(f"/api/me/tag/?{query}", HTTP_AUTHORIZATION=f"Bearer {token}")

    def titles(response) -> list[str]:
        assert response.status_code == 200
        return [t["title"] for t in response.json()["data"]]

    response = get("sort=recent")
    assert titles(response) == ["old", "middle", "stale", "unused"]
    assert response.json()["count"] == 4

    response = get("")
    assert sorted(titles(response)) == ["middle", "old", "stale", "unused"]
    assert response.json()["count"] == 4

    response = get("sort=recent&page_size=1")
    assert titles(response) == ["old"]
    assert response.json()["pages"] == 4
    assert titles(get("sort=recent&page_size=1&page=2")) == ["middle"]

    assert titles(get("sort=recent&title=stale")) == ["stale"]

    assert get("sort=popular").status_code == 422


@pytest.mark.django_db(databases="__all__")
def test_shelf_api_mark_and_lookup():
    user = User.register(email="shelf@example.com", username="shelfuser")
    marked = Edition.objects.create(title="Shelf Book")
    unmarked = Edition.objects.create(title="Unmarked Book")

    app = Takahe.get_or_create_app(
        "Shelf API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.post(
        f"/api/me/shelf/item/{marked.uuid}",
        data=json.dumps(
            {
                "shelf_type": "wishlist",
                "visibility": 0,
                "comment_text": "note",
                "rating_grade": 0,
                "tags": ["speculative"],
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.get(
        f"/api/me/shelf/item/{marked.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["shelf_type"] == "wishlist"
    assert payload["item"]["uuid"] == marked.uuid
    assert payload["comment_text"] == "note"

    response = client.get(
        f"/api/me/shelf/items/{marked.uuid},{unmarked.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["item"]["uuid"] == marked.uuid


@pytest.mark.django_db(databases="__all__")
def test_collection_api_list_items_with_null_note():
    user = User.register(email="nullnote@example.com", username="nullnote")
    item = Edition.objects.create(title="Null Note Book")
    collection = Collection.objects.create(
        owner=user.identity, title="Null Note Collection", visibility=0
    )
    collection.append_item(item)
    member = collection.ordered_members[0]
    member.note = None
    member.save()

    response = Client().get(f"/api/collection/{collection.uuid}/item/")

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["item"]["uuid"] == item.uuid
    assert payload["data"][0]["note"] == ""


@pytest.mark.django_db(databases="__all__")
def test_collection_api_crud_and_items():
    user = User.register(email="collector@example.com", username="collector")
    item = Edition.objects.create(title="Collection Book")

    app = Takahe.get_or_create_app(
        "Collection CRUD API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.post(
        "/api/me/collection/",
        data=json.dumps(
            {
                "title": "API Collection",
                "brief": "Short description",
                "visibility": 0,
                "query": None,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    collection = response.json()
    collection_uuid = collection["uuid"]

    response = client.get(
        "/api/me/collection/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["uuid"] == collection_uuid

    response = client.get(
        f"/api/me/collection/{collection_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.put(
        f"/api/me/collection/{collection_uuid}",
        data=json.dumps(
            {
                "title": "API Collection Updated",
                "brief": "Updated description",
                "visibility": 0,
                "query": None,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert response.json()["title"] == "API Collection Updated"

    response = client.post(
        f"/api/me/collection/{collection_uuid}/item/",
        data=json.dumps({"item_uuid": item.uuid, "note": "hello"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.get(
        f"/api/me/collection/{collection_uuid}/item/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["item"]["uuid"] == item.uuid
    assert payload["data"][0]["note"] == "hello"

    response = Client().get(f"/api/collection/{collection_uuid}")

    assert response.status_code == 200
    detail = response.json()
    assert detail["uuid"] == collection_uuid
    assert detail["item_count_by_category"]["book"] == 1
    assert detail["item_count_by_category"]["movie"] == 0

    response = Client().get(f"/api/collection/{collection_uuid}/item/")

    assert response.status_code == 200
    assert response.json()["count"] == 1

    response = client.delete(
        f"/api/me/collection/{collection_uuid}/item/{item.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.get(
        f"/api/me/collection/{collection_uuid}/item/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert response.json()["count"] == 0

    response = client.delete(
        f"/api/me/collection/{collection_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    response = client.get(
        f"/api/me/collection/{collection_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 404


@pytest.mark.django_db(databases="__all__")
def test_collection_cover_api(tmp_path):
    owner = User.register(email="cover@example.com", username="coverowner")
    other = User.register(email="covop@example.com", username="coverother")
    collection = Collection.objects.create(
        owner=owner.identity,
        title="Cover Collection",
        brief="",
        visibility=0,
    )
    app = Takahe.get_or_create_app(
        "Collection Cover API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=owner.identity.pk,
    )
    token = Takahe.refresh_token(app, owner.identity.pk, owner.pk)
    other_token = Takahe.refresh_token(app, other.identity.pk, other.pk)
    client = Client()
    url = f"/api/me/collection/{collection.uuid}/cover"

    buf = BytesIO()
    Image.new("RGB", (2, 2), "red").save(buf, format="PNG")
    png = buf.getvalue()

    def upload(path, content, auth_token, filename="cover.png"):
        headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
        return client.put(
            path,
            data=encode_multipart(
                BOUNDARY,
                {"cover": SimpleUploadedFile(filename, content, "image/png")},
            ),
            content_type=MULTIPART_CONTENT,
            headers=headers,
        )

    with override_settings(MEDIA_ROOT=str(tmp_path)):
        response = upload(url, png, None)
        assert response.status_code == 401

        response = upload(url, png, other_token)
        assert response.status_code == 403

        missing = "7" * 22
        response = upload(f"/api/me/collection/{missing}/cover", png, token)
        assert response.status_code == 404

        response = upload(url, b"not an image", token)
        assert response.status_code == 400

        response = upload(url, b"\0" * (5 * 1024 * 1024 + 1), token)
        assert response.status_code == 400

        collection.refresh_from_db()
        assert str(collection.cover) == MISSING_COVER

        response = upload(url, png, token)
        assert response.status_code == 200
        assert response.json()["cover_image_url"]

        collection.refresh_from_db()
        assert str(collection.cover) != MISSING_COVER
        assert (collection.cover.name or "").endswith(".png")
        assert collection.catalog_item is not None
        assert collection.catalog_item.cover.name == collection.cover.name

        # extension-less filename gets normalized from the detected format
        response = upload(url, png, token, filename="blob")
        assert response.status_code == 200
        assert response.json()["cover_image_url"].endswith(".png")

        response = client.delete(url, HTTP_AUTHORIZATION=f"Bearer {other_token}")
        assert response.status_code == 403

        response = client.delete(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        assert response.status_code == 200
        assert response.json()["cover_image_url"] is None

        collection.refresh_from_db()
        assert str(collection.cover) == MISSING_COVER
        assert collection.catalog_item is not None
        assert str(collection.catalog_item.cover) == MISSING_COVER


@pytest.mark.django_db(databases="__all__")
def test_article_cover_api(tmp_path):
    owner = User.register(email="artcoverapi@example.com", username="artcoverapi")
    other = User.register(email="artcoverother@example.com", username="artcoverother")
    app = Takahe.get_or_create_app(
        "Article Cover API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=owner.identity.pk,
    )
    token = Takahe.refresh_token(app, owner.identity.pk, owner.pk)
    other_token = Takahe.refresh_token(app, other.identity.pk, other.pk)
    client = Client()

    buf = BytesIO()
    Image.new("RGB", (2, 2), "red").save(buf, format="PNG")
    png = buf.getvalue()

    def upload(path, content, auth_token, filename="cover.png"):
        headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
        return client.put(
            path,
            data=encode_multipart(
                BOUNDARY,
                {"cover": SimpleUploadedFile(filename, content, "image/png")},
            ),
            content_type=MULTIPART_CONTENT,
            headers=headers,
        )

    with override_settings(MEDIA_ROOT=str(tmp_path)):
        resp = client.post(
            "/api/me/article/",
            data=json.dumps({"title": "Cover Me", "body": "body", "visibility": 0}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert resp.status_code == 200
        created = resp.json()
        assert created["cover_image_url"] is None
        url = f"/api/me/article/{created['uuid']}/cover"

        assert upload(url, png, None).status_code == 401
        # article lookups are owner-scoped: a non-owner gets 404 (not 403),
        # matching update_article/delete_article so existence stays private
        assert upload(url, png, other_token).status_code == 404
        missing = "7" * 22
        assert upload(f"/api/me/article/{missing}/cover", png, token).status_code == 404
        assert upload(url, b"not an image", token).status_code == 400
        assert upload(url, b"\0" * (5 * 1024 * 1024 + 1), token).status_code == 400

        resp = upload(url, png, token)
        assert resp.status_code == 200
        assert resp.json()["cover_image_url"]

        # extension-less filename normalized from the detected format
        resp = upload(url, png, token, filename="blob")
        assert resp.status_code == 200
        assert resp.json()["cover_image_url"].endswith(".png")

        assert (
            client.delete(url, HTTP_AUTHORIZATION=f"Bearer {other_token}").status_code
            == 404
        )
        resp = client.delete(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        assert resp.status_code == 200
        assert resp.json()["cover_image_url"] is None


@pytest.mark.django_db(databases="__all__")
def test_collection_reorder_items():
    user = User.register(email="reorder@example.com", username="reorderer")
    book1 = Edition.objects.create(title="Reorder Book 1")
    book2 = Edition.objects.create(title="Reorder Book 2")
    book3 = Edition.objects.create(title="Reorder Book 3")
    collection = Collection.objects.create(
        owner=user.identity,
        title="Reorder Collection",
        brief="",
        visibility=0,
    )
    collection.append_item(book1)
    collection.append_item(book2)
    collection.append_item(book3)

    app = Takahe.get_or_create_app(
        "Collection Reorder API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.post(
        f"/api/me/collection/{collection.uuid}/reorder_items",
        data=json.dumps({"item_uuids": [book3.uuid, book1.uuid, book2.uuid]}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200

    ordered = [m.item.uuid for m in collection.ordered_members]
    assert ordered == [book3.uuid, book1.uuid, book2.uuid]


@pytest.mark.django_db(databases="__all__")
def test_collection_api_update_item_note():
    user = User.register(email="noteedit@example.com", username="noteeditor")
    book1 = Edition.objects.create(title="Note Book 1")
    book2 = Edition.objects.create(title="Note Book 2")
    outside = Edition.objects.create(title="Note Book Outside")
    collection = Collection.objects.create(
        owner=user.identity, title="Note Collection", brief="", visibility=0
    )
    collection.append_item(book1, note="original")
    collection.append_item(book2)

    app = Takahe.get_or_create_app(
        "Collection Note API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.put(
        f"/api/me/collection/{collection.uuid}/item/{book1.uuid}",
        data=json.dumps({"note": "updated"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["item"]["uuid"] == book1.uuid
    assert payload["note"] == "updated"
    # position is preserved
    members = list(collection.ordered_members)
    assert [m.item.uuid for m in members] == [book1.uuid, book2.uuid]
    assert members[0].note == "updated"

    # empty string clears the note
    response = client.put(
        f"/api/me/collection/{collection.uuid}/item/{book1.uuid}",
        data=json.dumps({"note": ""}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    assert response.json()["note"] == ""

    # item not in the collection -> 404
    response = client.put(
        f"/api/me/collection/{collection.uuid}/item/{outside.uuid}",
        data=json.dumps({"note": "nope"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 404

    # unknown item uuid -> 404
    response = client.put(
        f"/api/me/collection/{collection.uuid}/item/nonexistent",
        data=json.dumps({"note": "nope"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 404

    # unknown collection uuid -> 404
    response = client.put(
        f"/api/me/collection/nonexistent/item/{book1.uuid}",
        data=json.dumps({"note": "nope"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 404

    # another user's collection -> 403
    other = User.register(email="notother@example.com", username="noteother")
    other_app = Takahe.get_or_create_app(
        "Collection Note API Tests 2",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=other.identity.pk,
    )
    other_token = Takahe.refresh_token(other_app, other.identity.pk, other.pk)
    response = client.put(
        f"/api/me/collection/{collection.uuid}/item/{book1.uuid}",
        data=json.dumps({"note": "hijack"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {other_token}",
    )
    assert response.status_code == 403

    # dynamic collection -> 403
    dynamic = Collection.objects.create(
        owner=user.identity, title="Dynamic", brief="", visibility=0, query="q"
    )
    response = client.put(
        f"/api/me/collection/{dynamic.uuid}/item/{book1.uuid}",
        data=json.dumps({"note": "nope"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 403


@pytest.mark.django_db(databases="__all__")
def test_collection_reorder_items_validation():
    user = User.register(email="reorder2@example.com", username="reorderer2")
    book1 = Edition.objects.create(title="Reorder2 Book 1")
    book2 = Edition.objects.create(title="Reorder2 Book 2")
    extra = Edition.objects.create(title="Reorder2 Book Extra")
    collection = Collection.objects.create(
        owner=user.identity,
        title="Reorder2 Collection",
        brief="",
        visibility=0,
    )
    collection.append_item(book1)
    collection.append_item(book2)

    app = Takahe.get_or_create_app(
        "Collection Reorder Validation Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    # Duplicate uuids in payload -> 400
    response = client.post(
        f"/api/me/collection/{collection.uuid}/reorder_items",
        data=json.dumps({"item_uuids": [book1.uuid, book1.uuid]}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 400

    # Partial list missing book2 -> 400
    response = client.post(
        f"/api/me/collection/{collection.uuid}/reorder_items",
        data=json.dumps({"item_uuids": [book1.uuid]}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 400

    # Unknown uuid in payload -> 400
    response = client.post(
        f"/api/me/collection/{collection.uuid}/reorder_items",
        data=json.dumps({"item_uuids": [book1.uuid, extra.uuid]}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 400

    # Order remains untouched after rejected requests
    ordered = [m.item.uuid for m in collection.ordered_members]
    assert ordered == [book1.uuid, book2.uuid]


@pytest.mark.django_db(databases="__all__")
def test_collection_reorder_items_permissions():
    owner = User.register(email="reorder_owner@example.com", username="reorderowner")
    intruder = User.register(
        email="reorder_intruder@example.com", username="reorderintruder"
    )
    book1 = Edition.objects.create(title="Reorder3 Book 1")
    book2 = Edition.objects.create(title="Reorder3 Book 2")
    collection = Collection.objects.create(
        owner=owner.identity,
        title="Reorder3 Collection",
        brief="",
        visibility=0,
    )
    collection.append_item(book1)
    collection.append_item(book2)

    app = Takahe.get_or_create_app(
        "Collection Reorder Permission Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=intruder.identity.pk,
    )
    intruder_token = Takahe.refresh_token(app, intruder.identity.pk, intruder.pk)
    client = Client()

    # Non-owner -> 403
    response = client.post(
        f"/api/me/collection/{collection.uuid}/reorder_items",
        data=json.dumps({"item_uuids": [book2.uuid, book1.uuid]}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {intruder_token}",
    )
    assert response.status_code == 403

    # Missing collection -> 404
    response = client.post(
        "/api/me/collection/does-not-exist/reorder_items",
        data=json.dumps({"item_uuids": []}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {intruder_token}",
    )
    assert response.status_code == 404

    # Dynamic collection -> 403
    dynamic = Collection.objects.create(
        owner=intruder.identity,
        title="Dynamic Reorder",
        brief="",
        visibility=0,
        query="tag:any",
    )
    response = client.post(
        f"/api/me/collection/{dynamic.uuid}/reorder_items",
        data=json.dumps({"item_uuids": []}),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {intruder_token}",
    )
    assert response.status_code == 403


@pytest.mark.django_db(databases="__all__")
@pytest.mark.usefixtures("isolated_cache")
def test_collection_trending_endpoint():
    owner = User.register(email="trend@example.com", username="trenduser")
    collection = Collection.objects.create(
        owner=owner.identity,
        title="Trending Collection",
        brief="",
        visibility=0,
    )
    cache.set("featured_collections", [collection.pk], timeout=None)

    response = Client().get("/api/trending/collection/")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["uuid"] == collection.uuid


@pytest.mark.django_db(databases="__all__")
def test_book_progress_api_get_set_clear_and_logs():
    user = User.register(email="progress-api@example.com", username="progressapi")
    item = Edition.objects.create(title="Progress API Book")
    mark = Mark(user.identity, item)
    mark.update(ShelfType.PROGRESS, "API comment", 8, visibility=0)
    initial_post_id = mark.latest_post_id
    initial_post_count = Post.objects.count()

    app = Takahe.get_or_create_app(
        "Progress API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()
    authorization = f"Bearer {token}"

    response = client.get(
        f"/api/me/shelf/item/{item.uuid}/progress",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    assert response.json() == {
        "type": None,
        "value": None,
    }

    response = client.post(
        f"/api/me/shelf/item/{item.uuid}/progress",
        data=json.dumps({"type": "page", "value": "125"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    assert response.json() == {
        "type": "page",
        "value": "125",
    }
    assert Post.objects.count() == initial_post_count
    assert Mark(user.identity, item).latest_post_id == initial_post_id

    response = client.get(
        f"/api/me/shelf/item/{item.uuid}/logs",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    latest_log = response.json()["data"][-1]
    assert latest_log["progress_type"] == "page"
    assert latest_log["progress_value"] == "125"
    assert latest_log["comment_text"] is None
    assert latest_log["rating_grade"] is None

    response = client.delete(
        f"/api/me/shelf/item/{item.uuid}/progress",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    assert response.json() == {"message": "OK"}
    assert Mark(user.identity, item).progress_value is None
    assert Post.objects.count() == initial_post_count

    response = client.get(
        f"/api/me/shelf/item/{item.uuid}/logs",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    latest_log = response.json()["data"][-1]
    assert latest_log["progress_type"] is None
    assert latest_log["progress_value"] is None
    assert latest_log["comment_text"] is None
    assert latest_log["rating_grade"] is None

    # progress is not restricted to items on the in-progress shelf
    Mark(user.identity, item).update(ShelfType.COMPLETE, visibility=0)
    response = client.post(
        f"/api/me/shelf/item/{item.uuid}/progress",
        data=json.dumps({"type": "page", "value": "126"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    assert response.json() == {
        "type": "page",
        "value": "126",
    }

    response = client.get(
        f"/api/me/shelf/item/{item.uuid}/progress",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    assert response.json() == {
        "type": "page",
        "value": "126",
    }

    response = client.get(
        f"/api/me/shelf/item/{item.uuid}/logs",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    latest_log = response.json()["data"][-1]
    assert latest_log["shelf_type"] == "complete"
    assert latest_log["progress_value"] == "126"

    # progress belongs to a mark, so an unmarked item has none
    unmarked = Edition.objects.create(title="Unmarked Progress Book")
    response = client.get(
        f"/api/me/shelf/item/{unmarked.uuid}/progress",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 404

    response = client.post(
        f"/api/me/shelf/item/{unmarked.uuid}/progress",
        data=json.dumps({"type": "page", "value": "1"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 400


@pytest.mark.django_db(databases="__all__")
def test_shelf_api_list_delete_and_logs():
    user = User.register(email="shelf-list@example.com", username="shelfuser2")
    item = Edition.objects.create(title="Shelf Log Book")
    Mark(user.identity, item).update(ShelfType.WISHLIST, visibility=0)

    app = Takahe.get_or_create_app(
        "Shelf API List Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.get(
        "/api/me/shelf/wishlist",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["item"]["uuid"] == item.uuid

    response = client.get(
        f"/api/user/{user.username}/shelf/wishlist",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1

    response = client.get(
        f"/api/me/shelf/item/{item.uuid}/logs",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] >= 1

    response = client.delete(
        f"/api/me/shelf/item/{item.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.get(
        f"/api/me/shelf/item/{item.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 404


def _shelf_api_token(user: User, name: str) -> str:
    app = Takahe.get_or_create_app(
        name, "https://example.org", "https://example.org/callback", user.identity.pk
    )
    return Takahe.refresh_token(app, user.identity.pk, user.pk)


def _first_mark(path: str, token: str) -> dict:
    response = Client().get(path, HTTP_AUTHORIZATION=f"Bearer {token}")
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    return payload["data"][0]


@pytest.mark.django_db(databases="__all__")
def test_user_shelf_api_hides_private_tags_comment_and_rating():
    """A tag, comment and rating narrower than a visible mark stay private."""
    owner = User.register(email="shelf-own@example.com", username="shelfowner")
    follower = User.register(email="shelf-fol@example.com", username="shelffollower")
    stranger = User.register(email="shelf-str@example.com", username="shelfstranger")
    follower.identity.follow(owner.identity, True)
    item = Edition.objects.create(title="Shelf Privacy Book")
    Mark(owner.identity, item).update(
        ShelfType.COMPLETE, comment_text="for me only", rating_grade=8, visibility=0
    )
    Tag.objects.create(
        owner=owner.identity, title="open-tag", visibility=0
    ).append_item(item)
    Tag.objects.create(
        owner=owner.identity, title="secret-tag", visibility=2
    ).append_item(item)
    path = f"/api/user/{owner.username}/shelf/complete"
    tokens = {
        u: _shelf_api_token(u, f"Shelf Privacy {u.username}")
        for u in (owner, follower, stranger)
    }

    def set_visibility(visibility: int) -> None:
        Comment.objects.filter(owner=owner.identity, item=item).update(
            visibility=visibility
        )
        Rating.objects.filter(owner=owner.identity, item=item).update(
            visibility=visibility
        )

    # as left by an import that narrows the comment but not the mark
    set_visibility(2)
    for viewer in (follower, stranger):
        mark = _first_mark(path, tokens[viewer])
        assert mark["tags"] == ["open-tag"]
        assert mark["comment_text"] is None
        assert mark["rating_grade"] is None
    for own_path in (path, "/api/me/shelf/complete"):
        mark = _first_mark(own_path, tokens[owner])
        assert mark["tags"] == ["open-tag", "secret-tag"]
        assert mark["comment_text"] == "for me only"
        assert mark["rating_grade"] == 8

    set_visibility(1)
    mark = _first_mark(path, tokens[follower])
    assert (mark["comment_text"], mark["rating_grade"]) == ("for me only", 8)
    mark = _first_mark(path, tokens[stranger])
    assert (mark["comment_text"], mark["rating_grade"]) == (None, None)

    set_visibility(0)
    mark = _first_mark(path, tokens[stranger])
    assert (mark["comment_text"], mark["rating_grade"]) == ("for me only", 8)
    assert mark["tags"] == ["open-tag"]


@pytest.mark.django_db(databases="__all__")
def test_read_apis_on_merged_item_redirect_with_302():
    user = User.register(email="shelf-merged@example.com", username="shelfuser3")
    merged_item = Edition.objects.create(title="Merged Away Book")
    target_item = Edition.objects.create(title="Surviving Book")
    merged_item.merge_to(target_item)

    app = Takahe.get_or_create_app(
        "Shelf API Merge Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    paths = [
        "/api/me/shelf/item/{}",
        "/api/me/shelf/item/{}/progress",
        "/api/me/shelf/item/{}/logs",
        "/api/me/review/item/{}",
        "/api/me/note/item/{}/",
        "/api/item/{}/posts/",
    ]
    for path in paths:
        location = path.format(target_item.uuid)
        response = client.get(
            path.format(merged_item.uuid),
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        assert response.status_code == 302, path
        assert response["Location"] == location
        assert response.json() == {"message": "Item merged", "url": location}


@pytest.mark.django_db(databases="__all__")
def test_write_apis_on_merged_item_redirect_with_307():
    """Writes get 307, so the client can replay method and body as-is."""
    user = User.register(email="merged-write@example.com", username="mergeduser")
    merged_item = Edition.objects.create(title="Merged Away Book 2")
    target_item = Edition.objects.create(title="Surviving Book 2")
    merged_item.merge_to(target_item)

    app = Takahe.get_or_create_app(
        "Merged Write API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    authorization = f"Bearer {token}"
    client = Client()

    cases = [
        ("post", "/api/me/shelf/item/{}", {"shelf_type": "complete", "visibility": 0}),
        (
            "post",
            "/api/me/shelf/item/{}/progress",
            {"type": "page", "value": "10"},
        ),
        ("delete", "/api/me/shelf/item/{}/progress", None),
        (
            "post",
            "/api/me/review/item/{}",
            {"title": "Title", "body": "Body", "visibility": 0},
        ),
        (
            "post",
            "/api/me/note/item/{}/",
            {"title": "Title", "content": "Content", "visibility": 0},
        ),
        ("delete", "/api/me/shelf/item/{}", None),
        ("delete", "/api/me/review/item/{}", None),
    ]
    for method, path, payload in cases:
        url = path.format(merged_item.uuid)
        location = path.format(target_item.uuid)
        kwargs = {"HTTP_AUTHORIZATION": authorization}
        if payload is not None:
            kwargs["data"] = json.dumps(payload)
            kwargs["content_type"] = "application/json"
        response = getattr(client, method)(url, **kwargs)
        assert response.status_code == 307, url
        assert response["Location"] == location
        assert response.json() == {"message": "Item merged", "url": location}

    # nothing was written to the merged-away item
    assert Mark(user.identity, merged_item).shelf_type is None
    assert not Review.objects.filter(item=merged_item).exists()
    assert not Note.objects.filter(item=merged_item).exists()


@pytest.mark.django_db(databases="__all__")
def test_write_apis_on_deleted_item_return_404():
    user = User.register(email="deleted-write@example.com", username="deleteduser")
    item = Edition.objects.create(title="Deleted Write Book")
    item.is_deleted = True
    item.save()

    app = Takahe.get_or_create_app(
        "Deleted Write API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    authorization = f"Bearer {token}"
    client = Client()

    response = client.post(
        f"/api/me/shelf/item/{item.uuid}",
        data=json.dumps({"shelf_type": "complete", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 404

    response = client.post(
        f"/api/me/review/item/{item.uuid}",
        data=json.dumps({"title": "Title", "body": "Body", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 404

    response = client.post(
        f"/api/me/note/item/{item.uuid}/",
        data=json.dumps({"title": "Title", "content": "Content", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 404

    for path in ("/api/me/shelf/item/{}", "/api/me/review/item/{}"):
        url = path.format(item.uuid)
        response = client.delete(url, HTTP_AUTHORIZATION=authorization)
        assert response.status_code == 404, url


@pytest.mark.django_db(databases="__all__")
def test_note_api_crud():
    user = User.register(email="note@example.com", username="noteuser")
    item = Edition.objects.create(title="Note Book")

    app = Takahe.get_or_create_app(
        "Note API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.post(
        f"/api/me/note/item/{item.uuid}/",
        data=json.dumps(
            {
                "title": "Note Title",
                "content": "Note Content",
                "sensitive": False,
                "progress_type": None,
                "progress_value": None,
                "visibility": 0,
                "post_to_fediverse": False,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    note_uuid = response.json()["uuid"]

    response = client.get(
        f"/api/me/note/item/{item.uuid}/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["uuid"] == note_uuid

    response = client.put(
        f"/api/me/note/{note_uuid}",
        data=json.dumps(
            {
                "title": "Updated Note",
                "content": "Updated Content",
                "sensitive": False,
                "progress_type": None,
                "progress_value": None,
                "visibility": 0,
                "post_to_fediverse": False,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert response.json()["title"] == "Updated Note"

    response = client.delete(
        f"/api/me/note/{note_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.get(
        f"/api/me/note/item/{item.uuid}/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    assert response.json()["count"] == 0
    assert Note.objects.filter(uid__isnull=False, item=item).count() == 0


@pytest.mark.django_db(databases="__all__")
def test_review_api_several_reviews_of_one_item():
    user = User.register(email="reviews@example.com", username="reviewsuser")
    other = User.register(email="reviews2@example.com", username="reviewsother")
    item = Edition.objects.create(title="Twice Reviewed Book")
    app = Takahe.get_or_create_app(
        "Review API Tests",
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

    def body(title: str) -> str:
        return json.dumps({"title": title, "content": title, "visibility": 0})

    def send(method: str, path: str, title: str, **extra):
        return getattr(client, method)(
            path, data=body(title), content_type="application/json", **extra
        )

    collection = f"/api/me/review/item/{item.uuid}/"
    first = send("post", collection, "First", **auth)
    second = send("post", collection, "Second", **auth)
    assert first.status_code == 200 and second.status_code == 200
    first_uuid, second_uuid = first.json()["uuid"], second.json()["uuid"]
    assert first_uuid != second_uuid

    listed = client.get(collection, **auth).json()
    assert [r["uuid"] for r in listed["data"]] == [second_uuid, first_uuid]

    # the item-keyed endpoints act on the newest review and add no row
    legacy = f"/api/me/review/item/{item.uuid}"
    assert client.get(legacy, **auth).json()["uuid"] == second_uuid
    assert send("post", legacy, "Second, edited", **auth).status_code == 200
    assert Review.objects.filter(owner=user.identity, item=item).count() == 2
    titles = dict(Review.objects.filter(item=item).values_list("title", "body"))
    assert set(titles) == {"Second, edited", "First"}

    one = f"/api/me/review/{first_uuid}"
    assert send("put", one, "Hijacked", **other_auth).status_code == 404
    assert client.delete(one, **other_auth).status_code == 404
    updated = send("put", one, "First, edited", **auth)
    assert updated.status_code == 200
    assert updated.json()["title"] == "First, edited"
    titles = set(Review.objects.filter(item=item).values_list("title", flat=True))
    assert titles == {"Second, edited", "First, edited"}

    assert client.delete(one, **auth).status_code == 200
    assert client.delete(one, **auth).status_code == 404
    remaining = Review.objects.filter(owner=user.identity, item=item)
    assert [r.uuid for r in remaining.all()] == [second_uuid]
    assert client.delete(legacy, **auth).status_code == 200
    assert not remaining.exists()


@pytest.mark.django_db(databases="__all__")
def test_review_api_crud_and_public_fetch():
    user = User.register(email="review@example.com", username="reviewuser")
    item = Edition.objects.create(title="Review Book")

    app = Takahe.get_or_create_app(
        "Review API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.post(
        f"/api/me/review/item/{item.uuid}",
        data=json.dumps(
            {
                "title": "Review Title",
                "body": "Review Body",
                "visibility": 0,
                "created_time": None,
                "post_to_fediverse": False,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.get(
        "/api/me/review/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["item"]["uuid"] == item.uuid

    response = client.get(
        f"/api/me/review/item/{item.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    review = Review.objects.get(owner=user.identity, item=item)
    response = Client().get(f"/api/review/{review.uuid}")

    assert response.status_code == 200
    assert response.json()["url"].endswith(review.uuid)

    response = client.delete(
        f"/api/me/review/item/{item.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    response = client.get(
        f"/api/me/review/item/{item.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 404


@pytest.mark.django_db(databases="__all__")
def test_article_api_crud_and_public_fetch():
    user = User.register(email="articleuser@example.com", username="articleuser")

    app = Takahe.get_or_create_app(
        "Article API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.post(
        "/api/me/article/",
        data=json.dumps(
            {
                "title": "Article Title",
                "body": "Article **body** in markdown",
                "summary": "A short summary",
                "visibility": 0,
                "tags": ["Foo", "bar"],
                "post_to_fediverse": False,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    created = response.json()
    article_uuid = created["uuid"]
    assert created["title"] == "Article Title"
    assert created["body"] == "Article **body** in markdown"
    assert created["summary"] == "A short summary"
    assert created["tags"] == ["Foo", "bar"]
    assert "<strong>body</strong>" in created["html_content"]

    response = client.get(
        "/api/me/article/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["data"][0]["uuid"] == article_uuid

    response = client.get(
        f"/api/me/article/{article_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200

    response = client.put(
        f"/api/me/article/{article_uuid}",
        data=json.dumps(
            {
                "title": "Article Title Updated",
                "body": "Updated body",
                "visibility": 0,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    assert response.json()["title"] == "Article Title Updated"

    response = Client().get(f"/api/article/{article_uuid}")

    assert response.status_code == 200
    assert response.json()["url"].endswith(article_uuid)

    response = client.delete(
        f"/api/me/article/{article_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )

    assert response.status_code == 200
    response = client.get(
        f"/api/me/article/{article_uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 404


@pytest.mark.django_db(databases="__all__")
def test_article_api_visibility():
    owner = User.register(email="articleowner@example.com", username="articleowner")
    viewer = User.register(email="articleviewer@example.com", username="articleviewer")

    article = Article.update_local_article(
        owner=owner.identity,
        title="Private Article",
        body="secret",
        visibility=2,
    )

    owner_app = Takahe.get_or_create_app(
        "Article Owner App",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=owner.identity.pk,
    )
    owner_token = Takahe.refresh_token(owner_app, owner.identity.pk, owner.pk)
    viewer_app = Takahe.get_or_create_app(
        "Article Viewer App",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=viewer.identity.pk,
    )
    viewer_token = Takahe.refresh_token(viewer_app, viewer.identity.pk, viewer.pk)

    # owner can fetch their own private article via the public endpoint
    response = Client().get(
        f"/api/article/{article.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {owner_token}",
    )
    assert response.status_code == 200

    # another user cannot fetch a private article
    response = Client().get(
        f"/api/article/{article.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {viewer_token}",
    )
    assert response.status_code == 403

    # anonymous cannot fetch a private article
    response = Client().get(f"/api/article/{article.uuid}")
    assert response.status_code == 403

    # another user cannot reach it via the owner-scoped endpoint; it returns
    # 404 (not 403) so the endpoint can't be used to probe article existence
    response = Client().get(
        f"/api/me/article/{article.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {viewer_token}",
    )
    assert response.status_code == 404


@pytest.mark.django_db(databases="__all__")
def test_article_api_sanitizes_body_and_validates_length():
    user = User.register(email="articlesan@example.com", username="articlesan")
    app = Takahe.get_or_create_app(
        "Article Sanitize API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    # a markdown image with a relative (invalid) src is sanitized on the API
    # path, just like the web compose form
    response = client.post(
        "/api/me/article/",
        data=json.dumps(
            {
                "title": "Sanitized",
                "body": "see ![pic](secret.png) here",
                "visibility": 0,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    body = response.json()["body"]
    assert "![pic](secret.png)" not in body
    assert "==[invalid image: secret.png]==" in body

    # an over-long title is rejected with a clean 422, not an uncaught DB 500
    response = client.post(
        "/api/me/article/",
        data=json.dumps(
            {
                "title": "x" * 501,
                "body": "ok",
                "visibility": 0,
            }
        ),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 422


@pytest.mark.django_db(databases="__all__")
class TestApplicationOnPosts:
    """Test that posts created via API have the application field set."""

    @pytest.fixture(autouse=True)
    def setup_data(self):
        self.user = User.register(email="apptest@example.com", username="apptestuser")
        self.item = Edition.objects.create(title="App Test Book")
        self.app = Takahe.get_or_create_app(
            "Test App",
            "https://testapp.example.org",
            "https://testapp.example.org/callback",
            owner_pk=self.user.identity.pk,
        )
        self.token = Takahe.refresh_token(self.app, self.user.identity.pk, self.user.pk)
        self.client = Client()

    def _get_post(self, piece) -> Post:
        post_id = piece.latest_post_id
        assert post_id is not None
        post = Takahe.get_post(post_id)
        assert post is not None
        return post

    def test_mark_stores_application(self):
        response = self.client.post(
            f"/api/me/shelf/item/{self.item.uuid}",
            data=json.dumps({"shelf_type": "wishlist", "visibility": 0, "tags": []}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        assert response.status_code == 200

        mark = Mark(self.user.identity, self.item)
        post = self._get_post(mark.shelfmember)
        assert post.application_id == self.app.pk

        mastodon_json = post.to_mastodon_json()
        assert mastodon_json["application"] == {
            "name": "Test App",
            "website": "https://testapp.example.org",
        }

    def test_review_stores_application(self):
        response = self.client.post(
            f"/api/me/review/item/{self.item.uuid}",
            data=json.dumps(
                {
                    "title": "Review Title",
                    "body": "Review Body",
                    "visibility": 0,
                    "post_to_fediverse": False,
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        assert response.status_code == 200

        review = Review.objects.get(owner=self.user.identity, item=self.item)
        post = self._get_post(review)
        assert post.application_id == self.app.pk

        mastodon_json = post.to_mastodon_json()
        assert mastodon_json["application"] == {
            "name": "Test App",
            "website": "https://testapp.example.org",
        }

    def test_note_stores_application(self):
        response = self.client.post(
            f"/api/me/note/item/{self.item.uuid}/",
            data=json.dumps(
                {
                    "title": "Note Title",
                    "content": "Note Content",
                    "sensitive": False,
                    "visibility": 0,
                    "post_to_fediverse": False,
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        assert response.status_code == 200

        note = Note.objects.get(owner=self.user.identity, item=self.item)
        post = self._get_post(note)
        assert post.application_id == self.app.pk

        mastodon_json = post.to_mastodon_json()
        assert mastodon_json["application"] == {
            "name": "Test App",
            "website": "https://testapp.example.org",
        }

    def test_collection_stores_application(self):
        response = self.client.post(
            "/api/me/collection/",
            data=json.dumps(
                {"title": "App Collection", "brief": "desc", "visibility": 0}
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        assert response.status_code == 200
        collection_uuid = response.json()["uuid"]

        collection = Collection.get_by_url(collection_uuid)
        post = self._get_post(collection)
        assert post.application_id == self.app.pk

        mastodon_json = post.to_mastodon_json()
        assert mastodon_json["application"] == {
            "name": "Test App",
            "website": "https://testapp.example.org",
        }

    def test_post_without_application(self):
        """Posts created outside API should have application=None."""
        mark = Mark(self.user.identity, self.item)
        mark.update(ShelfType.WISHLIST, visibility=0)

        mark = Mark(self.user.identity, self.item)
        post = self._get_post(mark.shelfmember)
        assert post.application_id is None

        mastodon_json = post.to_mastodon_json()
        assert mastodon_json["application"] is None


@pytest.mark.django_db(databases="__all__")
def test_optional_auth_on_public_endpoints():
    """Test that public-read endpoints accept optional Bearer tokens."""
    with (
        patch("catalog.models.item.Item.update_index"),
        patch("journal.models.collection.Collection.sync_to_timeline"),
        patch("journal.models.collection.Collection.update_index"),
    ):
        owner = User.register(email="optauth@example.com", username="optauthowner")
        viewer = User.register(email="optviewer@example.com", username="optauthviewer")
        item = Edition.objects.create(title="OptAuth Book")

        public_collection = Collection.objects.create(
            owner=owner.identity,
            title="Public Collection",
            brief="",
            visibility=0,
        )
        follower_collection = Collection.objects.create(
            owner=owner.identity,
            title="Follower Collection",
            brief="",
            visibility=1,
        )
        public_collection.append_item(item, note="")
        follower_collection.append_item(item, note="")

    Review.update_item_review(
        item, owner.identity, "Public Review", "body", visibility=0
    )
    review = Review.objects.get(owner=owner.identity, item=item)

    viewer.identity.follow(owner.identity, True)
    app = Takahe.get_or_create_app(
        "OptAuth API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=viewer.identity.pk,
    )
    token = Takahe.refresh_token(app, viewer.identity.pk, viewer.pk)
    anon = Client()
    authed = Client()

    # 1. Authenticated user sees public collection
    response = authed.get(
        f"/api/collection/{public_collection.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    assert response.json()["uuid"] == public_collection.uuid

    # 2. Authenticated follower sees follower-only collection
    response = authed.get(
        f"/api/collection/{follower_collection.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    assert response.json()["uuid"] == follower_collection.uuid

    # 3. Authenticated follower sees follower-only collection items
    response = authed.get(
        f"/api/collection/{follower_collection.uuid}/item/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200

    # 4. Anonymous user sees public collection
    response = anon.get(f"/api/collection/{public_collection.uuid}")
    assert response.status_code == 200

    # 5. Anonymous user gets 403 for follower-only collection
    response = anon.get(f"/api/collection/{follower_collection.uuid}")
    assert response.status_code == 403

    # 6. Authenticated user sees review via public endpoint
    response = authed.get(
        f"/api/review/{review.uuid}",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200

    # 7. Anonymous user sees public review
    response = anon.get(f"/api/review/{review.uuid}")
    assert response.status_code == 200

    # 8. Anonymous user can access /item/{uuid}/collection/ (public only)
    response = anon.get(f"/api/item/{item.uuid}/collection/")
    assert response.status_code == 200
    payload = response.json()
    uuids = {c["uuid"] for c in payload["data"]}
    assert public_collection.uuid in uuids
    assert follower_collection.uuid not in uuids

    # 9. Authenticated follower sees more collections for item
    response = authed.get(
        f"/api/item/{item.uuid}/collection/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    payload = response.json()
    uuids = {c["uuid"] for c in payload["data"]}
    assert public_collection.uuid in uuids
    assert follower_collection.uuid in uuids

    # 10. Invalid token returns 401 on optional-auth endpoints
    response = anon.get(
        f"/api/collection/{public_collection.uuid}",
        HTTP_AUTHORIZATION="Bearer invalidtoken123",
    )
    assert response.status_code == 401

    response = anon.get(
        f"/api/review/{review.uuid}",
        HTTP_AUTHORIZATION="Bearer invalidtoken123",
    )
    assert response.status_code == 401

    response = anon.get(
        f"/api/item/{item.uuid}/collection/",
        HTTP_AUTHORIZATION="Bearer invalidtoken123",
    )
    assert response.status_code == 401


@pytest.mark.django_db(databases="__all__")
class TestItemPostsApi:
    @pytest.fixture(autouse=True)
    def setup_data(self):
        def user(name):
            return User.register(email=f"{name}@example.com", username=name)

        self.item = Edition.objects.create(title="Item Posts")
        self.viewer = user("ipviewer")
        marker, plain, reviewer, friend, loner, noter = (
            user(n)
            for n in (
                "ipmarker",
                "ipplain",
                "ipreviewer",
                "ipfriend",
                "iploner",
                "ipnoter",
            )
        )
        self.viewer.identity.follow(friend.identity, True)

        def mark(u, comment, visibility=0):
            m = Mark(u.identity, self.item)
            m.update(ShelfType.COMPLETE, comment, None, [], visibility)
            assert m.shelfmember
            return m.shelfmember.latest_post_id

        self.marked = mark(marker, "commented mark")
        self.plain = mark(plain, None)
        self.friend = mark(friend, "followers only", visibility=1)
        review = Review.update_item_review(
            self.item, reviewer.identity, "Title", "Body", visibility=0
        )
        assert review
        self.review = review.latest_post_id
        # a comment without a mark, as a remote user or an episode comment makes
        comment = Comment.objects.create(
            owner=loner.identity, item=self.item, text="lone", visibility=0
        )
        post = Post.objects.create(
            author_id=loner.identity.pk,
            local=False,
            object_uri="https://remote.example/comment/1",
            content="lone",
            visibility=Post.Visibilities.public,
            state="fanned_out",
        )
        comment.link_post_id(post.pk)
        self.lone = post.pk
        self.note = Note.objects.create(
            owner=noter.identity, item=self.item, content="note", visibility=0
        ).latest_post_id
        collection = Collection.objects.create(
            owner=marker.identity, title="With item", visibility=0
        )
        collection.append_item(self.item)
        self.collection = collection.latest_post_id
        self.noter = noter
        self.token = Takahe.refresh_token(
            Takahe.get_or_create_app(
                "Item Posts Tests",
                "https://example.org",
                "https://example.org/callback",
                owner_pk=self.viewer.identity.pk,
            ),
            self.viewer.identity.pk,
            self.viewer.pk,
        )

    def fetch(self, query="", auth=False):
        headers = {"Authorization": f"Bearer {self.token}"} if auth else {}
        response = Client().get(
            f"/api/item/{self.item.uuid}/posts/{query}", headers=headers
        )
        assert response.status_code == 200
        return response.json()

    def ids(self, payload):
        return {int(p["id"]) for p in payload["data"]}

    def test_default_types_are_comment_and_review(self):
        payload = self.fetch()
        assert self.ids(payload) == {self.marked, self.lone, self.review}
        assert payload["count"] == 3
        assert payload["pages"] == 1

    def test_types(self):
        assert self.ids(self.fetch("?type=mark")) == {self.marked, self.plain}
        assert self.ids(self.fetch("?type=note")) == {self.note}
        assert self.ids(self.fetch("?type=collection")) == {self.collection}
        assert self.ids(self.fetch("?type=bogus,review")) == {self.review}

    def test_commented_mark_counts_once(self):
        payload = self.fetch("?type=mark,comment")
        assert self.ids(payload) == {self.marked, self.plain, self.lone}
        assert payload["count"] == len(payload["data"]) == 3

    def test_followers_only_visible_to_follower(self):
        assert self.friend not in self.ids(self.fetch("?type=mark"))
        assert self.friend in self.ids(self.fetch("?type=mark", auth=True))

    def test_owner_not_anonymous_viewable(self):
        self.noter.identity.anonymous_viewable = False
        self.noter.identity.save(update_fields=["anonymous_viewable"])
        assert self.fetch("?type=note")["count"] == 0
        assert self.ids(self.fetch("?type=note", auth=True)) == {self.note}

    def test_newest_first_and_paged(self, monkeypatch):
        monkeypatch.setattr("journal.apis.post.ITEM_POSTS_PAGE_SIZE", 2)
        now = timezone.now()
        for age, model in enumerate((Review, Comment)):
            model.objects.filter(item=self.item).update(
                created_time=now - timedelta(days=age + 1)
            )
        first = self.fetch()
        assert [int(p["id"]) for p in first["data"]] == [self.marked, self.review]
        assert first["count"] == 3
        assert first["pages"] == 2
        assert [int(p["id"]) for p in self.fetch("?page=2")["data"]] == [self.lone]

    def test_deleted_post_is_skipped(self):
        Post.objects.filter(pk=self.review).update(state="deleted")
        payload = self.fetch("?type=review")
        assert payload["data"] == []
        assert payload["count"] == 1

    def link(self, limit=None, auth=False):
        params = {"url": self.item.absolute_url}
        if limit:
            params["limit"] = limit
        headers = {"Authorization": f"Bearer {self.token}"} if auth else {}
        response = Client().get("/api/v1/timelines/link", params, headers=headers)
        assert response.status_code == 200
        return [int(p["id"]) for p in response.json()]

    def test_link_timeline_has_every_type(self):
        everyone = {
            self.marked,
            self.plain,
            self.lone,
            self.review,
            self.note,
            self.collection,
        }
        assert set(self.link()) == everyone
        assert set(self.link(auth=True)) == everyone | {self.friend}

    def test_link_timeline_limit(self):
        newest = self.link()
        assert len(newest) == 6
        assert self.link(limit=2) == newest[:2]

    def test_invalid_token(self):
        response = Client().get(
            f"/api/item/{self.item.uuid}/posts/",
            HTTP_AUTHORIZATION="Bearer invalidtoken",
        )
        assert response.status_code == 401


@pytest.mark.django_db(databases="__all__")
@pytest.mark.usefixtures("isolated_cache")
def test_collection_trending_excludes_non_public():
    owner = User.register(email="trend2@example.com", username="trenduser2")
    public_collection = Collection.objects.create(
        owner=owner.identity,
        title="Public Trending",
        brief="",
        visibility=0,
    )
    private_collection = Collection.objects.create(
        owner=owner.identity,
        title="Private Trending",
        brief="",
        visibility=2,
    )
    # simulate a stale discover-job cache that still lists a collection
    # whose owner made it non-public afterwards
    cache.set(
        "featured_collections",
        [public_collection.pk, private_collection.pk],
        timeout=None,
    )

    response = Client().get("/api/trending/collection/")

    assert response.status_code == 200
    uuids = [c["uuid"] for c in response.json()]
    assert public_collection.uuid in uuids
    assert private_collection.uuid not in uuids


@pytest.mark.django_db(databases="__all__")
def test_featured_collection_hidden_after_owner_restricts():
    owner = User.register(email="fcowner@example.com", username="fcowner")
    viewer = User.register(email="fcviewer@example.com", username="fcviewer")
    collection = Collection.objects.create(
        owner=owner.identity,
        title="Was Public",
        brief="",
        visibility=0,
    )
    FeaturedCollection.objects.create(owner=viewer.identity, target=collection)

    app = Takahe.get_or_create_app(
        "Featured Visibility Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=viewer.identity.pk,
    )
    token = Takahe.refresh_token(app, viewer.identity.pk, viewer.pk)
    client = Client()

    response = client.get(
        "/api/me/collection/featured/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    assert [c["uuid"] for c in response.json()] == [collection.uuid]

    collection.visibility = 2
    collection.save(update_fields=["visibility"])

    response = client.get(
        "/api/me/collection/featured/",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.django_db(databases="__all__")
def test_content_schemas_share_identity_and_body_field_names():
    """B5/B6: one name for the body text, and an addressable id everywhere."""
    user = User.register(email="shapes@example.com", username="shapesuser")
    item = Edition.objects.create(title="Shapes Book")

    app = Takahe.get_or_create_app(
        "Schema Shape Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    authorization = f"Bearer {token}"
    client = Client()

    # the current name is accepted on input
    response = client.post(
        f"/api/me/review/item/{item.uuid}",
        data=json.dumps({"title": "T", "content": "Review Content", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200

    review = client.get(
        f"/api/me/review/item/{item.uuid}", HTTP_AUTHORIZATION=authorization
    ).json()
    assert review["content"] == review["body"] == "Review Content"
    # the uuid the dedicated GET route needs, no longer only parseable out of api_url
    assert review["api_url"] == f"/api/review/{review['uuid']}"
    assert review["id"].endswith(review["api_url"].replace("/api", ""))
    assert review["owner"]["username"] == "shapesuser"

    response = client.get(f"/api/review/{review['uuid']}")
    assert response.status_code == 200

    # the deprecated name still is too
    response = client.post(
        "/api/me/article/",
        data=json.dumps({"title": "A", "body": "Article Body", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    article = response.json()
    assert article["content"] == article["body"] == "Article Body"
    assert article["owner"]["username"] == "shapesuser"
    assert article["id"].endswith(article["url"])

    response = client.post(
        "/api/me/collection/",
        data=json.dumps({"title": "C", "brief": "Collection Brief", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    collection = response.json()
    assert collection["description"] == collection["brief"] == "Collection Brief"
    assert collection["id"].endswith(collection["url"])

    response = client.post(
        f"/api/me/note/item/{item.uuid}/",
        data=json.dumps({"title": "N", "content": "Note Content", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    note = response.json()
    assert note["api_url"] == f"/api/me/note/{note['uuid']}"
    assert note["owner"]["username"] == "shapesuser"

    response = client.post(
        f"/api/me/shelf/item/{item.uuid}",
        data=json.dumps({"shelf_type": "complete", "visibility": 0}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    mark = client.get(
        f"/api/me/shelf/item/{item.uuid}", HTTP_AUTHORIZATION=authorization
    ).json()
    assert mark["owner"]["username"] == "shapesuser"


@pytest.mark.django_db(databases="__all__")
def test_featured_collections_paginate_only_when_asked():
    """B2: the bare list stays the default so existing clients keep working."""
    user = User.register(email="featshape@example.com", username="featshapeuser")
    with (
        patch("journal.models.collection.Collection.sync_to_timeline"),
        patch("journal.models.collection.Collection.update_index"),
    ):
        collection = Collection.objects.create(
            owner=user.identity, title="Featured", brief="", visibility=0
        )

    app = Takahe.get_or_create_app(
        "Featured Shape Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    authorization = f"Bearer {token}"
    client = Client()
    client.post(
        f"/api/me/collection/featured/{collection.uuid}",
        HTTP_AUTHORIZATION=authorization,
    )

    response = client.get(
        "/api/me/collection/featured/", HTTP_AUTHORIZATION=authorization
    )
    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload, list)
    assert [c["uuid"] for c in payload] == [collection.uuid]

    response = client.get(
        "/api/me/collection/featured/?page=1", HTTP_AUTHORIZATION=authorization
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["count"] == 1
    assert payload["pages"] == 1
    assert [c["uuid"] for c in payload["data"]] == [collection.uuid]

    response = client.get(
        "/api/me/collection/featured/?page=9", HTTP_AUTHORIZATION=authorization
    )
    assert response.json() == {"data": [], "pages": 1, "count": 1}

    response = client.get(
        "/api/me/collection/featured/?page=0", HTTP_AUTHORIZATION=authorization
    )
    assert response.status_code == 400


@pytest.mark.django_db(databases="__all__")
def test_collection_item_write_responses_agree():
    """B15: add and update both answer with a Result."""
    user = User.register(email="citem@example.com", username="citemuser")
    item = Edition.objects.create(title="Collection Item Book")
    with (
        patch("journal.models.collection.Collection.sync_to_timeline"),
        patch("journal.models.collection.Collection.update_index"),
    ):
        collection = Collection.objects.create(
            owner=user.identity, title="Items", brief="", visibility=0
        )

    app = Takahe.get_or_create_app(
        "Collection Item Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    authorization = f"Bearer {token}"
    client = Client()

    response = client.post(
        f"/api/me/collection/{collection.uuid}/item/",
        data=json.dumps({"item_uuid": item.uuid, "note": "first"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    assert response.json()["message"] == "OK"

    response = client.put(
        f"/api/me/collection/{collection.uuid}/item/{item.uuid}",
        data=json.dumps({"note": "second"}),
        content_type="application/json",
        HTTP_AUTHORIZATION=authorization,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["message"] == "OK"
    # the pre-Result body is still there for older clients
    assert payload["note"] == "second"
    assert payload["item"]["uuid"] == item.uuid


@pytest.mark.django_db(databases="__all__")
def test_timeline_link_allows_anonymous():
    """C5: it declared required auth while every /catalog/ neighbour is open."""
    response = Client().get(
        "/api/v1/timelines/link?url=https://example.org/nothing-here"
    )
    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.django_db(databases="__all__")
def test_user_profile_is_public_while_its_subroutes_are_not():
    """D1: the profile is readable without a token, everything under it is not."""
    user = User.register(email="pubprof@example.com", username="pubprofuser")
    app = Takahe.get_or_create_app(
        "Profile Auth Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client()

    response = client.get(f"/api/user/{user.username}")
    assert response.status_code == 200
    payload = response.json()
    assert payload["username"] == "pubprofuser"
    assert payload["url"] == "/users/pubprofuser/"

    # a token still works and still gets the blocking checks
    response = client.get(
        f"/api/user/{user.username}", HTTP_AUTHORIZATION=f"Bearer {token}"
    )
    assert response.status_code == 200
    assert response.json()["username"] == "pubprofuser"

    assert client.get("/api/user/nosuchuser").status_code == 404

    # every subroute of the same handle keeps requiring one
    for path in (
        "/api/user/{}/calendar",
        "/api/user/{}/shelf/wishlist",
        "/api/user/{}/collection/",
        "/api/user/{}/collection/liked/",
    ):
        url = path.format(user.username)
        assert client.get(url).status_code == 401, url

    # an identity that opted out of anonymous viewing is not served either
    user.identity.anonymous_viewable = False
    user.identity.save(update_fields=["anonymous_viewable"])
    assert client.get(f"/api/user/{user.username}").status_code == 401
    response = client.get(
        f"/api/user/{user.username}", HTTP_AUTHORIZATION=f"Bearer {token}"
    )
    assert response.status_code == 200


@pytest.mark.django_db(databases="__all__")
def test_write_apis_reject_values_longer_than_columns():
    user = User.register(email="long-write@example.com", username="longwriteuser")
    item = Edition.objects.create(title="Long Write Book")
    app = Takahe.get_or_create_app(
        "Long Write API Tests",
        "https://example.org",
        "https://example.org/callback",
        owner_pk=user.identity.pk,
    )
    token = Takahe.refresh_token(app, user.identity.pk, user.pk)
    client = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
    cases = [
        (
            f"/api/me/review/item/{item.uuid}",
            {"title": "x" * 501, "content": "Body", "visibility": 0},
        ),
        (
            f"/api/me/note/item/{item.uuid}/",
            {
                "title": "Title",
                "content": "Content",
                "progress_type": "page",
                "progress_value": "1" * 501,
                "visibility": 0,
            },
        ),
        (
            "/api/me/collection/",
            {"title": "x" * 1001, "description": "", "visibility": 0},
        ),
        (
            "/api/me/collection/",
            {"title": "T", "description": "", "query": "q" * 1001, "visibility": 0},
        ),
    ]
    for path, payload in cases:
        response = client.post(path, payload, content_type="application/json")
        assert response.status_code == 422, path
    assert not Review.objects.filter(owner=user.identity).exists()
    assert not Note.objects.filter(owner=user.identity).exists()
    assert not Collection.objects.filter(owner=user.identity).exists()
