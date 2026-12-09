import copy
import datetime

import pytest
from dateutil.tz import tzutc
from pyld import jsonld

from activities.models import FanOut, Post
from core.ld import (
    DEFAULT_EXTENSION_TERMS,
    canonicalise,
    get_ap_link,
    get_first_concrete_type,
    get_language,
    parse_ld_date,
    schemas,
)
from users.models import Identity


def test_parse_ld_date():
    """
    Tests that the various kinds of LD dates that we see will work
    """
    difference = parse_ld_date("2022-11-16T15:57:58Z") - datetime.datetime(
        2022,
        11,
        16,
        15,
        57,
        58,
        tzinfo=tzutc(),
    )
    assert difference.total_seconds() == 0

    difference = parse_ld_date("2022-11-16T15:57:58.123Z") - datetime.datetime(
        2022,
        11,
        16,
        15,
        57,
        58,
        tzinfo=tzutc(),
    )
    assert difference.total_seconds() == 0

    difference = parse_ld_date("2022-12-16T13:32:08+00:00") - datetime.datetime(
        2022,
        12,
        16,
        13,
        32,
        8,
        tzinfo=tzutc(),
    )
    assert difference.total_seconds() == 0


def test_canonicalise_single_attachment():
    data = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            {
                "schema": "http://schema.org#",
                "PropertyValue": "schema:PropertyValue",
                "value": "schema:value",
            },
        ],
        "attachment": [
            {
                "type": "http://schema.org#PropertyValue",
                "name": "Location",
                "http://schema.org#value": "Test Location",
            },
        ],
    }

    parsed = canonicalise(data)
    attachment = parsed["attachment"]

    assert attachment["type"] == "PropertyValue"
    assert attachment["name"] == "Location"
    assert attachment["value"] == "Test Location"


def test_canonicalise_multiple_attachment():
    data = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            {
                "schema": "http://schema.org#",
                "PropertyValue": "schema:PropertyValue",
                "value": "schema:value",
            },
        ],
        "attachment": [
            {
                "type": "http://schema.org#PropertyValue",
                "name": "Attachment 1",
                "http://schema.org#value": "Test 1",
            },
            {
                "type": "http://schema.org#PropertyValue",
                "name": "Attachment 2",
                "http://schema.org#value": "Test 2",
            },
        ],
    }

    parsed = canonicalise(data)
    attachment = parsed["attachment"]

    assert len(attachment) == 2

    assert attachment[0]["type"] == "PropertyValue"
    assert attachment[0]["name"] == "Attachment 1"
    assert attachment[0]["value"] == "Test 1"

    assert attachment[1]["type"] == "PropertyValue"
    assert attachment[1]["name"] == "Attachment 2"
    assert attachment[1]["value"] == "Test 2"


def test_get_language():
    assert (
        get_language(
            {
                "contentMap": {
                    "en": "<p>Hello</p>",
                    "es": "<p>hola</p>",
                },
                "nameMap": {"de": "Hallo"},
                "summaryMap": {"fr": "Bonjour"},
            }
        )
        == "en"
    )
    assert (
        get_language(
            {
                "nameMap": {"de": "Hallo"},
                "summaryMap": {"fr": "Bonjour"},
            }
        )
        == "de"
    )
    assert (
        get_language(
            {
                "summaryMap": {"fr": "Bonjour"},
            }
        )
        == "fr"
    )
    assert get_language({"contentMap": {"en-gb": "<p>Hello</p>"}}) == "en"
    assert get_language({"contentMap": {"en_GB": "<p>Hello</p>"}}) == "en"
    assert get_language({"contentMap": {"EN": "<p>Hello</p>"}}) == "en"
    assert get_language({"contentMap": {"und": "<p>Hello</p>"}}) is None
    assert get_language({}) is None


def test_get_first_concrete_type():
    """
    JSON-LD permits "type" to be a list, so we have to cope with both forms
    """
    ACTOR_TYPES = ["person", "service", "application", "group", "organization"]

    assert get_first_concrete_type("Person") == "person"
    assert get_first_concrete_type(["Person"]) == "person"
    # Generic AS base classes lose to a concrete sibling
    assert get_first_concrete_type(["Object", "Note"]) == "note"
    assert get_first_concrete_type(["Activity", "Create"]) == "create"
    # ... but are still returned if that's all we got
    assert get_first_concrete_type(["Collection"]) == "collection"

    # A known type wins regardless of position, so a vocabulary-prefixed
    # duplicate doesn't get stored as the actor type
    assert get_first_concrete_type(["Person", "foaf:Person"], ACTOR_TYPES) == "person"
    assert get_first_concrete_type(["foaf:Person", "Person"], ACTOR_TYPES) == "person"
    # Nothing known: fall back to the first concrete type
    assert get_first_concrete_type(["foaf:Person"], ACTOR_TYPES) == "foaf:person"

    # Junk in, None out
    assert get_first_concrete_type(None) is None
    assert get_first_concrete_type("") is None
    assert get_first_concrete_type([]) is None
    assert get_first_concrete_type([{"id": "Person"}]) is None
    assert get_first_concrete_type({"@value": "Person"}) is None


def test_get_ap_link():
    """
    AS "url" can be a bare URI, an embedded Link, or an array of either
    """
    assert get_ap_link("https://example.com/a")[0] == "https://example.com/a"
    assert get_ap_link({"type": "Link", "href": "https://example.com/a"})[0] == (
        "https://example.com/a"
    )
    # Object subclasses carry the URI under "url" rather than "href"
    assert get_ap_link({"type": "Image", "url": "https://example.com/a.png"})[0] == (
        "https://example.com/a.png"
    )

    # Some servers advertise the same actor over several transports; the
    # HTML permalink is the one worth keeping as a profile link
    links = [
        {
            "type": "Link",
            "mediaType": "application/activity+json",
            "href": "https://example.com/actor.jsonld",
        },
        {
            "type": "Link",
            "mediaType": "text/html",
            "href": "https://example.com/",
        },
        {
            "type": "Link",
            "mediaType": "application/activity+json",
            "href": "ipns://example.com/actor.ipns.jsonld",
        },
    ]
    url, metadata = get_ap_link(links, preferred_media_type="text/html")
    assert url == "https://example.com/"
    assert metadata["mediaType"] == "text/html"
    # No preference (or no match): first usable candidate wins
    assert get_ap_link(links)[0] == "https://example.com/actor.jsonld"
    assert get_ap_link(links, preferred_media_type="text/plain")[0] == (
        "https://example.com/actor.jsonld"
    )

    # Junk in, nothing out - callers fall back rather than store a stringified
    # list in a CharField
    assert get_ap_link(None) == (None, {})
    assert get_ap_link([]) == (None, {})
    assert get_ap_link({"type": "Link"}) == (None, {})


ACTIVITYSTREAMS = "https://www.w3.org/ns/activitystreams"
QUOTED_URI = "https://remote.test/posts/original"
QUOTE_LINK_TYPE = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def _blank_node_terms(document: dict) -> set[str]:
    """Keys and types that only the catch-all vocabulary maps"""
    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            types = node.get("@type", [])
            for t in [types] if isinstance(types, str) else types:
                if t.startswith("_:"):
                    found.add(t)
            for key, value in node.items():
                if key.startswith("_:"):
                    found.add(key)
                walk(value)

    walk(jsonld.expand(copy.deepcopy(document)))
    return found


def _public_quote_post_create(identity: Identity) -> dict:
    post = Post.create_local(
        author=identity,
        content="<p>Quoting #fediverse</p>",
        visibility=Post.Visibilities.public,
    )
    post.quote_url = QUOTED_URI
    post.save()
    # pyld cannot deepcopy the lazy urlman values of a fresh instance
    document = Post.objects.get(pk=post.pk).to_fan_out_ap(FanOut.Types.post)
    assert document is not None
    document.pop("signature")
    return document


def test_extension_terms_agree_with_bundled_litepub_terms():
    """Both sets are in TRUSTED_INBOUND_CONTEXT, so a shared term must mean one IRI"""
    litepub = schemas["*/schemas/litepub-0.1.jsonld"]["document"]["@context"][2]
    for term in DEFAULT_EXTENSION_TERMS.keys() & litepub.keys():
        document = {"type": "Note", term: "https://remote.test/value"}
        ours = {"@context": [ACTIVITYSTREAMS, DEFAULT_EXTENSION_TERMS], **document}
        theirs = {"@context": [ACTIVITYSTREAMS, litepub], **document}
        assert jsonld.expand(ours) == jsonld.expand(theirs), term


@pytest.mark.django_db
def test_public_quote_post_terms_are_defined(identity: Identity, config_system):
    """
    Mastodon compacts an LD-signed activity with its own context. A key that
    it defines and we do not cannot compact back, so it reads no quote policy.
    """
    document = _public_quote_post_create(identity)
    assert document["object"]["interactionPolicy"] == {
        "canQuote": {"automaticApproval": "as:Public"}
    }
    # Mastodon has no term for quoteUrl, so its catch-all gives the key back
    assert _blank_node_terms(document) == {"_:quoteUrl"}


@pytest.mark.django_db
def test_actor_terms_are_defined(identity: Identity, config_system):
    identity.public_key_id = identity.actor_uri + "#main-key"
    document = canonicalise(identity.to_ap(), include_security=True)
    assert document["featuredTags"] == identity.featured_tags_uri
    assert document["upcomingEvents"] == identity.actor_uri + "collections/events/"
    assert document["attributionDomains"] == [identity.domain_id]
    assert document["interactionPolicy"] == {
        "canFeature": {"automaticApproval": "as:Public"}
    }
    assert _blank_node_terms(document) == set()


@pytest.mark.django_db
@pytest.mark.parametrize("trusted", [False, True])
def test_quote_post_keys_stay_bare_when_received(
    identity: Identity, config_system, trusted: bool
):
    document = _public_quote_post_create(identity)
    received = canonicalise(
        document, include_security=True, outbound=False, trusted=trusted
    )["object"]
    for key in ("quote", "quoteUri", "_misskey_quote"):
        assert received[key] == QUOTED_URI
    assert received["interactionPolicy"] == {
        "canQuote": {"automaticApproval": "as:Public"}
    }
    # the signature does not cover an undefined term, so a relayed copy drops it
    assert ("quoteUrl" in received) is not trusted


@pytest.mark.django_db
def test_relayed_quote_from_sender_without_terms(config_system, remote_identity):
    """
    Older senders leave the quote keys undefined, so a relayed copy drops
    them. The FEP-e232 tag link still names the quoted post.
    """
    document = {
        "@context": [ACTIVITYSTREAMS, {"Hashtag": "as:Hashtag"}],
        "id": remote_identity.actor_uri + "posts/1/",
        "type": "Note",
        "attributedTo": remote_identity.actor_uri,
        "published": "2024-01-01T00:00:00Z",
        "content": "<p>Quoting</p>",
        "to": ["as:Public"],
        "quote": QUOTED_URI,
        "quoteUrl": QUOTED_URI,
        "quoteUri": QUOTED_URI,
        "_misskey_quote": QUOTED_URI,
        "interactionPolicy": {"canQuote": {"automaticApproval": ["as:Public"]}},
        "tag": [{"type": "Link", "mediaType": QUOTE_LINK_TYPE, "href": QUOTED_URI}],
    }
    data = canonicalise(document, include_security=True, outbound=False, trusted=True)
    assert "quote" not in data
    assert "interactionPolicy" not in data
    assert Post.by_ap(data, create=True).quote_url == QUOTED_URI
