import base64
import hashlib
import json
from uuid import uuid4
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import django_rq
import pytest
import requests
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from django.db import transaction

from common.models import SiteConfig
from mastodon import withdrawals
from mastodon.models import MastodonAccount, MastodonApplication, Platform
from mastodon.models import mastodon as api
from users.models import User

DOMAIN = "mk.example"
ORIGIN = f"https://{DOMAIN}"
SCOPE = "read:account read:following read:mutes read:blocks write:notes write:drive"
METADATA = {
    "issuer": ORIGIN,
    "authorization_endpoint": ORIGIN + "/oauth/authorize",
    "token_endpoint": ORIGIN + "/oauth/token",
    "scopes_supported": SCOPE.split(),
    "code_challenge_methods_supported": ["S256"],
}


def response(status, body):
    return Mock(status_code=status, json=Mock(return_value=body))


@pytest.mark.parametrize(
    "changes",
    [
        {"token_endpoint": "https://other.example/oauth/token"},
        {"issuer": "https://other.example"},
        {"scopes_supported": ["read:accounts"]},
        {"code_challenge_methods_supported": ["plain"]},
    ],
)
def test_incompatible_oauth_metadata(monkeypatch, changes):
    monkeypatch.setattr(api, "is_valid_url", lambda url: True)
    monkeypatch.setattr(api, "get", lambda *a, **kw: response(200, METADATA | changes))
    assert not api.supports_misskey_oauth(DOMAIN)


@pytest.mark.django_db(databases="__all__")
def test_misskey_link_and_returning_login(client, monkeypatch):
    monkeypatch.setattr(SiteConfig.system, "mastodon_login_whitelist", [])
    monkeypatch.setattr(api, "is_valid_url", lambda url: True)
    get = Mock(side_effect=[response(404, {}), response(200, METADATA)])
    monkeypatch.setattr(api, "get", get)
    profile = {
        "id": "abc123",
        "username": "mio",
        "name": "Mio",
        "host": None,
        "description": "Books & tea",
        "avatarUrl": ORIGIN + "/avatar.png",
        "isLocked": True,
    }
    post = Mock(
        side_effect=[
            response(200, {"access_token": "first"}),
            response(200, profile),
            response(200, {"access_token": "next"}),
            response(200, profile | {"name": "Mio Reader"}),
        ]
    )
    monkeypatch.setattr(api, "post", post)
    monkeypatch.setattr(api.Takahe, "fetch_remote_identity", Mock())
    monkeypatch.setattr(User, "sync_accounts_later", Mock())

    user = User.register(username="reader", email="reader@example.net")
    client.force_login(user)
    start = client.post(reverse("mastodon:reconnect"), {"domain": DOMAIN}, secure=True)
    assert [c.args[0] for c in get.call_args_list] == [
        ORIGIN + "/api/v1/instance",
        ORIGIN + "/.well-known/oauth-authorization-server",
    ]
    assert MastodonApplication.objects.get(domain_name=DOMAIN).is_misskey
    assert start.status_code == 302
    parsed = urlsplit(start["Location"])
    assert parsed.netloc == DOMAIN and parsed.path == "/oauth/authorize"
    auth = parse_qs(parsed.query)
    assert auth["scope"] == [SCOPE]
    assert auth["code_challenge_method"] == ["S256"]
    verifier = client.session["misskey_code_verifier"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert auth["code_challenge"] == [challenge.rstrip(b"=").decode()]
    client_page = client.get(urlsplit(auth["client_id"][0]).path)
    assert (
        f'rel="redirect_uri" href="{reverse("mastodon:oauth")}"'.encode()
        in client_page.content
    )

    callback = {"code": "grant", "state": auth["state"][0], "iss": ORIGIN}
    assert (
        client.get(reverse("mastodon:oauth"), callback, secure=True).status_code == 302
    )
    exchange, verify = post.call_args_list
    assert exchange.args[0] == ORIGIN + "/oauth/token"
    assert exchange.kwargs["data"] == {
        "grant_type": "authorization_code",
        "code": "grant",
        "code_verifier": verifier,
        "client_id": auth["client_id"][0],
        "scope": SCOPE,
        "redirect_uri": auth["redirect_uri"][0],
    }
    assert verify.args[0] == ORIGIN + "/api/i"
    assert verify.kwargs["headers"]["Authorization"] == "Bearer first"
    linked = MastodonAccount.objects.get(user=user)
    assert (linked.uid, linked.handle, linked.display_name) == (
        "abc123",
        f"mio@{DOMAIN}",
        "Mio",
    )
    assert linked.avatar == profile["avatarUrl"] and linked.locked
    assert user.mastodon == linked
    assert "misskey_code_verifier" not in client.session
    client.get(reverse("mastodon:oauth"), callback, secure=True)
    assert post.call_count == 2

    client.logout()
    monkeypatch.setattr(
        "mastodon.views.mastodon.verify_login_proof", lambda *args: True
    )
    start = client.post(reverse("mastodon:login"), {"domain": DOMAIN}, secure=True)
    callback["state"] = parse_qs(urlsplit(start["Location"]).query)["state"][0]
    assert (
        client.get(reverse("mastodon:oauth"), callback, secure=True).status_code == 302
    )
    assert client.session["_auth_user_id"] == str(user.pk)
    linked.refresh_from_db()
    assert linked.display_name == "Mio Reader"
    assert linked.access_token == "next"
    assert get.call_count == 2


@pytest.mark.parametrize(
    "profile",
    [
        {},
        {"id": "a", "username": "remote", "host": "other.example"},
        {"id": "a", "username": "user@other.example"},
    ],
)
def test_invalid_misskey_identity_is_rejected(profile):
    assert api._misskey_profile(profile, DOMAIN) is None


@pytest.mark.django_db(databases="__all__")
def test_new_misskey_user_enters_shared_registration_flow(client, monkeypatch):
    MastodonApplication.objects.create(
        domain_name=DOMAIN, api_domain=DOMAIN, is_misskey=True
    )
    monkeypatch.setattr(api, "is_valid_url", lambda url: True)
    monkeypatch.setattr(api.Takahe, "fetch_remote_identity", Mock())
    monkeypatch.setattr(
        "mastodon.views.mastodon.verify_login_proof", lambda *args: True
    )
    monkeypatch.setattr(SiteConfig.system, "registration_captcha_items", 0)
    post = Mock(
        side_effect=[
            response(200, {"access_token": "new"}),
            response(200, {"id": "abc", "username": "newreader", "host": None}),
        ]
    )
    monkeypatch.setattr(api, "post", post)
    start = client.post(reverse("mastodon:login"), {"domain": DOMAIN}, secure=True)
    state = parse_qs(urlsplit(start["Location"]).query)["state"][0]
    result = client.get(
        reverse("mastodon:oauth"), {"state": state, "code": "grant"}, secure=True
    )
    assert result["Location"] == reverse("users:register")
    account = MastodonAccount.from_dict(client.session["verified_account"])
    assert account and account.platform == Platform.MASTODON
    assert account.handle == f"newreader@{DOMAIN}" and account.uid == "abc"


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("wrong", ["state", "issuer", "missing_verifier"])
def test_invalid_misskey_callback_never_exchanges_code(client, monkeypatch, wrong):
    MastodonApplication.objects.create(domain_name=DOMAIN, is_misskey=True)
    session = client.session
    session["mastodon_domain"] = DOMAIN
    session["mastodon_oauth_state"] = "expected"
    if wrong != "missing_verifier":
        session["misskey_code_verifier"] = "verifier"
    session.save()
    post = Mock()
    monkeypatch.setattr(api, "post", post)
    monkeypatch.setattr(api, "is_valid_url", lambda url: True)
    result = client.get(
        reverse("mastodon:oauth"),
        {
            "code": "grant",
            "state": "wrong" if wrong == "state" else "expected",
            "iss": "https://other.example" if wrong == "issuer" else ORIGIN,
        },
    )
    assert b"Authentication failed" in result.content
    assert "verified_account" not in client.session
    post.assert_not_called()


@pytest.mark.django_db(databases="__all__")
def test_fallback_when_instance_api_exists_but_app_registration_is_unavailable(
    monkeypatch,
):
    monkeypatch.setattr(SiteConfig.system, "mastodon_login_whitelist", [])
    monkeypatch.setattr(api, "is_valid_url", lambda url: True)
    get = Mock(
        side_effect=[
            response(200, {"uri": DOMAIN, "version": "4.0"}),
            response(200, METADATA),
        ]
    )
    monkeypatch.setattr(api, "get", get)
    post = Mock(return_value=response(404, {}))
    monkeypatch.setattr(api, "post", post)
    app = api.get_or_create_fediverse_application(DOMAIN)
    assert app.is_misskey and app.domain_name == DOMAIN
    assert post.call_args.args == (ORIGIN + "/api/v1/apps",)
    assert get.call_args.args == (ORIGIN + "/.well-known/oauth-authorization-server",)


@pytest.fixture
def withdrawal_queue(monkeypatch):
    # Django tests can share Redis with workers. Give each test its own set.
    key = f"test:misskey:withdrawals:{uuid4()}"
    monkeypatch.setattr(withdrawals, "PENDING_KEY", key)
    redis = django_rq.get_connection("mastodon")
    yield redis
    redis.delete(key)


@pytest.fixture
def linked_misskey(withdrawal_queue):
    MastodonApplication.objects.create(
        domain_name=DOMAIN, api_domain=DOMAIN, is_misskey=True
    )
    user = User.register(username="mkreader", email="mkreader@example.com")
    account = MastodonAccount(
        user=user,
        uid="reader",
        domain=DOMAIN,
        handle=f"reader@{DOMAIN}",
    )
    account.access_token = "oauth-token"
    account.save()
    return account


@pytest.fixture
def native_api(monkeypatch):
    from mastodon import misskey

    monkeypatch.setattr(
        misskey, "is_valid_url", lambda url: url.startswith(ORIGIN + "/api/")
    )
    calls = Mock()
    monkeypatch.setattr(misskey, "post", calls)
    return calls


@pytest.mark.django_db(databases="__all__")
def test_relationship_pages_are_applied_to_matching_neodb_users(
    linked_misskey, native_api
):
    acct = linked_misskey

    def linked_user(name, host):
        u = User.register(username=name, email=name + "@example.com")
        MastodonAccount.objects.create(
            user=u, uid=name, domain=host, handle=f"{name}@{host}"
        )
        return u.identity.pk

    friend = linked_user("friend", DOMAIN)
    muted = linked_user("quiet", "remote.example")
    blocked = linked_user("blocked", DOMAIN)
    instance_muted = linked_user("instancequiet", "muted.example")
    first_page = [
        {"id": str(i), "followee": {"username": "u" + str(i), "host": None}}
        for i in range(100)
    ]
    native_api.side_effect = [
        response(200, [{"id": "a", "follower": {"username": "fan", "host": None}}]),
        response(200, first_page),
        response(200, [{"id": "b", "followee": {"username": "friend", "host": None}}]),
        response(
            200, [{"id": "c", "mutee": {"username": "quiet", "host": "remote.example"}}]
        ),
        response(200, [{"id": "d", "blockee": {"username": "blocked", "host": None}}]),
    ]
    acct.account_data["muted_instances"] = ["muted.example"]
    acct.save(update_fields=["account_data"])
    assert acct.refresh_graph()
    acct.refresh_from_db()
    assert acct.followers == [f"fan@{DOMAIN}"]
    assert len(acct.following) == 101
    assert native_api.call_args_list[2].kwargs["json"] == {
        "userId": acct.uid,
        "limit": 100,
        "untilId": "99",
    }
    acct.sync_graph()
    me = acct.user.identity.pk
    assert api.Takahe.get_existing_following_ids(me, [friend]) == {friend}
    assert api.Takahe.get_existing_muting_ids(me, [muted, instance_muted]) == {
        muted,
        instance_muted,
    }
    assert api.Takahe.get_existing_blocking_ids(me, [blocked, instance_muted]) == {
        blocked
    }

    native_api.side_effect = [
        response(200, []),
        response(403, {"error": {"code": "PERMISSION_DENIED"}}),
    ]
    assert not acct.refresh_graph()
    assert len(acct.following) == 101 and acct.followers == [f"fan@{DOMAIN}"]
    acct.refresh_from_db()
    assert len(acct.following) == 101


@pytest.mark.django_db(databases="__all__")
def test_journal_crossposts_create_replace_and_retry(
    linked_misskey, native_api, django_capture_on_commit_callbacks
):
    from catalog.models import Edition
    from journal.models import Comment, CrosspostRetry

    acct = linked_misskey
    comment = Comment.objects.create(
        owner=acct.user.identity,
        item=Edition.objects.create(title="Book"),
        text="Review",
        visibility=1,
    )
    native_api.return_value = response(200, {"createdNote": {"id": "first"}})
    comment._sync_to_social_accounts(0, ["mastodon"])
    assert native_api.call_args.args[0] == ORIGIN + "/api/notes/create"
    assert native_api.call_args.kwargs["json"]["visibility"] == "followers"
    assert (
        native_api.call_args.kwargs["headers"]["Authorization"] == "Bearer oauth-token"
    )
    comment.refresh_from_db()
    assert comment.metadata["mastodon_url"] == ORIGIN + "/notes/first"

    # A rejected replacement keeps the original and the normal retry entry.
    native_api.return_value = response(403, {"error": {"code": "PERMISSION_DENIED"}})
    comment._sync_to_social_accounts(1, ["mastodon"])
    assert native_api.call_count == 2
    assert (
        CrosspostRetry.objects.get(piece=comment).error_type
        == CrosspostRetry.ErrorType.auth
    )
    comment.refresh_from_db()
    assert comment.metadata["mastodon_id"] == "first"

    native_api.side_effect = [
        response(200, {"createdNote": {"id": "second"}}),
        response(204, None),
    ]
    with django_capture_on_commit_callbacks(execute=True):
        comment._sync_to_social_accounts(0, ["mastodon"])
    comment.refresh_from_db()
    assert comment.metadata["mastodon_id"] == "second"
    assert native_api.call_args.args[0] == ORIGIN + "/api/notes/delete"
    assert native_api.call_args.kwargs["json"] == {"noteId": "first"}
    assert not CrosspostRetry.objects.filter(piece=comment).exists()


@pytest.mark.django_db(databases="__all__")
def test_native_renote_uses_resolved_note_and_recognizes_retry(
    linked_misskey, native_api
):
    url = "https://books.example/@reader/posts/1/"
    target = response(200, {"type": "Note", "object": {"id": "remote", "uri": url}})
    native_api.side_effect = [
        target,
        response(200, []),
        response(200, {"createdNote": {"id": "share"}}),
        target,
        response(200, [{"id": "share", "userId": linked_misskey.uid}]),
    ]
    assert linked_misskey.boost(url) == (True, "")
    assert linked_misskey.boost(url) == (True, "")
    assert native_api.call_args_list[2].kwargs["json"]["renoteId"] == "remote"
    assert native_api.call_count == 5


@pytest.mark.django_db(databases="__all__")
def test_specified_recipients_media_and_reply(linked_misskey, native_api):
    from journal.models.common import VisibilityType

    native_api.side_effect = [
        response(200, {"id": "remote-user"}),
        response(200, {"id": "file"}),
        response(200, {"createdNote": {"id": "direct"}}),
    ]
    file = ("photo.png", b"image", "image/png")
    linked_misskey.post(
        "Hello @mio@other.example.\nThanks!",
        VisibilityType.Private,
        reply_to_id="parent",
        spoiler_text="Spoiler",
        sensitive=True,
        attachments=[file],
    )
    lookup, upload, create = native_api.call_args_list
    assert lookup.kwargs["json"] == {"username": "mio", "host": "other.example"}
    assert (
        upload.kwargs["files"] == {"file": file}
        and upload.kwargs["data"]["isSensitive"] == "true"
    )
    assert create.kwargs["json"] == {
        "text": "Hello @mio@other.example.\nThanks!",
        "visibility": "specified",
        "localOnly": False,
        "replyId": "parent",
        "cw": "Spoiler",
        "fileIds": ["file"],
        "visibleUserIds": ["remote-user"],
    }


def test_read_only_login_does_not_request_write_permissions():
    from mastodon.misskey import misskey_scope

    assert set(misskey_scope("read:accounts read:follows").split()) == {
        "read:account",
        "read:following",
    }


@pytest.mark.django_db(databases="__all__")
def test_sync_with_only_follow_permissions(linked_misskey, native_api, monkeypatch):
    monkeypatch.setattr(SiteConfig.system, "mastodon_client_scope", "read:follows")
    native_api.side_effect = [
        response(200, []),
        response(200, [{"followee": {"username": "friend", "host": None}}]),
    ]
    assert linked_misskey.refresh_graph()
    assert linked_misskey.following == [f"friend@{DOMAIN}"]
    assert [c.args[0] for c in native_api.call_args_list] == [
        ORIGIN + "/api/users/followers",
        ORIGIN + "/api/users/following",
    ]


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("narrowed", [False, True])
def test_failed_create_withdraws_only_obsolete_audience(
    linked_misskey,
    native_api,
    django_capture_on_commit_callbacks,
    narrowed,
    withdrawal_queue,
):
    from catalog.models import Edition
    from journal.models import Comment, CrosspostRetry
    from mastodon.jobs import RetryMisskeyNoteDeletions

    comment = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Audience"),
        text="edit",
        visibility=1,
        metadata={
            "mastodon_publisher": [DOMAIN, "reader"],
            "mastodon_id": "old",
            "mastodon_visibility": 0 if narrowed else 1,
        },
    )
    native_api.side_effect = [
        response(403, {"error": {"code": "PERMISSION_DENIED"}}),
        requests.Timeout(),
    ]
    with django_capture_on_commit_callbacks(execute=True):
        comment._sync_to_social_accounts(1, ["mastodon"])
    comment.refresh_from_db()
    assert (
        CrosspostRetry.objects.get(piece=comment).error_type
        == CrosspostRetry.ErrorType.auth
    )
    if narrowed:
        assert "mastodon_id" not in comment.metadata
        [pending] = withdrawal_queue.zrange(withdrawals.PENDING_KEY, 0, -1)
        assert json.loads(pending) == [linked_misskey.withdrawal_key, "old", comment.pk]
        withdrawal_queue.zadd(withdrawals.PENDING_KEY, {pending: 0})
        native_api.side_effect = [response(204, None)]
        RetryMisskeyNoteDeletions().run()
        assert native_api.call_args.kwargs["json"] == {"noteId": "old"}
        assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)
    else:
        assert comment.metadata["mastodon_id"] == "old"
        assert native_api.call_count == 1


@pytest.mark.django_db(databases="__all__")
def test_lost_delete_response_retries_only_the_old_id(
    linked_misskey, native_api, django_capture_on_commit_callbacks, withdrawal_queue
):
    from catalog.models import Edition
    from journal.models import Comment

    comment = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Retry"),
        text="edit",
        visibility=1,
        metadata={"mastodon_publisher": [DOMAIN, "reader"], "mastodon_id": "old"},
    )
    native_api.side_effect = [
        response(200, {"createdNote": {"id": "new"}}),
        requests.Timeout(),
        requests.Timeout(),
        response(404, {"error": {"code": "NO_SUCH_NOTE"}}),
    ]
    with django_capture_on_commit_callbacks(execute=True):
        comment._sync_to_social_accounts(0, ["mastodon"])
    comment.refresh_from_db()
    assert comment.metadata["mastodon_id"] == "new"
    [pending] = withdrawal_queue.zrange(withdrawals.PENDING_KEY, 0, -1)
    withdrawals.attempt(pending)
    withdrawals.attempt(pending)
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)
    for call in native_api.call_args_list[1:]:
        assert call.args[0] == ORIGIN + "/api/notes/delete"
        assert call.kwargs["json"] == {"noteId": "old"}


@pytest.mark.django_db(databases="__all__")
def test_failed_fediverse_delete_continues_bluesky_cleanup(linked_misskey, monkeypatch):
    from journal.models import Piece
    from mastodon.models import BlueskyAccount

    user = linked_misskey.user
    BlueskyAccount.objects.create(
        user=user, uid="did-1", domain="bsky.social", handle="reader.bsky.social"
    )
    monkeypatch.setattr(
        MastodonAccount, "delete_post", Mock(side_effect=PermissionDenied())
    )
    delete_post = Mock()
    delete_record = Mock()
    monkeypatch.setattr(BlueskyAccount, "delete_post", delete_post)
    monkeypatch.setattr(BlueskyAccount, "delete_record", delete_record)
    Piece._delete_crossposts(
        user.pk, {"mastodon_id": "old", "bluesky_id": "post"}, [("collection", "key")]
    )
    delete_post.assert_called_once_with("post")
    delete_record.assert_called_once_with("collection", "key")


@pytest.mark.django_db(databases="__all__")
def test_short_delete_rate_limit(
    linked_misskey, native_api, monkeypatch, django_capture_on_commit_callbacks
):
    limited = response(429, {"error": {"code": "RATE_LIMIT_EXCEEDED"}})
    limited.headers = {"Retry-After": "1"}
    native_api.side_effect = [limited, response(204, None)]
    sleep = Mock()
    monkeypatch.setattr("mastodon.misskey.sleep", sleep)
    with django_capture_on_commit_callbacks(execute=True):
        linked_misskey.delete_post("old")
    sleep.assert_called_once_with(1)
    assert native_api.call_args_list[0] == native_api.call_args_list[1]


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_overlapping_misskey_edits_retire_each_prior_note(
    linked_misskey, native_api, withdrawal_queue
):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from threading import Event

    from django.db import connection, connections

    from catalog.models import Edition
    from journal.models import Comment

    comment = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Concurrent"),
        text="edit",
        visibility=1,
        metadata={"mastodon_publisher": [DOMAIN, "reader"], "mastodon_id": "old"},
    )
    creating_first = Event()
    second_reached_lock = Event()
    created = []
    deleted = []

    def remote(url, *, json, headers):
        if url.endswith("/notes/create"):
            note_id = str(len(created) + 1)
            created.append(note_id)
            if note_id == "1":
                creating_first.set()
                assert second_reached_lock.wait(10)
            return response(200, {"createdNote": {"id": note_id}})
        assert url.endswith("/notes/delete")
        deleted.append(json["noteId"])
        return response(204, None)

    def observe_lock(execute, sql, params, many, context):
        if "FOR UPDATE" in sql:
            second_reached_lock.set()
        return execute(sql, params, many, context)

    def edit(*, second=False):
        try:
            piece = Comment.objects.get(pk=comment.pk)
            with connection.execute_wrapper(observe_lock) if second else nullcontext():
                piece._sync_to_social_accounts(0, ["mastodon"])
        finally:
            connections.close_all()

    native_api.side_effect = remote
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(edit)
        assert creating_first.wait(10)
        second = pool.submit(edit, second=True)
        first.result(timeout=15)
        second.result(timeout=15)

    comment.refresh_from_db()
    assert comment.metadata["mastodon_id"] == "2"
    assert sorted(deleted) == ["1", "old"]
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)


@pytest.mark.django_db(databases="__all__")
def test_deleting_stale_piece_withdraws_latest_note(
    linked_misskey, native_api, django_capture_on_commit_callbacks
):
    from catalog.models import Edition
    from journal.models import Comment

    comment = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Withdraw"),
        text="edit",
        metadata={"mastodon_publisher": [DOMAIN, "reader"], "mastodon_id": "old"},
    )
    Comment.objects.filter(pk=comment.pk).update(
        metadata={"mastodon_publisher": [DOMAIN, "reader"], "mastodon_id": "latest"}
    )
    native_api.return_value = response(204, None)
    with django_capture_on_commit_callbacks(execute=True):
        comment.delete()
    native_api.assert_called_once()
    assert native_api.call_args.kwargs["json"] == {"noteId": "latest"}


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("commit_edit", [True, False])
def test_redis_recovers_edit_without_commit_callback(
    linked_misskey, native_api, withdrawal_queue, commit_edit
):
    from catalog.models import Edition
    from journal.models import Comment

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Recovery"),
        text="edited",
        visibility=1,
        metadata={"mastodon_publisher": [DOMAIN, "reader"], "mastodon_id": "old"},
    )

    def publish(url, **kwargs):
        assert url.endswith("/notes/create")
        [pending] = withdrawal_queue.zrange(withdrawals.PENDING_KEY, 0, -1)
        assert json.loads(pending) == [linked_misskey.withdrawal_key, "old", piece.pk]
        return response(200, {"createdNote": {"id": "new"}})

    native_api.side_effect = publish
    with transaction.atomic():
        piece._sync_to_social_accounts(0, ["mastodon"])
        transaction.set_rollback(not commit_edit)

    # No on_commit callback runs inside the enclosing Django test transaction.
    # The periodic worker gets just the Redis entries and the surviving DB state.
    native_api.side_effect = None
    native_api.return_value = response(204, None)
    withdrawals.retry_due()
    piece.refresh_from_db()
    assert piece.metadata["mastodon_id"] == ("new" if commit_edit else "old")
    assert native_api.call_count == 2
    assert native_api.call_args.kwargs["json"]["noteId"] == (
        "old" if commit_edit else "new"
    )
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)


@pytest.mark.django_db(databases="__all__")
def test_rolled_back_piece_deletion_preserves_note(
    linked_misskey, native_api, withdrawal_queue
):
    from catalog.models import Edition
    from journal.models import Comment

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Keep"),
        text="keep",
        metadata={"mastodon_publisher": [DOMAIN, "reader"], "mastodon_id": "old"},
    )
    with transaction.atomic():
        piece.delete()
        transaction.set_rollback(True)
    assert withdrawal_queue.zcard(withdrawals.PENDING_KEY) == 1
    withdrawals.retry_due()
    native_api.assert_not_called()
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)


@pytest.mark.django_db(databases="__all__")
def test_create_only_preserves_previous_note_during_recovery(
    linked_misskey, native_api, withdrawal_queue
):
    from catalog.models import Edition
    from journal.models import Comment

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Again"),
        text="first",
        visibility=1,
    )
    native_api.side_effect = [
        response(200, {"createdNote": {"id": "first"}}),
        response(200, {"createdNote": {"id": "second"}}),
    ]
    piece._sync_to_social_accounts(0, ["mastodon"])
    piece._sync_to_social_accounts(2, ["mastodon"])
    withdrawals.retry_due()
    assert native_api.call_count == 2
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)


@pytest.mark.django_db(databases="__all__")
def test_redis_failure_before_replacement_keeps_original(
    linked_misskey, native_api, monkeypatch
):
    from redis.exceptions import ConnectionError
    from catalog.models import Edition
    from journal.models import Comment, CrosspostRetry

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Offline"),
        text="edit",
        visibility=1,
        metadata={"mastodon_publisher": [DOMAIN, "reader"], "mastodon_id": "old"},
    )
    monkeypatch.setattr(
        withdrawals.django_rq, "get_connection", Mock(side_effect=ConnectionError())
    )
    bluesky = Mock()
    monkeypatch.setattr(piece, "sync_to_bluesky", bluesky)
    piece._sync_to_social_accounts(0, ["mastodon", "bluesky"])
    bluesky.assert_called_once()
    assert CrosspostRetry.objects.filter(piece=piece, platform="mastodon").exists()
    piece.refresh_from_db()
    assert piece.metadata["mastodon_id"] == "old"
    native_api.assert_not_called()


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("removed", [True, False])
def test_redis_failure_after_publish_removes_or_tracks_note(
    linked_misskey, native_api, monkeypatch, removed
):
    from redis.exceptions import ConnectionError
    from catalog.models import Edition
    from journal.models import Comment, CrosspostRetry

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Redis"),
        text="edit",
        visibility=1,
    )
    native_api.side_effect = [
        response(200, {"createdNote": {"id": "new"}}),
        response(204, None) if removed else requests.Timeout(),
    ]
    monkeypatch.setattr(withdrawals, "schedule", Mock(side_effect=ConnectionError()))
    piece._sync_to_social_accounts(0, ["mastodon"])
    piece.refresh_from_db()
    assert native_api.call_args.kwargs["json"] == {"noteId": "new"}
    if removed:
        assert "mastodon_id" not in piece.metadata
        assert CrosspostRetry.objects.filter(piece=piece).exists()
    else:
        assert piece.metadata["mastodon_id"] == "new"
        assert not CrosspostRetry.objects.filter(piece=piece).exists()


@pytest.mark.django_db(databases="__all__")
def test_withdrawal_uses_original_publisher_after_relink(
    linked_misskey, native_api, withdrawal_queue, django_capture_on_commit_callbacks
):
    from catalog.models import Edition
    from journal.models import Comment

    user = linked_misskey.user
    piece = Comment.objects.create(
        owner=user.identity,
        item=Edition.objects.create(title="Relink"),
        text="note",
        visibility=1,
    )
    native_api.return_value = response(200, {"createdNote": {"id": "n1"}})
    with django_capture_on_commit_callbacks(execute=True):
        piece._sync_to_social_accounts(0, ["mastodon"])
    piece.refresh_from_db()
    assert piece.metadata["mastodon_publisher"] == [DOMAIN, "reader"]

    linked_misskey.delete()
    other = MastodonAccount(
        user=user, domain=DOMAIN, uid="other", handle=f"other@{DOMAIN}"
    )
    other.access_token = "other-token"
    other.save()
    native_api.reset_mock()
    with django_capture_on_commit_callbacks(execute=True):
        Comment.objects.get(pk=piece.pk).delete()
    native_api.assert_not_called()
    [entry] = withdrawal_queue.zrange(withdrawals.PENDING_KEY, 0, -1)
    other.delete()
    original = MastodonAccount(
        user=user, domain=DOMAIN, uid="reader", handle=f"reader@{DOMAIN}"
    )
    original.access_token = "relinked-token"
    original.save()
    native_api.return_value = response(204, None)
    withdrawals.attempt(entry)
    assert (
        native_api.call_args.kwargs["headers"]["Authorization"]
        == "Bearer relinked-token"
    )
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)


@pytest.mark.django_db(databases="__all__")
def test_renote_scan_has_a_page_budget(linked_misskey, native_api):
    url = "https://books.example/posts/1"
    native_api.side_effect = [
        response(200, {"type": "Note", "object": {"id": "target", "uri": url}})
    ] + [
        response(200, [{"id": f"{page}-{i}", "userId": "other"} for i in range(100)])
        for page in range(5)
    ]
    ok, reason = linked_misskey.boost(url)
    assert not ok and "Too many renotes" in reason
    assert native_api.call_count == 6
    assert native_api.call_args.args[0].endswith("/notes/renotes")


@pytest.mark.django_db(databases="__all__")
def test_unknown_publish_result_warns_before_retry(linked_misskey, native_api):
    from django.core.exceptions import RequestAborted

    native_api.side_effect = requests.Timeout()
    with pytest.raises(RequestAborted, match="Check your account"):
        linked_misskey.post("test", 0)
    assert native_api.call_count == 1


@pytest.mark.django_db(databases="__all__")
def test_edit_after_account_change_keeps_colliding_remote_ids_separate(
    linked_misskey, native_api, withdrawal_queue, django_capture_on_commit_callbacks
):
    from catalog.models import Edition
    from journal.models import Comment

    user = linked_misskey.user
    piece = Comment.objects.create(
        owner=user.identity,
        item=Edition.objects.create(title="Switch"),
        text="edit",
        visibility=1,
        metadata={"mastodon_id": "same", "mastodon_publisher": [DOMAIN, "former"]},
    )
    native_api.return_value = response(200, {"createdNote": {"id": "same"}})
    with django_capture_on_commit_callbacks(execute=True):
        piece._sync_to_social_accounts(0, ["mastodon"])
    native_api.assert_called_once()
    piece.refresh_from_db()
    assert piece.metadata["mastodon_id"] == "same"
    assert piece.metadata["mastodon_publisher"] == [DOMAIN, "reader"]
    [entry] = withdrawal_queue.zrange(withdrawals.PENDING_KEY, 0, -1)
    assert json.loads(entry) == [[user.pk, DOMAIN, "former"], "same", piece.pk]


@pytest.mark.django_db(databases="__all__")
def test_multiline_direct_note_resolves_only_plain_text_mentions(
    linked_misskey, native_api
):
    from journal.models.common import VisibilityType

    native_api.side_effect = [
        response(200, {"id": "alice-id"}),
        response(200, {"createdNote": {"id": "direct"}}),
    ]
    text = "@alice\nI loved this. Thanks @alice."
    linked_misskey.post(text, VisibilityType.Private)
    lookup, create = native_api.call_args_list
    assert lookup.kwargs["json"] == {"username": "alice", "host": None}
    assert create.kwargs["json"]["text"] == text
    assert create.kwargs["json"]["visibleUserIds"] == ["alice-id"]


@pytest.mark.django_db(databases="__all__")
def test_deleting_an_already_removed_piece_is_a_noop(linked_misskey, native_api):
    from catalog.models import Edition
    from journal.models import Comment

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity, item=Edition.objects.create(title="Stale")
    )
    stale = Comment.objects.get(pk=piece.pk)
    piece.delete()
    assert stale.delete() == (0, {})
    native_api.assert_not_called()


@pytest.mark.django_db(databases="__all__")
def test_narrowed_copy_is_withdrawn_if_publishing_worker_loses_redis(
    linked_misskey, native_api, withdrawal_queue, monkeypatch
):
    from redis.exceptions import ConnectionError
    from catalog.models import Edition
    from journal.models import Comment

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Narrower audience"),
        visibility=1,
        metadata={
            "mastodon_id": "public",
            "mastodon_visibility": 0,
            "mastodon_publisher": [DOMAIN, "reader"],
        },
    )
    queue = Mock()
    monkeypatch.setattr(django_rq, "get_queue", lambda name: queue)
    piece.sync_to_social_accounts(1, ["mastodon"])
    [entry] = withdrawal_queue.zrange(withdrawals.PENDING_KEY, 0, -1)
    assert json.loads(entry) == [
        linked_misskey.withdrawal_key,
        "public",
        piece.pk,
        piece.edited_time.isoformat(),
    ]
    job, *args = queue.enqueue.call_args.args
    with monkeypatch.context() as outage:
        outage.setattr(django_rq, "get_connection", Mock(side_effect=ConnectionError()))
        native_api.side_effect = [
            response(200, {"createdNote": {"id": "replacement"}}),
            response(204, None),
        ]
        job(*args)
    native_api.side_effect = [response(204, None)]
    withdrawals.retry_due()
    assert native_api.call_args.kwargs["json"] == {"noteId": "public"}
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)


@pytest.mark.django_db(databases="__all__")
def test_matching_id_on_classic_mastodon_keeps_former_withdrawal(
    linked_misskey, withdrawal_queue, native_api
):
    from catalog.models import Edition
    from journal.models import Comment

    user = linked_misskey.user
    old_key = linked_misskey.withdrawal_key
    linked_misskey.delete()
    MastodonAccount.objects.create(
        user=user, domain="classic.example", uid="bob", handle="bob@classic.example"
    )
    piece = Comment.objects.create(
        owner=user.identity,
        item=Edition.objects.create(title="Same ID"),
        metadata={"mastodon_id": "1", "mastodon_url": "https://classic.example/@bob/1"},
    )
    entry = withdrawals.schedule(old_key, "1", piece.pk)
    withdrawals.attempt(entry)
    assert withdrawal_queue.zscore(withdrawals.PENDING_KEY, entry) is not None
    native_api.assert_not_called()


@pytest.mark.django_db(databases="__all__")
def test_unrecoverable_preview_withdrawal_keeps_id_for_manual_cleanup(
    linked_misskey, withdrawal_queue, native_api, caplog
):
    old_pk = linked_misskey.pk
    linked_misskey.delete()
    entry = withdrawals.schedule(old_pk, "old-note")
    withdrawals.retry_due()
    assert "old-note needs manual deletion" in caplog.text
    assert withdrawal_queue.zscore(withdrawals.PENDING_KEY, entry) == float("inf")
    native_api.assert_not_called()


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("visibility_committed", [False, True])
def test_narrowing_rollback_rechecks_committed_audience(
    linked_misskey,
    native_api,
    withdrawal_queue,
    django_capture_on_commit_callbacks,
    visibility_committed,
):
    from catalog.models import Edition
    from journal.models import Comment

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Rollback"),
        visibility=0,
        metadata={
            "mastodon_id": "old",
            "mastodon_visibility": 0,
            "mastodon_publisher": [DOMAIN, "reader"],
        },
    )
    if visibility_committed:
        Comment.objects.filter(pk=piece.pk).update(visibility=1)
    with transaction.atomic():
        Comment.objects.filter(pk=piece.pk).update(visibility=1)
        piece._queue_narrowed_misskey_copy()
        transaction.set_rollback(True)
    native_api.return_value = response(204, None)
    with django_capture_on_commit_callbacks(execute=True):
        withdrawals.retry_due()
    piece.refresh_from_db()
    if visibility_committed:
        assert native_api.call_args.kwargs["json"] == {"noteId": "old"}
        assert "mastodon_id" not in piece.metadata
    else:
        native_api.assert_not_called()
        assert piece.metadata["mastodon_id"] == "old"
    assert not withdrawal_queue.zcard(withdrawals.PENDING_KEY)


@pytest.mark.django_db(databases="__all__")
def test_queued_renote_reports_expired_grant(linked_misskey, native_api, monkeypatch):
    queue = Mock()
    monkeypatch.setattr(django_rq, "get_queue", lambda name: queue)
    notify = Mock()
    monkeypatch.setattr(api.messages, "error", notify)
    native_api.return_value = response(403, {"error": {"code": "PERMISSION_DENIED"}})
    linked_misskey.boost_later("https://example.org/posts/1")
    task, *args = queue.enqueue.call_args.args
    task(*args)
    notify.assert_called_once()
    assert notify.call_args.args[0] == linked_misskey.user
    assert (
        notify.call_args.kwargs["meta"]["url"] == linked_misskey.get_reauthorize_url()
    )


@pytest.mark.django_db(databases="__all__")
@pytest.mark.parametrize("saved_url", [None, "https://old.example/notes/1"])
def test_unverified_legacy_id_is_not_sent_to_new_misskey_account(
    linked_misskey, native_api, withdrawal_queue, saved_url
):
    from catalog.models import Edition
    from journal.models import Comment

    piece = Comment.objects.create(
        owner=linked_misskey.user.identity,
        item=Edition.objects.create(title="Relink"),
        visibility=1,
        metadata={"mastodon_id": "1", "mastodon_url": saved_url},
    )
    assert piece._misskey_withdrawal_key(piece.metadata) is None
    native_api.return_value = response(200, {"createdNote": {"id": "new"}})
    piece._sync_to_social_accounts(0, ["mastodon"])
    assert all(
        json.loads(member)[1] != "1"
        for member in withdrawal_queue.zrange(withdrawals.PENDING_KEY, 0, -1)
    )


@pytest.mark.django_db(databases="__all__")
def test_legacy_native_url_identifies_its_server(linked_misskey):
    from journal.models import Comment

    piece = Comment(owner=linked_misskey.user.identity)
    assert (
        piece._misskey_withdrawal_key({"shared_link": ORIGIN + "/notes/1"})
        == linked_misskey.withdrawal_key
    )
