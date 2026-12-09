import base64
import datetime
import json
import logging
from urllib.parse import urldefrag, urlparse

from activities.models import Post
from activities.services import TimelineService
from core import sentry
from core.decorators import cache_page
from core.event_time import read_event_times
from core.json import clean_json
from core.ld import GENERIC_AS_TYPES, canonicalise, get_str_or_id, parse_ld_date
from core.signatures import (
    HttpSignature,
    LDSignature,
    VerificationError,
    VerificationFormatError,
)
from core.views import StaticContentView
from django.conf import settings
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import cache_control
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import View
from pyld.jsonld import JsonLdError
from takahe.neodb import __version__ as __neodb_version__

from users.models import FeatureAuthorization, Identity, InboxMessage, SystemActor
from users.models.domain import Domain
from users.shortcuts import by_handle_or_404

logger = logging.getLogger(__name__)

# Activities whose requester is implicit rather than carried in `actor`.
# A FEP-7aa9 FeatureRequest names only `object` (the actor to feature) and
# `instrument` (the collection); the requester owns that collection and is
# proven by the signature on the delivery. Mastodon's
# ActivityPub::FeatureRequestSerializer emits id, type, object and instrument
# and nothing else, so without this the inbox rejects every real one.
IMPLICIT_ACTOR_TYPES = {
    "featurerequest",
    "https://w3id.org/fep/7aa9#featurerequest",
}


class HttpResponseUnauthorized(HttpResponse):
    status_code = 401


def ld_signature_creator(document: dict) -> str | None:
    """
    The actor URI credited with the document's LD signature, or None when there
    is no well-formed signature block. Malformed blocks are reported by the
    inbox itself, so this only has to be lenient.
    """
    signature = document.get("signature")
    if not isinstance(signature, dict):
        return None
    creator = signature.get("creator")
    if not isinstance(creator, str):
        return None
    return urldefrag(creator).url


def usable_actor_uri(candidate: str | None) -> str | None:
    """
    A candidate is only usable as an actor if it names one: the payload actor,
    keyId and creator are all sender-controlled, and anything without a
    hostname would reach actor and domain lookup as garbage before a signature
    has been checked.
    """
    if not candidate:
        return None
    parts = urlparse(candidate)
    if parts.scheme not in ["http", "https"] or not parts.hostname:
        return None
    return candidate


def signed_by_actor(key_id_actor: str | None, actor_uri: str) -> bool:
    """
    Whether an HTTP signature's keyId, without its fragment, names the actor
    itself: the actor URI, or the actor URI plus one path segment (GoToSocial's
    /main-key, BookWyrm's trailing slash). The key used to verify is still the
    actor's own, fetched from its document, so this only decides direct versus
    relay.
    """
    kid = key_id_actor or ""
    actor_prefix = actor_uri.rstrip("/")
    return (
        kid == actor_uri
        or kid.rstrip("/") == actor_prefix
        or (
            kid.startswith(actor_prefix + "/")
            and "/" not in kid[len(actor_prefix) + 1 :].rstrip("/")
        )
    )


def read_inbox_document(
    document: dict, key_id_actor: str | None
) -> tuple[str, str | None] | HttpResponse:
    """
    Settles the document's type and actor in place, returning the type and
    the embedded object's type, or the response refusing the document.
    """
    # JSON-LD allows a list of types; adopt the first concrete one
    # (preserving case, which the comparisons below expect) so dispatch
    # here and in the handlers works off a single type string.
    document_type = document.get("type")
    if isinstance(document_type, list):
        named = [t for t in document_type if isinstance(t, str) and t]
        document_type = next(
            (t for t in named if t.lower() not in GENERIC_AS_TYPES),
            named[0] if named else None,
        )
    if not isinstance(document_type, str) or not document_type:
        logger.warning("Inbox error: missing or invalid type")
        return HttpResponseBadRequest("Missing or invalid type")
    document["type"] = document_type
    document_subtype = None
    if isinstance(document.get("object"), dict):
        document_subtype = document["object"].get("type")

    # Find the Identity by the actor on the incoming item
    # This ensures that the signature used for the headers matches the actor
    # described in the payload.
    # `actor` may arrive embedded as an object rather than a bare URI, so
    # reduce it to the URI once here: identity lookup, relay detection,
    # signature matching and every handler downstream expect that URI, and
    # anything that does not name one has to be rejected before it reaches
    # domain lookup as garbage.
    actor_uri = usable_actor_uri(get_str_or_id(document.get("actor")))
    if not actor_uri:
        implicit_actor = document_type.lower() in IMPLICIT_ACTOR_TYPES
        # The LD signature creator comes first: it credits the origin,
        # while a relayed delivery is HTTP-signed by the relay. Where the
        # two differ this puts the request into relay_mode below, which is
        # what makes the relay prove itself and the origin prove the
        # document, rather than the relay's signature carrying it alone.
        signer_uri = usable_actor_uri(
            ld_signature_creator(document)
        ) or usable_actor_uri(key_id_actor)
        if not implicit_actor or not signer_uri:
            logger.warning("Inbox error: unspecified or invalid actor")
            return HttpResponseBadRequest("Unspecified actor")
        # Adopt the signer as the actor so blocking, signature verification
        # and the handlers downstream all work off one notion of who sent
        # the activity. Nothing is trusted yet: the signature is verified
        # below exactly as it is for any other delivery, and it is that
        # check which makes this attribution safe.
        actor_uri = signer_uri
    document["actor"] = actor_uri
    return document_type, document_subtype


class FederatedView(View):
    """
    Base class for all views requires federation
    """

    def dispatch(self, request, *args, **kwargs):
        if settings.SETUP.NO_FEDERATION:
            return HttpResponse(status=503)
        return super().dispatch(request, *args, **kwargs)


class FederatedStaticView(StaticContentView):
    """
    Base class for all static views requires federation
    """

    def dispatch(self, request, *args, **kwargs):
        if settings.SETUP.NO_FEDERATION:
            return HttpResponse(status=503)
        return super().dispatch(request, *args, **kwargs)


class HostMeta(View):
    """
    Returns a canned host-meta response
    """

    def get(self, request):
        return HttpResponse(
            """<?xml version="1.0" encoding="UTF-8"?>
            <XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">
            <Link rel="lrdd" template="https://%s/.well-known/webfinger?resource={uri}"/>
            </XRD>"""
            % request.headers["host"],
            content_type="application/xrd+xml",
        )


class NodeInfo(View):
    """
    Returns the well-known nodeinfo response, pointing to the 2.0 one
    """

    def get(self, request):
        if not request.domain or not request.domain.local:
            raise Http404("Not a local domain")
        host = request.get_host()
        return JsonResponse(
            {
                "links": [
                    {
                        "rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                        "href": f"https://{host}/nodeinfo/2.0/",
                    }
                ]
            }
        )


@method_decorator(cache_page(), name="dispatch")
class NodeInfo2(View):
    """
    Returns the nodeinfo 2.0 response
    """

    def get(self, request):
        # Fetch some user stats
        if request.domain:
            local_identities = Identity.objects.filter(
                local=True, domain=request.domain
            ).count()
            local_posts = Post.objects.filter(
                local=True, author__domain=request.domain
            ).count()
            metadata = {
                "nodeName": request.config.site_name,
                "features": ["quote_posting", "editing", "polls"],
            }
        else:
            local_identities = Identity.objects.filter(local=True).count()
            local_posts = Post.objects.filter(local=True).count()
            metadata = {"features": ["quote_posting", "editing", "polls"]}
        if settings.SETUP.NO_FEDERATION:
            metadata["federation"] = {"enabled": False}
        return JsonResponse(
            {
                "version": "2.0",
                "software": {"name": "neodb", "version": __neodb_version__},
                "protocols": ["activitypub", "neodb"],
                "services": {"outbound": [], "inbound": []},
                "usage": {
                    "users": {"total": local_identities},
                    "localPosts": local_posts,
                },
                "openRegistrations": request.config.signup_allowed,
                "metadata": metadata,
            }
        )


@method_decorator(cache_page(), name="dispatch")
class Webfinger(FederatedView):
    """
    Services webfinger requests
    """

    def get(self, request):
        resource = request.GET.get("resource")
        if not resource:
            return HttpResponseBadRequest("No resource specified")
        if not resource.startswith("acct:"):
            return HttpResponseBadRequest("Not an account resource")
        handle = resource[5:]

        if handle.startswith("__system__@"):
            # They are trying to webfinger the system actor
            actor = SystemActor()
        else:
            actor = by_handle_or_404(request, handle)
            if actor.deleted:
                # The only signal a peer can pull while the actor endpoint
                # still answers 200 with a Tombstone, which Mastodon does not
                # accept as a deletion.
                return HttpResponse(status=410)

        return JsonResponse(actor.to_webfinger(), content_type="application/jrd+json")


@method_decorator(csrf_exempt, name="dispatch")
class Inbox(FederatedView):
    """
    AP Inbox endpoint
    """

    def post(self, request, handle=None):
        sentry.count("ap.message.received")
        # Reject bodies that are unfeasibly big
        if len(request.body) > settings.JSONLD_MAX_SIZE:
            return HttpResponseBadRequest("Payload size too large")
        # Load the LD. Keep the raw parsed JSON separately: LD signatures are
        # computed over the original document structure, so verification must
        # use raw_document rather than the canonicalised form.
        try:
            raw_document = json.loads(request.body)
            document = canonicalise(
                clean_json(raw_document), include_security=True, outbound=False
            )
        except ValueError, JsonLdError:
            # pyld reports malformed JSON-LD with its own exception, and a
            # non-UTF-8 body arrives here as UnicodeDecodeError, so the log
            # line must not assume the body decodes either.
            logger.warning(
                "Inbox error when parsing JSON to LDDocument: %s",
                request.body.decode(errors="replace"),
            )
            return HttpResponseBadRequest("Error parsing JSON")

        # Parse the signature before looking at the actor: for the activity
        # types that carry no `actor`, the signer is the only statement of who
        # sent this. The signatures themselves are checked further down.
        http_sig_present = "Signature" in request.headers
        signature_details = None
        key_id_actor = None
        if http_sig_present:
            try:
                signature_details = HttpSignature.parse_signature(
                    request.headers["signature"]
                )
            except VerificationFormatError as e:
                logger.warning("Inbox error: Bad HTTP signature format: %s", e.args[0])
                return HttpResponseBadRequest(e.args[0])
            key_id_actor = urldefrag(signature_details["keyid"]).url

        read = read_inbox_document(document, key_id_actor)
        if isinstance(read, HttpResponse):
            return read
        if http_sig_present and not signed_by_actor(key_id_actor, document["actor"]):
            # Only the actor's LD signature vouches for a document someone
            # else delivers; read it with our own terms, not the sender's.
            try:
                document = canonicalise(
                    clean_json(json.loads(request.body)),
                    include_security=True,
                    outbound=False,
                    trusted=True,
                )
            except ValueError, JsonLdError:
                logger.warning("Inbox error: relayed document fails to parse")
                return HttpResponseBadRequest("Error parsing JSON")
            read = read_inbox_document(document, key_id_actor)
            if isinstance(read, HttpResponse):
                return read
        document_type, document_subtype = read
        ld_sig_present = "signature" in document

        identity = Identity.by_actor_uri(document["actor"], create=True, transient=True)
        if document_type == "Delete":
            if "object" not in document:
                # Nothing to delete, and the handlers dispatch on the object
                logger.warning("Inbox error: Delete without object")
                return HttpResponseBadRequest("Delete without object")
            if document["actor"] == document["object"] and identity._state.adding:
                # We don't have an Identity record for the user. No-op
                return HttpResponse(status=202)

        # See if it's from a blocked user or domain - without calling
        # fetch_actor, which would fetch data from potentially bad actor.
        # The handle domain comes from WebFinger, so the host serving the
        # actor is checked too. An unsaved Domain checks a host without
        # creating a row for every sender, or failing on one of our own.
        actor_host = Domain(domain=urlparse(document["actor"]).hostname or "")
        domain_blocked = actor_host.recursively_blocked() or bool(
            identity.domain_id
            and identity.domain_id.lower() != actor_host.domain
            and identity.domain
            and identity.domain.recursively_blocked()
        )
        if identity.blocked or domain_blocked:
            # I love to lie! Throw it away!
            logger.info(
                "Inbox: Discarded message from blocked %s %s",
                "domain" if domain_blocked else "user",
                identity.actor_uri,
            )
            return HttpResponse(status=202)

        # See if it's a type of message we know we want to ignore right now
        # (Lemmy-style group-announced votes and their undos, which we
        # don't tally). Announced Create/Update/Delete activities are let
        # through so group-relayed content (posts, comments, edits) can be
        # ingested from its origin.
        if document_type == "Announce" and document_subtype in [
            "Like",
            "Dislike",
            "Undo",
        ]:
            return HttpResponse(status=202)

        # An LD signature alone carries no time, so anyone holding a copy
        # could replay it: every delivery must be HTTP-signed too.
        if not http_sig_present:
            logger.warning(
                "Inbox: %s from %s has no HTTP signature, rejecting.",
                document_type,
                identity,
            )
            return HttpResponseUnauthorized("No HTTP signature")

        verified = False
        ld_sig_verified = False  # True when the LD signature itself checked out
        relay_mode = False  # True when HTTP signer != document actor
        relay_http_verified = False  # True when relay HTTP sig verified immediately
        metadata = {}

        # Authenticate HTTP signature if present, using the keyId parsed above to
        # detect relay deliveries (where the HTTP signer differs from
        # document["actor"]). An invalid signature is a hard rejection. For
        # unknown signers without a cached key, pre-compute data for deferred
        # verification.
        if http_sig_present:
            relay_mode = not signed_by_actor(key_id_actor, document["actor"])
            signer_identity = (
                Identity.by_actor_uri(key_id_actor, create=True, transient=True)
                if relay_mode
                else identity
            )

            try:
                if signer_identity.public_key:
                    HttpSignature.verify_request(request, signer_identity.public_key)
                    if relay_mode:
                        relay_http_verified = True
                        logger.debug(
                            "Inbox: relay HTTP sig from %s ok for %s",
                            signer_identity,
                            identity,
                        )
                    else:
                        verified = True
                        logger.debug(
                            "Inbox: %s from %s has good HTTP signature",
                            document_type,
                            identity,
                        )
                else:
                    logger.info("Inbox: No key available for %s", key_id_actor)
                    # Pre-compute signed cleartext for deferred verification.
                    if "digest" in request.headers:
                        expected_digest = HttpSignature.calculate_digest(request.body)
                        if request.headers["digest"] != expected_digest:
                            return HttpResponseBadRequest("Digest is incorrect")
                    headers_string = HttpSignature.headers_from_request(
                        request, signature_details["headers"], signature_details
                    )
                    sig_b64 = base64.b64encode(signature_details["signature"]).decode()
                    if relay_mode:
                        metadata["relay_http_sig"] = {
                            "relay_uri": key_id_actor,
                            "signature": sig_b64,
                            "headers_string": headers_string,
                            "signed_headers": signature_details["headers"],
                        }
                    else:
                        metadata["http_sig"] = {
                            "actor_uri": document["actor"],
                            "signature": sig_b64,
                            "headers_string": headers_string,
                            "signed_headers": signature_details["headers"],
                        }
            except VerificationFormatError as e:
                logger.warning("Inbox error: Bad HTTP signature format: %s", e.args[0])
                return HttpResponseBadRequest(e.args[0])
            except VerificationError:
                logger.warning(
                    "Inbox error: Bad HTTP signature from %s", signer_identity
                )
                # TODO: stale-key retry missing. This method only fetches when the key
                # is absent. If the key IS present but stale (remote actor rotated keys
                # after we cached them), deferred verification will fail permanently.
                return HttpResponseUnauthorized("Bad signature")

            # Relay deliveries must carry an LD signature from the document actor
            # so the true author can be authenticated independently of the relay.
            if relay_mode and not ld_sig_present:
                logger.warning(
                    "Inbox error: Relay from %s missing LD signature", signer_identity
                )
                return HttpResponseUnauthorized("Relay requires LD signature")

        # Validate LD Signature when HTTP sig did not already verify the message
        # (direct delivery), or always for relay where LD sig authenticates the
        # document actor independently of the relay.
        # Note: direct delivery with valid HTTP sig skips this block entirely —
        # matching Mastodon's behaviour and avoiding pyld/ruby-jsonld URDNA2015
        # interop failures.
        # https://docs.joinmastodon.org/spec/security/#ld
        if ld_sig_present and not verified:
            try:
                creator = urldefrag(document["signature"]["creator"]).url
            except KeyError, TypeError:
                logger.warning("Inbox error: Malformed LD signature block")
                return HttpResponseBadRequest("Malformed LD signature")
            if creator != document["actor"]:
                logger.warning(
                    "Inbox error: LD signature creator %s does not match actor %s",
                    creator,
                    document["actor"],
                )
                return HttpResponseUnauthorized(
                    "Signature creator does not match actor"
                )
            if relay_mode:
                # An LD signature never expires, so whoever kept a copy could
                # relay it again later, e.g. to bring back a deleted post.
                # Its signed creation time bounds that to the fan-out window.
                try:
                    signed_at = parse_ld_date(raw_document["signature"]["created"])
                    if signed_at.tzinfo is None:
                        signed_at = signed_at.replace(tzinfo=datetime.UTC)
                    stale = timezone.now() - signed_at > datetime.timedelta(
                        days=settings.FANOUT_LIMIT_DAYS
                    )
                except AttributeError, KeyError, TypeError, ValueError:
                    logger.warning("Inbox error: Malformed LD signature block")
                    return HttpResponseBadRequest("Malformed LD signature")
                if stale:
                    logger.warning(
                        "Inbox error: Relayed LD signature from %s is too old",
                        creator,
                    )
                    return HttpResponseUnauthorized("LD signature is too old")
            try:
                creator_identity = Identity.by_actor_uri(
                    creator, create=True, transient=True
                )
                if creator_identity.public_key:
                    # Verify against raw_document (original structure as signed),
                    # not the canonicalized form which may differ in N-Quads output.
                    LDSignature.verify_signature(
                        raw_document, creator_identity.public_key
                    )
                    ld_sig_verified = True
                    # For relay: only mark fully verified when relay HTTP was also
                    # confirmed immediately (not deferred).
                    if not relay_mode or relay_http_verified:
                        verified = True
                    logger.debug(
                        "Inbox: %s from %s has good LD signature",
                        document["type"],
                        creator_identity,
                    )
                else:
                    logger.info("Inbox: New actor, no key available: %s", creator)
                    # Store raw_document so deferred verification can also use the
                    # original structure rather than the canonicalized message.
                    metadata["ld_sig"] = {
                        "creator_uri": creator,
                        "raw_document": clean_json(raw_document),
                    }
            except VerificationFormatError as e:
                logger.warning("Inbox error: Bad LD signature format: %s", e.args[0])
                return HttpResponseBadRequest(e.args[0])
            except VerificationError:
                logger.warning(
                    "Inbox error: Bad LD signature from %s %s",
                    creator_identity,
                    document.get("id"),
                )
                return HttpResponseUnauthorized("Bad signature")

        # Don't allow injection of internal messages
        if document["type"].startswith("__"):
            return HttpResponseUnauthorized("Bad type")

        # Keep the original document when the activity is LD-signed and
        # concerns a reply to a LOCAL thread: forwarding it to the thread's
        # followers (AP 7.1.2) must re-send the exact structure the author
        # signed. The locality pre-check keeps storage and signature
        # verification off the hot path for the (vast) majority of inbound
        # replies that have nothing to do with our threads.
        forward_raw_document = None
        if ld_sig_present and document_type in ["Create", "Update", "Delete"]:
            keep = False
            obj = document.get("object")
            if document_type == "Delete":
                deleted_uri = obj if isinstance(obj, str) else (obj or {}).get("id")
                parent_uri = (
                    Post.objects.filter(object_uri=deleted_uri, local=False)
                    .exclude(in_reply_to__isnull=True)
                    .exclude(in_reply_to="")
                    .values_list("in_reply_to", flat=True)
                    .first()
                    if deleted_uri
                    else None
                )
            else:
                parent_uri = (
                    get_str_or_id(obj.get("inReplyTo"))
                    if isinstance(obj, dict)
                    else None
                )
            if parent_uri:
                keep = Post.objects.filter(object_uri=parent_uri, local=True).exists()
            # A valid HTTP signature skips LD verification above, but we
            # must not amplify a document whose LD signature would fail at
            # the receiving end: verify it before agreeing to forward.
            if keep and not ld_sig_verified:
                try:
                    creator = urldefrag(document["signature"]["creator"]).url
                    if creator == document["actor"] and identity.public_key:
                        LDSignature.verify_signature(raw_document, identity.public_key)
                        ld_sig_verified = True
                except KeyError, TypeError, VerificationError, VerificationFormatError:
                    logger.info(
                        "Inbox: Unverifiable LD signature, not forwarding %s",
                        document.get("id"),
                    )
            if keep and ld_sig_verified:
                # Re-parse the body: canonicalise mutates raw_document
                # (e.g. appending to @context) and forwarding must resend
                # exactly what the origin signed.
                forward_raw_document = json.loads(request.body)
                # A cleaned copy no longer matches its signature, so drop it
                if clean_json(forward_raw_document) is not forward_raw_document:
                    forward_raw_document = None

        if verified:
            InboxMessage.objects.create(
                message=document, raw_document=forward_raw_document
            )
        else:
            # Signatures present but keys unavailable; defer until
            # the actor's key can be fetched and the signature verified.
            logger.info(
                "Inbox: Deferring %s from %s pending key fetch",
                document["type"],
                identity,
            )
            InboxMessage.objects.create(
                message=document,
                metadata=metadata,
                raw_document=forward_raw_document,
            )
        sentry.count("ap.message.enqueued", attributes={"type": document_type.lower()})
        return HttpResponse(status=202)


class Outbox(FederatedView):
    """
    The ActivityPub outbox for an identity
    """

    def get(self, request, handle):
        self.identity = by_handle_or_404(
            self.request,
            handle,
            local=False,
            fetch=True,
        )
        # If this not a local actor, 404
        if not self.identity.local:
            raise Http404("Not a local identity")
        # Return an ordered collection with the most recent 10 public posts
        posts = list(
            self.identity.posts.not_hidden()
            .public()
            .prefetch_related("mentions", "emojis", "attachments")[:10]
        )
        replies = Post.public_replies_uris(posts)
        return JsonResponse(
            canonicalise(
                {
                    "type": "OrderedCollection",
                    "totalItems": len(posts),
                    "orderedItems": [
                        post.to_ap(replies_uris=replies.get(post.object_uri, []))
                        for post in posts
                    ],
                }
            ),
            content_type="application/activity+json",
        )


class FeaturedCollection(FederatedView):
    """
    An ordered collection of all pinned posts of an identity
    """

    def get(self, request, handle):
        self.identity = by_handle_or_404(
            request,
            handle,
            local=False,
            fetch=True,
        )
        if not self.identity.local:
            raise Http404("Not a local identity")
        posts = list(TimelineService(self.identity).identity_pinned())
        replies = Post.public_replies_uris(posts)
        return JsonResponse(
            canonicalise(
                {
                    "type": "OrderedCollection",
                    "id": self.identity.actor_uri + "collections/featured/",
                    "totalItems": len(posts),
                    "orderedItems": [
                        post.to_ap(replies_uris=replies.get(post.object_uri, []))
                        for post in posts
                    ],
                }
            ),
            content_type="application/activity+json",
        )


class UpcomingEvents(FederatedView):
    """
    The public events of an identity that are not over, the soonest first
    (FEP-8a8e upcomingEvents). Empty for one who keeps out of search, as
    NeoDB keeps such a member's pages from those signed out, or whose
    account is limited.
    """

    # the newest event posts read, and the events listed
    READ = 500
    LIMIT = 50

    def get(self, request: HttpRequest, handle: str) -> JsonResponse:
        self.identity = by_handle_or_404(request, handle, local=False, fetch=False)
        if not self.identity.local or self.identity.deleted:
            raise Http404("Not a local identity")
        posts: list[Post] = []
        if self.identity.indexable and not self.identity.limited:
            now = timezone.now()
            starts: list[tuple[datetime.datetime, int]] = []
            for pk, type_data in (
                self.identity.posts.not_hidden()
                .filter(
                    local=True,
                    type=Post.Types.event,
                    visibility=Post.Visibilities.public,
                    in_reply_to__isnull=True,
                )
                .order_by("-created")
                .values_list("pk", "type_data")[: self.READ]
            ):
                obj = type_data.get("object") if isinstance(type_data, dict) else None
                times = read_event_times(obj) if isinstance(obj, dict) else None
                if times is not None and times.over_at > now:
                    starts.append((times.start, pk))
            starts.sort(key=lambda s: (s[0].astimezone(datetime.UTC), s[1]))
            pks = [pk for _, pk in starts[: self.LIMIT]]
            found = {
                post.pk: post
                for post in Post.objects.filter(pk__in=pks)
                .select_related("author", "author__domain")
                .prefetch_related("mentions", "emojis", "attachments")
            }
            posts = [found[pk] for pk in pks if pk in found]
        replies = Post.public_replies_uris(posts)
        return JsonResponse(
            canonicalise(
                {
                    "type": "OrderedCollection",
                    "id": self.identity.upcoming_events_uri,
                    "totalItems": len(posts),
                    "orderedItems": [
                        post.to_ap(replies_uris=replies.get(post.object_uri, []))
                        for post in posts
                    ],
                }
            ),
            content_type="application/activity+json",
        )


class FeaturedTags(FederatedView):
    """
    An ordered collection of all pinned hashtags of an identity
    """

    def get(self, request, handle):
        self.identity = by_handle_or_404(
            request,
            handle,
            local=False,
            fetch=True,
        )
        if not self.identity.local:
            raise Http404("Not a local identity")
        tags = list(self.identity.hashtag_features.select_related("hashtag"))
        return JsonResponse(
            canonicalise(
                {
                    "type": "OrderedCollection",
                    "id": self.identity.actor_uri + "collections/tags/",
                    "totalItems": len(tags),
                    "orderedItems": [
                        tag.hashtag.to_ap(domain=request.domain) for tag in tags
                    ],
                }
            ),
            content_type="application/activity+json",
        )


class FeatureAuthorizationView(View):
    """
    Serves a FEP-7aa9 FeatureAuthorization at a dereferenceable URL so that
    third-party servers can verify that a local identity consented to being
    listed in a featured collection.
    """

    def get(self, request, handle, auth_id):
        if settings.SETUP.NO_FEDERATION:
            return HttpResponse(status=503)
        identity = by_handle_or_404(request, handle, local=False)
        if not identity.local:
            raise Http404("Not a local identity")
        auth = get_object_or_404(
            FeatureAuthorization.objects.select_related("identity"),
            pk=auth_id,
            identity=identity,
        )
        if not identity.discoverable:
            # Consent was withdrawn since the stamp was issued
            raise Http404("Feature authorization withdrawn")
        return JsonResponse(
            canonicalise(auth.to_ap(), include_security=True),
            content_type="application/activity+json",
        )


@method_decorator(cache_control(max_age=60 * 15), name="dispatch")
class EmptyOutbox(FederatedStaticView):
    """
    A fixed-empty outbox for the system actor
    """

    content_type: str = "application/activity+json"

    def get_static_content(self) -> str | bytes:
        return json.dumps(
            canonicalise(
                {
                    "type": "OrderedCollection",
                    "totalItems": 0,
                    "orderedItems": [],
                }
            )
        )


@method_decorator(cache_control(max_age=60 * 15), name="dispatch")
class SystemActorView(FederatedStaticView):
    """
    Special endpoint for the overall system actor
    """

    content_type: str = "application/activity+json"

    def get_static_content(self) -> str | bytes:
        return json.dumps(
            canonicalise(
                SystemActor().to_ap(),
                include_security=True,
            )
        )
