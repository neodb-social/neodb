import httpx
import pytest
from pytest_httpx import HTTPXMock

from core.files import check_url_safety
from core.models import Config
from users.models import Domain, Identity, User
from users.models.identity import IdentityStates
from users.views.identity import CreateIdentity


@pytest.mark.django_db
def test_create_identity_form(config_system, client):
    """ """
    # Make a user
    user = User.objects.create(email="test@example.com")
    admin = User.objects.create(email="admin@example.com", admin=True)
    # Make a domain
    domain = Domain.objects.create(domain="example.com", local=True)
    domain.users.add(user)
    domain.users.add(admin)

    # Test identity_min_length
    data = {
        "username": "a",
        "domain": domain.domain,
        "name": "The User",
    }

    form = CreateIdentity.form_class(user=user, data=data)
    assert not form.is_valid()
    assert "username" in form.errors
    assert "value has at least" in form.errors["username"][0]

    form = CreateIdentity.form_class(user=admin, data=data)
    assert form.errors == {}

    # Test restricted_usernames
    data = {
        "username": "@root",
        "domain": domain.domain,
        "name": "The User",
    }

    form = CreateIdentity.form_class(user=user, data=data)
    assert not form.is_valid()
    assert "username" in form.errors
    assert "restricted to administrators" in form.errors["username"][0]

    form = CreateIdentity.form_class(user=admin, data=data)
    assert form.errors == {}

    # Test valid chars
    data = {
        "username": "@someval!!!!",
        "domain": domain.domain,
        "name": "The User",
    }

    for u in (user, admin):
        form = CreateIdentity.form_class(user=u, data=data)
        assert not form.is_valid()
        assert "username" in form.errors
        assert form.errors["username"][0].startswith("Only the letters")


@pytest.mark.django_db
def test_identity_max_per_user(config_system, client):
    """
    Ensures that the identity limit is functioning
    """
    # Make a user
    user = User.objects.create(email="test@example.com")
    # Make a domain
    domain = Domain.objects.create(domain="example.com", local=True)
    domain.users.add(user)
    # Make an identity for them
    for i in range(Config.system.identity_max_per_user):
        identity = Identity.objects.create(
            actor_uri=f"https://example.com/@test{i}@example.com/actor/",
            username=f"test{i}",
            domain=domain,
            name=f"Test User{i}",
            local=True,
        )
        identity.users.add(user)

    data = {
        "username": "toomany",
        "domain": domain.domain,
        "name": "Too Many",
    }
    form = CreateIdentity.form_class(user=user, data=data)
    assert form.errors["__all__"][0].startswith("You are not allowed more than")

    user.admin = True
    form = CreateIdentity.form_class(user=user, data=data)
    assert form.is_valid()


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor(httpx_mock, config_system):
    """
    Ensures that making identities via actor fetching works
    """
    # Make a shell remote identity
    identity = Identity.objects.create(
        actor_uri="https://example.com/test-actor/",
        local=False,
    )

    # Trigger actor fetch
    httpx_mock.add_response(
        url="https://example.com/.well-known/webfinger?resource=acct:test@example.com",
        headers={"Content-Type": "application/activity+json"},
        json={
            "subject": "acct:test@example.com",
            "aliases": [
                "https://example.com/test-actor/",
            ],
            "links": [
                {
                    "rel": "http://webfinger.net/rel/profile-page",
                    "type": "text/html",
                    "href": "https://example.com/test-actor/",
                },
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://example.com/test-actor/",
                },
            ],
        },
    )
    httpx_mock.add_response(
        url="https://example.com/test-actor/",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": [
                "https://www.w3.org/ns/activitystreams",
                "https://w3id.org/security/v1",
                {
                    "toot": "http://joinmastodon.org/ns#",
                    "featured": {"@id": "toot:featured", "@type": "@id"},
                },
            ],
            "id": "https://example.com/test-actor/",
            "type": "Person",
            "inbox": "https://example.com/test-actor/inbox/",
            "publicKey": {
                "id": "https://example.com/test-actor/#main-key",
                "owner": "https://example.com/test-actor/",
                "publicKeyPem": "-----BEGIN PUBLIC KEY-----\nits-a-faaaake\n-----END PUBLIC KEY-----\n",
            },
            "followers": "https://example.com/test-actor/followers/",
            "following": "https://example.com/test-actor/following/",
            "featured": "https://example.com/test-actor/collections/featured/",
            "featuredTags": "https://example.com/test-actor/collections/tags/",
            "icon": {
                "type": "Image",
                "mediaType": "image/jpeg",
                "url": "https://example.com/icon.jpg",
            },
            "image": {
                "type": "Image",
                "mediaType": "image/jpeg",
                "url": "https://example.com/image.jpg",
            },
            "manuallyApprovesFollowers": False,
            "name": "Test User",
            "preferredUsername": "test",
            "published": "2022-11-02T00:00:00Z",
            "summary": "<p>A test user</p>",
            "url": "https://example.com/test-actor/view/",
        },
    )
    httpx_mock.add_response(
        url="https://example.com/test-actor/collections/featured/",
        headers={"Content-Type": "application/activity+json"},
        json={
            "type": "Collection",
            "totalItems": 1,
            "orderedItems": [
                {
                    "id": "https://example.com/test-actor/posts/123456789",
                    "type": "Note",
                    "attributedTo": "https://example.com/test-actor/",
                    "content": "<p>Test post</p>",
                    "published": "2022-11-02T00:00:00Z",
                    "to": "as:Public",
                    "url": "https://example.com/test-actor/posts/123456789",
                }
            ],
        },
    )
    httpx_mock.add_response(
        url="https://example.com/test-actor/collections/tags/",
        headers={"Content-Type": "application/activity+json"},
        json={
            "type": "Collection",
            "totalItems": 1,
            "orderedItems": [
                {
                    "type": "Hashtag",
                    "href": "https://example.com/tags/test/",
                    "name": "#test",
                }
            ],
        },
    )
    identity.fetch_actor()

    # Verify the data arrived
    identity = Identity.objects.get(pk=identity.pk)
    assert identity.name == "Test User"
    assert identity.username == "test"
    assert identity.domain_id == "example.com"
    assert identity.profile_uri == "https://example.com/test-actor/view/"
    assert identity.inbox_uri == "https://example.com/test-actor/inbox/"
    assert (
        identity.featured_collection_uri
        == "https://example.com/test-actor/collections/featured/"
    )
    assert (
        identity.featured_tags_uri == "https://example.com/test-actor/collections/tags/"
    )
    with httpx.Client() as client:
        identity.fetch_pinned_post_uris(client, identity.featured_collection_uri)
        identity.fetch_featured_tags(client, identity.featured_tags_uri)
    assert identity.icon_uri == "https://example.com/icon.jpg"
    assert identity.image_uri == "https://example.com/image.jpg"
    assert identity.summary == "<p>A test user</p>"
    assert "ts-a-faaaake" in identity.public_key
    # convention is that indexability should be opt-in
    assert not identity.indexable


_TOOT = {"toot": "http://joinmastodon.org/ns#"}
_TOOT_TERMS = {
    **_TOOT,
    "discoverable": "toot:discoverable",
    "indexable": "toot:indexable",
}


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
@pytest.mark.parametrize(
    "context,fields,expected",
    [
        # Mastodon defines the terms and sends bare keys
        (_TOOT_TERMS, {"discoverable": False, "indexable": True}, (False, True)),
        (_TOOT_TERMS, {"discoverable": True, "indexable": False}, (True, False)),
        # Takahē sends prefixed keys
        (_TOOT, {"toot:discoverable": False, "toot:indexable": True}, (False, True)),
        (_TOOT_TERMS, {}, (True, False)),
        (_TOOT_TERMS, {"discoverable": None, "indexable": "yes"}, (True, False)),
    ],
)
def test_fetch_actor_reads_discoverable_and_indexable(
    httpx_mock, config_system, context, fields, expected
):
    identity = Identity.objects.create(
        actor_uri="https://example.com/users/flags", local=False
    )
    httpx_mock.add_response(
        url="https://example.com/.well-known/webfinger?resource=acct:flags@example.com",
        headers={"Content-Type": "application/activity+json"},
        json={
            "subject": "acct:flags@example.com",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://example.com/users/flags",
                },
            ],
        },
    )
    httpx_mock.add_response(
        url="https://example.com/users/flags",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": [
                "https://www.w3.org/ns/activitystreams",
                "https://w3id.org/security/v1",
                context,
            ],
            "id": "https://example.com/users/flags",
            "type": "Person",
            "inbox": "https://example.com/users/flags/inbox",
            "preferredUsername": "flags",
            "publicKey": {
                "id": "https://example.com/users/flags#main-key",
                "owner": "https://example.com/users/flags",
                "publicKeyPem": "-----BEGIN PUBLIC KEY-----\nits-a-faaaake\n-----END PUBLIC KEY-----\n",
            },
            **fields,
        },
    )
    identity.fetch_actor()

    identity = Identity.objects.get(pk=identity.pk)
    assert (identity.discoverable, identity.indexable) == expected


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_without_url_falls_back_to_actor_uri(httpx_mock, config_system):
    """
    Lemmy (and some other implementations) don't emit a top-level "url"; the
    actor id is the web profile. profile_uri should fall back to actor_uri.
    """
    identity = Identity.objects.create(
        actor_uri="https://lemmy.example/c/books",
        local=False,
    )
    httpx_mock.add_response(
        url="https://lemmy.example/.well-known/webfinger?resource=acct:books@lemmy.example",
        headers={"Content-Type": "application/activity+json"},
        json={
            "subject": "acct:books@lemmy.example",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://lemmy.example/c/books",
                },
            ],
        },
    )
    httpx_mock.add_response(
        url="https://lemmy.example/c/books",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": [
                "https://www.w3.org/ns/activitystreams",
                "https://w3id.org/security/v1",
            ],
            "id": "https://lemmy.example/c/books",
            "type": "Group",
            "inbox": "https://lemmy.example/c/books/inbox",
            "followers": "https://lemmy.example/c/books/followers",
            "publicKey": {
                "id": "https://lemmy.example/c/books#main-key",
                "owner": "https://lemmy.example/c/books",
                "publicKeyPem": "-----BEGIN PUBLIC KEY-----\nits-a-faaaake\n-----END PUBLIC KEY-----\n",
            },
            "name": "Books",
            "preferredUsername": "books",
            "summary": "<p>Book reader community.</p>",
            "icon": {
                "type": "Image",
                "url": "https://lemmy.example/pictrs/image/books.png",
            },
        },
    )
    identity.fetch_actor()

    identity = Identity.objects.get(pk=identity.pk)
    assert identity.username == "books"
    assert identity.actor_type == "group"
    # No top-level "url" in the document -> fall back to the actor uri
    assert identity.profile_uri == "https://lemmy.example/c/books"
    assert identity.icon_uri == "https://lemmy.example/pictrs/image/books.png"


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_with_link_array_url(httpx_mock, config_system):
    """
    Some servers publish "url" as an array of Link objects covering
    http/ipns/hyper transports. Assigning that list straight to the 500-char
    profile_uri column raised a Postgres DataError and wedged the actor-refresh
    task; we should keep the HTML permalink instead.
    """
    identity = Identity.objects.create(
        actor_uri="https://example.com/about.jsonld",
        local=False,
    )
    httpx_mock.add_response(
        url="https://example.com/.well-known/webfinger?resource=acct:test@example.com",
        headers={"Content-Type": "application/activity+json"},
        json={
            "subject": "acct:test@example.com",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://example.com/about.jsonld",
                },
            ],
        },
    )
    httpx_mock.add_response(
        url="https://example.com/about.jsonld",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": [
                "https://www.w3.org/ns/activitystreams",
                "https://w3id.org/security/v1",
            ],
            "id": "https://example.com/about.jsonld",
            "type": "Person",
            "inbox": "https://example.com/inbox",
            "publicKey": {
                "id": "https://example.com/about.jsonld#main-key",
                "owner": "https://example.com/about.jsonld",
                "publicKeyPem": "-----BEGIN PUBLIC KEY-----\nits-a-faaaake\n-----END PUBLIC KEY-----\n",
            },
            # JSON-LD keeps multi-valued names as a list
            "name": ["Test User", "Nombre De Prueba"],
            "preferredUsername": "test",
            "url": [
                {
                    "type": "Link",
                    "mediaType": "text/html",
                    "href": "https://example.com/",
                    "rel": "canonical",
                },
                {
                    "type": "Link",
                    "mediaType": "application/activity+json",
                    "href": "https://example.com/about.jsonld",
                    "rel": "alternate",
                },
                {
                    "type": "Link",
                    "mediaType": "application/activity+json",
                    "href": "ipns://example.com/about.ipns.jsonld",
                    "rel": "alternate",
                },
                {
                    "type": "Link",
                    "mediaType": "application/activity+json",
                    "href": "hyper://example.com/about.hyper.jsonld",
                    "rel": "alternate",
                },
                {
                    "type": "Link",
                    "mediaType": "application/activity+json",
                    "href": "bittorrent://example.com/about.bittorrent.jsonld",
                    "rel": "alternate",
                },
                {
                    "type": "Link",
                    "mediaType": "application/ld+json",
                    "href": "https://example.com/about.ld.jsonld",
                    "rel": "alternate",
                },
            ],
        },
    )

    assert identity.fetch_actor()

    identity = Identity.objects.get(pk=identity.pk)
    # The text/html Link wins; the list is never stringified into the column
    assert identity.profile_uri == "https://example.com/"
    assert identity.inbox_uri == "https://example.com/inbox"
    assert identity.username == "test"
    assert identity.name == "Test User"


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_ignores_non_web_url_transports(httpx_mock, config_system):
    """
    When "url" only advertises transports a browser can't follow, there is no
    usable profile link; fall back to actor_uri rather than store a dead href.
    """
    identity = Identity.objects.create(
        actor_uri="https://example.com/about.jsonld",
        local=False,
    )
    httpx_mock.add_response(
        url="https://example.com/about.jsonld",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://example.com/about.jsonld",
            "type": "Person",
            "inbox": "https://example.com/inbox",
            "url": [
                {
                    "type": "Link",
                    "mediaType": "text/html",
                    "href": "ipns://example.com/about.ipns.jsonld",
                },
                {
                    "type": "Link",
                    "mediaType": "application/activity+json",
                    "href": "hyper://example.com/about.hyper.jsonld",
                },
            ],
        },
    )

    assert identity.fetch_actor()

    identity = Identity.objects.get(pk=identity.pk)
    assert identity.profile_uri == "https://example.com/about.jsonld"


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_with_list_type(httpx_mock, config_system):
    """
    JSON-LD allows "type" to be a list, and ActivityPods-style servers emit
    ["Person", "foaf:Person"]. It should resolve to the known actor type.
    """
    identity = Identity.objects.create(
        actor_uri="https://pods.example/u/test",
        local=False,
    )
    httpx_mock.add_response(
        url="https://pods.example/.well-known/webfinger?resource=acct:test@pods.example",
        headers={"Content-Type": "application/activity+json"},
        json={
            "subject": "acct:test@pods.example",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://pods.example/u/test",
                },
            ],
        },
    )
    httpx_mock.add_response(
        url="https://pods.example/u/test",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": [
                "https://www.w3.org/ns/activitystreams",
                "https://w3id.org/security/v1",
                {"foaf": "http://xmlns.com/foaf/0.1/"},
            ],
            "id": "https://pods.example/u/test",
            "type": ["Person", "foaf:Person"],
            "inbox": "https://pods.example/u/test/inbox",
            "followers": "https://pods.example/u/test/followers",
            "publicKey": {
                "id": "https://pods.example/u/test#main-key",
                "owner": "https://pods.example/u/test",
                "publicKeyPem": "-----BEGIN PUBLIC KEY-----\nits-a-faaaake\n-----END PUBLIC KEY-----\n",
            },
            "name": "Test Pod User",
            "preferredUsername": "test",
            "url": "https://pods.example/u/test",
        },
    )
    assert identity.fetch_actor()

    identity = Identity.objects.get(pk=identity.pk)
    assert identity.actor_type == "person"
    assert identity.username == "test"
    assert identity.name == "Test Pod User"


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_webfinger_url(httpx_mock: HTTPXMock, config_system):
    """
    Ensures that we can deal with various kinds of webfinger URLs
    """

    # With no host-meta, it should be the default
    assert (
        Identity.fetch_webfinger_url("example.com")
        == "https://example.com/.well-known/webfinger?resource={uri}"
    )

    # Inject a host-meta directing it to a subdomain
    httpx_mock.add_response(
        url="https://example.com/.well-known/host-meta",
        text="""<?xml version="1.0" encoding="UTF-8"?>
        <XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">
        <Link rel="lrdd" template="https://fedi.example.com/.well-known/webfinger?resource={uri}"/>
        </XRD>""",
    )
    assert (
        Identity.fetch_webfinger_url("example.com")
        == "https://fedi.example.com/.well-known/webfinger?resource={uri}"
    )

    # Inject a host-meta directing it to a different URL format
    httpx_mock.add_response(
        url="https://example.com/.well-known/host-meta",
        text="""<?xml version="1.0" encoding="UTF-8"?>
        <XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">
        <Link rel="lrdd" template="https://example.com/amazing-webfinger?query={uri}"/>
        </XRD>""",
    )
    assert (
        Identity.fetch_webfinger_url("example.com")
        == "https://example.com/amazing-webfinger?query={uri}"
    )

    # Inject a host-meta directing it to a different url THAT SUPPORTS XML ONLY
    # (we want to ignore that one)
    httpx_mock.add_response(
        url="https://example.com/.well-known/host-meta",
        text="""<?xml version="1.0" encoding="UTF-8"?>
        <XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">
        <Link rel="lrdd" template="https://xmlfedi.example.com/webfinger?q={uri}" type="application/xrd+xml"/>
        </XRD>""",
    )
    assert (
        Identity.fetch_webfinger_url("example.com")
        == "https://example.com/.well-known/webfinger?resource={uri}"
    )


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_webfinger_xrd(httpx_mock: HTTPXMock, config_system):
    """
    A cache that ignores Vary: Accept can answer a JSON webfinger request with
    the XRD variant of the same resource, which still resolves.
    """
    httpx_mock.add_response(
        url="https://example.com/.well-known/host-meta",
        status_code=404,
    )
    httpx_mock.add_response(
        url="https://example.com/.well-known/webfinger?resource=acct:test@example.com",
        headers={"Content-Type": "application/xrd+xml"},
        content=(
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">'
            b"<Subject>acct:test@example.com</Subject>"
            b'<Link rel="self" type="application/activity+json"'
            b' href="https://example.com/users/9u8410yv8ddh0gfg"/>'
            b'<Link rel="http://webfinger.net/rel/profile-page" type="text/html"'
            b' href="https://example.com/@test"/>'
            b"</XRD>"
        ),
    )
    assert Identity.fetch_webfinger("test@example.com") == (
        "https://example.com/users/9u8410yv8ddh0gfg",
        "test@example.com",
    )


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_webfinger_unparseable(httpx_mock: HTTPXMock, config_system):
    """
    A body that is neither JRD nor XRD is still an error, so it keeps the
    reporting it has always had.
    """
    httpx_mock.add_response(
        url="https://example.com/.well-known/host-meta",
        status_code=404,
    )
    httpx_mock.add_response(
        url="https://example.com/.well-known/webfinger?resource=acct:test@example.com",
        headers={"Content-Type": "text/html"},
        content=b"<!DOCTYPE html>\n<html lang='en'>\n<head>\n<meta charset='utf-8'>\n",
    )
    with pytest.raises(ValueError, match="JSON parse error fetching webfinger"):
        Identity.fetch_webfinger("test@example.com")


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_webfinger_strips_nul(httpx_mock: HTTPXMock, config_system):
    httpx_mock.add_response(
        url="https://example.com/.well-known/host-meta",
        status_code=404,
    )
    httpx_mock.add_response(
        url="https://example.com/.well-known/webfinger?resource=acct:test@example.com",
        headers={"Content-Type": "application/jrd+json"},
        content=(
            b'{"subject": "acct:te\\u0000st@example.com", "links": [{"rel": "self",'
            b' "type": "application/activity+json",'
            b' "href": "https://example.com/users/te\\u0000st"}]}'
        ),
    )
    assert Identity.fetch_webfinger("test@example.com") == (
        "https://example.com/users/test",
        "test@example.com",
    )


def test_parse_webfinger_xrd_without_subject():
    """
    An XRD document with no subject resolves no handle, so it is not usable.
    """
    assert (
        Identity.parse_webfinger_xrd(
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">'
            b'<Link rel="self" type="application/activity+json"'
            b' href="https://example.com/users/1"/>'
            b"</XRD>"
        )
        is None
    )
    assert Identity.parse_webfinger_xrd(b"") is None


@pytest.mark.django_db
def test_attachment_to_ap(identity: Identity, config_system):
    """
    Tests identity attachment conversion to AP format.
    """
    identity.metadata = [
        {
            "type": "http://schema.org#PropertyValue",
            "name": "Website",
            "value": "http://example.com",
        }
    ]

    response = identity.to_ap()

    assert response["attachment"]
    assert len(response["attachment"]) == 1

    attachment = response["attachment"][0]

    assert attachment["type"] == "PropertyValue"
    assert attachment["name"] == "Website"
    assert attachment["value"] == (
        '<a href="http://example.com" rel="nofollow">'
        '<span class="invisible">http://</span>example.com</a>'
    )


@pytest.mark.django_db
def test_default_icon_to_ap(identity: Identity, config_system):
    """
    Local identities without a custom avatar serve the default icon in AP,
    while a custom icon_uri takes precedence.
    """
    response = identity.to_ap()

    assert response["icon"] == {
        "type": "Image",
        "mediaType": "image/png",
        "url": "https://example.com/s/img/avatar.png",
    }

    identity.icon_uri = "https://example.com/icon.jpg"
    response = identity.to_ap()

    assert response["icon"]["url"] == "https://example.com/icon.jpg"


@pytest.mark.django_db
def test_default_icon_migration(identity_factory, domain):
    """
    The 0035 data migration clears stock avatar.svg icon_uri values and
    transitions affected local identities to "edited" for AP fanout.
    """
    from importlib import import_module

    from django.apps import apps

    migration = import_module("users.migrations.0035_fanout_default_icon_update")

    no_icon = identity_factory(username="noicon")
    no_icon.state = "updated"
    no_icon.save()
    old_default = identity_factory(
        username="olddefault", icon_uri="https://example.com/s/img/avatar.svg"
    )
    old_default.state = "updated"
    old_default.save()
    custom = identity_factory(
        username="custom", icon_uri="https://example.com/custom.jpg"
    )
    custom.state = "updated"
    custom.save()
    remote = Identity.objects.create(
        actor_uri="https://remote.example/@someone/",
        username="someone",
        domain=domain,
        local=False,
        icon_uri="https://remote.example/s/img/avatar.svg",
        state="updated",
    )

    migration.update_default_icons(apps, None)

    no_icon.refresh_from_db()
    assert no_icon.state == "edited"
    old_default.refresh_from_db()
    assert old_default.icon_uri == ""
    assert old_default.state == "edited"
    custom.refresh_from_db()
    assert custom.icon_uri == "https://example.com/custom.jpg"
    assert custom.state == "updated"
    remote.refresh_from_db()
    assert remote.icon_uri == "https://remote.example/s/img/avatar.svg"
    assert remote.state == "updated"


def test_fetch_actor_invalid_idna_host(config_system, monkeypatch, settings):
    """
    An actor on an unencodable host is unfetchable, so fetch_actor reports
    failure instead of letting a raw idna error escape to Stator, which had
    inbox_message logging an error on every retry.
    """
    original = settings.SETUP.NO_FEDERATION
    settings.SETUP.NO_FEDERATION = False
    # The autouse _bypass_ssrf_check stubs out the hook that reads url.host.
    monkeypatch.setattr("core.signatures.check_url_safety", check_url_safety)
    try:
        identity = Identity(
            actor_uri="https://xn--4t8h.example/users/test-actor",
            local=False,
        )
        assert identity.fetch_actor() is False
    finally:
        settings.SETUP.NO_FEDERATION = original


@pytest.mark.django_db
def test_outdated_actor_uri_without_host(config_system, settings):
    """
    A stored actor URI with no host ("https:///u/admin") made the outdated
    handler raise TypeError on every hourly attempt. It is unfetchable, so
    the fetch reports failure and the handler stays quiet.
    """
    original = settings.SETUP.NO_FEDERATION
    settings.SETUP.NO_FEDERATION = False
    try:
        identity = Identity.objects.create(actor_uri="https:///u/admin", local=False)
        assert identity.fetch_actor() is False
        assert IdentityStates.handle_outdated(identity) is None
    finally:
        settings.SETUP.NO_FEDERATION = original


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_handle_already_taken(httpx_mock, config_system, monkeypatch):
    """
    Two actors can share a preferredUsername on one domain, such as a Lemmy
    user and a community of the same name, but (username, domain) is unique.
    The save is lost, so fetch_actor must report failure rather than enqueue a
    neodb sync for a row that still holds none of the fetched values.
    """
    domain = Domain.get_remote_domain("lemmy.example")
    Identity.objects.create(
        actor_uri="https://lemmy.example/c/books",
        username="books",
        domain=domain,
        local=False,
    )
    other = Identity.objects.create(
        actor_uri="https://lemmy.example/u/books",
        local=False,
    )
    httpx_mock.add_response(
        url="https://lemmy.example/u/books",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://lemmy.example/u/books",
            "type": "Person",
            "preferredUsername": "books",
            "inbox": "https://lemmy.example/u/books/inbox",
        },
    )
    enqueued = []
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: enqueued.append(a)})(),
    )

    assert other.fetch_actor() is False

    other.refresh_from_db()
    assert other.username is None
    assert other.domain_id is None
    assert enqueued == []


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_rejects_alias_actor_uri(httpx_mock, config_system, monkeypatch):
    """
    Several servers publish one actor under several paths, and the actor GET
    follows redirects, so a row can be left pointing at an alias. Its document
    names the canonical id, and storing it would let the alias take the handle
    the canonical row needs.
    """
    canonical = Identity.objects.create(
        actor_uri="https://example.com/ruben",
        local=False,
    )
    alias = Identity.objects.create(
        actor_uri="https://example.com/users/ruben",
        local=False,
    )
    httpx_mock.add_response(
        url="https://example.com/users/ruben",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://example.com/ruben",
            "type": "Person",
            "preferredUsername": "ruben",
            "inbox": "https://example.com/ruben/inbox",
        },
    )
    enqueued = []
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: enqueued.append(a)})(),
    )

    assert alias.fetch_actor() is False

    alias.refresh_from_db()
    assert alias.username is None
    assert alias.domain_id is None
    assert enqueued == []
    # The handle is still free for the actor that claims that id
    canonical.refresh_from_db()
    assert canonical.username is None


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_keeps_host_handle_when_webfinger_does_not_loop_back(
    httpx_mock, config_system
):
    """
    WebFinger can answer for a different actor, as a WordPress site pointing at
    the author's Mastodon account does. That handle belongs to the actor it
    points at, so keep the one derived from this actor's own host rather than
    claim a handle this row cannot hold.
    """
    identity = Identity.objects.create(
        actor_uri="https://blog.example/?author=35",
        local=False,
    )
    httpx_mock.add_response(
        url="https://blog.example/?author=35",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://blog.example/?author=35",
            "type": "Person",
            "preferredUsername": "luciana",
            "inbox": "https://blog.example/inbox",
        },
        is_reusable=True,
    )
    httpx_mock.add_response(
        url="https://blog.example/.well-known/host-meta",
        status_code=404,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url="https://blog.example/.well-known/webfinger?resource=acct:luciana@blog.example",
        json={
            "subject": "acct:luciana@other.example",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://other.example/users/luciana",
                },
            ],
        },
        is_reusable=True,
    )

    assert identity.fetch_actor()

    identity.refresh_from_db()
    assert identity.username == "luciana"
    assert identity.domain_id == "blog.example"

    # The check must hold on every refresh, not only on the first fetch, or
    # the next one moves the row onto the other actor's handle
    assert identity.fetch_actor()

    identity.refresh_from_db()
    assert identity.username == "luciana"
    assert identity.domain_id == "blog.example"


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_keeps_stored_handle_when_webfinger_does_not_loop_back(
    httpx_mock, config_system
):
    """
    A row stored before the loop-back guard existed holds a handle webfinger
    would not verify today. Refreshing it must leave that handle alone rather
    than rewrite a working identity.
    """
    domain = Domain.get_remote_domain("other.example")
    identity = Identity.objects.create(
        actor_uri="https://blog.example/?author=35",
        username="luciana",
        domain=domain,
        name="Old Name",
        local=False,
    )
    httpx_mock.add_response(
        url="https://blog.example/?author=35",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://blog.example/?author=35",
            "type": "Person",
            "preferredUsername": "luciana",
            "inbox": "https://blog.example/inbox",
            "name": "New Name",
        },
    )
    httpx_mock.add_response(
        url="https://blog.example/.well-known/host-meta",
        status_code=404,
    )
    httpx_mock.add_response(
        url="https://blog.example/.well-known/webfinger?resource=acct:luciana@blog.example",
        json={
            "subject": "acct:luciana@other.example",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://other.example/users/luciana",
                },
            ],
        },
    )

    assert identity.fetch_actor()

    identity.refresh_from_db()
    assert identity.name == "New Name"
    assert identity.username == "luciana"
    assert identity.domain_id == "other.example"


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_adopts_canonical_domain_when_webfinger_loops_back(
    httpx_mock, config_system
):
    """
    A server whose actors live on one host but whose handles use another is
    legitimate, and webfinger looping back to this actor, confirmed by the
    handle domain's own webfinger, proves it. The loop-back guard must not
    break that canonicalisation.
    """
    identity = Identity.objects.create(
        actor_uri="https://backend.example/users/michael",
        local=False,
    )
    httpx_mock.add_response(
        url="https://backend.example/users/michael",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://backend.example/users/michael",
            "type": "Person",
            "preferredUsername": "michael",
            "inbox": "https://backend.example/users/michael/inbox",
        },
    )
    httpx_mock.add_response(
        url="https://backend.example/.well-known/host-meta",
        status_code=404,
    )
    httpx_mock.add_response(
        url="https://backend.example/.well-known/webfinger?resource=acct:michael@backend.example",
        json={
            "subject": "acct:michael@news.example",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://backend.example/users/michael",
                },
            ],
        },
    )
    httpx_mock.add_response(
        url="https://news.example/.well-known/host-meta",
        status_code=404,
    )
    httpx_mock.add_response(
        url="https://news.example/.well-known/webfinger?resource=acct:michael@news.example",
        json={
            "subject": "acct:michael@news.example",
            "links": [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": "https://backend.example/users/michael",
                },
            ],
        },
    )

    assert identity.fetch_actor()

    identity.refresh_from_db()
    assert identity.username == "michael"
    assert identity.domain_id == "news.example"


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_fetch_actor_still_refreshes_alias_that_already_holds_a_handle(
    httpx_mock, config_system
):
    """
    Rows fetched before the alias and loop-back guards existed already hold a
    handle and work. Refusing their refresh would strand a working identity in
    connection_issue, so the guards apply only to rows yet to claim a handle.
    """
    domain = Domain.get_remote_domain("example.com")
    identity = Identity.objects.create(
        actor_uri="https://example.com/users/ruben",
        username="ruben",
        domain=domain,
        name="Old Name",
        local=False,
    )
    httpx_mock.add_response(
        url="https://example.com/users/ruben",
        headers={"Content-Type": "application/activity+json"},
        json={
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": "https://example.com/ruben",
            "type": "Person",
            "preferredUsername": "ruben",
            "inbox": "https://example.com/ruben/inbox",
            "name": "New Name",
        },
    )

    assert identity.fetch_actor()

    identity.refresh_from_db()
    assert identity.name == "New Name"
    assert identity.username == "ruben"
    assert identity.domain_id == "example.com"


@pytest.mark.django_db
def test_by_actor_uri_resolves_an_alias_to_its_canonical_identity(config_system):
    """
    A peer goes on addressing an actor by the URI it knows, which may be the
    one a merge emptied. Everything that resolves an actor comes through here,
    so the mapping is read here rather than at each caller.
    """
    domain = Domain.get_remote_domain("example.com")
    canonical = Identity.objects.create(
        actor_uri="https://example.com/ruben",
        username="ruben",
        domain=domain,
        local=False,
    )
    alias = Identity.objects.create(
        actor_uri="https://example.com/users/ruben",
        local=False,
        canonical=canonical,
    )

    assert Identity.by_actor_uri(alias.actor_uri).pk == canonical.pk
    assert Identity.by_actor_uri(canonical.actor_uri).pk == canonical.pk


@pytest.mark.django_db
def test_is_actor_uri_accepts_an_alias_uri(config_system):
    domain = Domain.get_remote_domain("example.com")
    canonical = Identity.objects.create(
        actor_uri="https://example.com/ruben",
        username="ruben",
        domain=domain,
        local=False,
    )
    Identity.objects.create(
        actor_uri="https://example.com/users/ruben",
        local=False,
        canonical=canonical,
    )

    assert canonical.is_actor_uri("https://example.com/ruben")
    assert canonical.is_actor_uri("https://example.com/users/ruben")
    assert not canonical.is_actor_uri("https://example.com/someone-else")


@pytest.mark.django_db
def test_alias_uri_is_accepted_by_the_activity_handlers(config_system, identity):
    """
    A peer that knows the actor by its old URI names that one in the Undo it
    sends. Comparing against actor_uri alone rejected the actor's own undo and
    left the follow stuck.
    """
    from activities.models import Post, PostInteraction, PostInteractionStates
    from core.exceptions import ActorMismatchError
    from users.models import Block, Follow

    domain = Domain.get_remote_domain("remote.example")
    canonical = Identity.objects.create(
        actor_uri="https://remote.example/ruben",
        username="ruben",
        domain=domain,
        local=False,
        inbox_uri="https://remote.example/ruben/inbox",
    )
    alias_uri = "https://remote.example/users/ruben"
    Identity.objects.create(
        actor_uri=alias_uri,
        local=False,
        canonical=canonical,
    )

    follow = Follow.objects.create(source=canonical, target=identity)
    Follow.handle_undo_ap(
        {
            "type": "Undo",
            "actor": alias_uri,
            "object": {
                "type": "Follow",
                "id": follow.uri or f"{alias_uri}#follows/1",
                "actor": alias_uri,
                "object": identity.actor_uri,
            },
        }
    )

    block = Block.objects.create(source=canonical, target=identity, mute=False)
    Block.handle_undo_ap(
        {
            "type": "Undo",
            "actor": alias_uri,
            "object": {
                "type": "Block",
                "id": block.uri or f"{alias_uri}#blocks/1",
                "actor": alias_uri,
                "object": identity.actor_uri,
            },
        }
    )
    assert not Block.objects.filter(pk=block.pk).exists()

    post = Post.objects.create(
        author=identity,
        local=True,
        content="<p>hi</p>",
        object_uri="https://example.com/posts/1",
    )
    interaction = PostInteraction.objects.create(
        identity=canonical,
        post=post,
        type=PostInteraction.Types.like,
        object_uri=f"{alias_uri}#likes/1",
        state=PostInteractionStates.fanned_out,
    )
    PostInteraction.handle_undo_ap(
        {
            "type": "Undo",
            "actor": alias_uri,
            "object": {
                "type": "Like",
                "id": interaction.object_uri,
                "actor": alias_uri,
                "object": post.object_uri,
            },
        }
    )
    interaction.refresh_from_db()
    assert interaction.state == "undone_fanned_out"

    # A stranger is still a stranger
    other = Identity.objects.create(
        actor_uri="https://remote.example/someone",
        username="someone",
        domain=domain,
        local=False,
    )
    assert not canonical.is_actor_uri(other.actor_uri)
    with pytest.raises(ActorMismatchError):
        Post.handle_delete_ap(
            {
                "type": "Delete",
                "actor": other.actor_uri,
                "object": post.object_uri,
            }
        )


@pytest.mark.django_db
def test_pruneidentities_keeps_rows_that_resolve_an_alias(config_system, settings):
    """
    A merged alias holds nothing, so it looks prunable, but it is what
    resolves peers still addressing the actor by its URI. Deleting it undoes
    the repair: the next delivery makes a fresh handle-less row the
    document-id guard then refuses.
    """
    from io import StringIO

    from django.core.management import call_command

    settings.SETUP.REMOTE_PRUNE_HORIZON = 30
    domain = Domain.get_remote_domain("remote.example")
    canonical = Identity.objects.create(
        actor_uri="https://remote.example/ruben",
        username="ruben",
        domain=domain,
        local=False,
    )
    alias = Identity.objects.create(
        actor_uri="https://remote.example/users/ruben",
        local=False,
        canonical=canonical,
    )
    unused = Identity.objects.create(
        actor_uri="https://remote.example/nobody",
        local=False,
    )

    with pytest.raises(SystemExit):
        call_command("pruneidentities", stdout=StringIO())

    assert Identity.objects.filter(pk=alias.pk).exists()
    assert not Identity.objects.filter(pk=unused.pk).exists()
    # And the identity the alias names, which holds nothing of its own either:
    # deleting it would null the alias out and strand the actor
    assert Identity.objects.filter(pk=canonical.pk).exists()


@pytest.mark.django_db
@pytest.mark.httpx_mock(
    assert_all_requests_were_expected=False,
    assert_all_responses_were_requested=False,
)
def test_a_merged_alias_is_never_refetched(httpx_mock, config_system):
    """
    A retired endpoint answering 410 makes fetch_actor delete the row, which
    would take the mapping with it and strand every peer still addressing the
    actor by that URI.
    """
    domain = Domain.get_remote_domain("remote.example")
    canonical = Identity.objects.create(
        actor_uri="https://remote.example/ruben",
        username="ruben",
        domain=domain,
        local=False,
    )
    alias = Identity.objects.create(
        actor_uri="https://remote.example/users/ruben",
        local=False,
        canonical=canonical,
    )
    httpx_mock.add_response(url=alias.actor_uri, status_code=410, is_reusable=True)

    assert alias.fetch_actor() is False
    assert Identity.objects.filter(pk=alias.pk).exists()
    assert Identity.by_actor_uri(alias.actor_uri).pk == canonical.pk
    # And stator leaves it alone rather than retrying the retired endpoint
    assert IdentityStates.handle_outdated(alias) == IdentityStates.updated


@pytest.mark.django_db
@pytest.mark.httpx_mock(assert_all_requests_were_expected=False)
def test_a_gone_actor_is_handed_to_neodb_before_its_row_goes(
    httpx_mock, config_system, monkeypatch
):
    """
    A 410 deletes the row like an incoming Delete does, so neodb has to be told
    the same way, or the identity's pieces outlive it and every page that
    checks their owner fails on the missing row.
    """
    domain = Domain.get_remote_domain("remote.example")
    gone = Identity.objects.create(
        actor_uri="https://remote.example/users/gone",
        username="gone",
        domain=domain,
        local=False,
    )
    httpx_mock.add_response(url=gone.actor_uri, status_code=410)
    enqueued = []
    monkeypatch.setattr(
        "django.conf.settings.NEODB_MQ",
        type("Queue", (), {"enqueue": lambda self, *a, **kw: enqueued.append(a)})(),
    )

    assert gone.fetch_actor() is False

    assert not Identity.objects.filter(pk=gone.pk).exists()
    assert enqueued == [("takahe.ap_handlers.identity_deleted", gone.pk)]
