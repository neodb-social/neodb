import base64
import binascii
import json
import logging
from ssl import SSLCertVerificationError, SSLError
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import urlparse

import httpx
import idna
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone
from django.utils.http import http_date, parse_http_date
from httpx._types import TimeoutTypes
from pyld import jsonld

from core import sentry
from core.exceptions import ActivityPubDeliveryError
from core.files import SSRFAttemptError, check_url_safety
from core.ld import format_ld_date

logger = logging.getLogger(__name__)


class VerificationError(BaseException):
    """
    There was an error with verifying the signature
    """

    pass


class VerificationFormatError(VerificationError):
    """
    There was an error with the format of the signature (not if it is valid)
    """

    pass


class RsaKeys:
    @classmethod
    def generate_keypair(cls) -> tuple[str, str]:
        """
        Generates a new RSA keypair
        """
        private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        private_key_serialized = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        public_key_serialized = (
            private_key.public_key()
            .public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("ascii")
        )
        return private_key_serialized, public_key_serialized


class HttpSignature:
    """
    Allows for calculation and verification of HTTP signatures
    """

    MAX_FETCH_REDIRECTS = 5

    @classmethod
    def calculate_digest(cls, data, algorithm="sha-256") -> str:
        """
        Calculates the digest header value for a given HTTP body
        """
        if algorithm == "sha-256":
            digest = hashes.Hash(hashes.SHA256())
            digest.update(data)
            return "SHA-256=" + base64.b64encode(digest.finalize()).decode("ascii")
        else:
            raise ValueError(f"Unknown digest algorithm {algorithm}")

    @classmethod
    def headers_from_request(
        cls,
        request: HttpRequest,
        header_names: list[str],
        signature_params: "HttpSignatureDetails | None" = None,
    ) -> str:
        """
        Creates the to-be-signed header payload from a Django request.

        signature_params must be supplied when the signed headers list includes
        hs2019 pseudo-headers (created) or (expires), whose values come from
        the Signature header parameters rather than HTTP headers.
        """
        headers = {}
        for header_name in header_names:
            if header_name == "(request-target)":
                value = f"{request.method.lower()} {request.path}"
            elif header_name == "(created)":
                if not signature_params or "created" not in signature_params:
                    raise VerificationFormatError(
                        "Signature uses (created) but created parameter is absent"
                    )
                value = signature_params["created"]
            elif header_name == "(expires)":
                if not signature_params or "expires" not in signature_params:
                    raise VerificationFormatError(
                        "Signature uses (expires) but expires parameter is absent"
                    )
                value = signature_params["expires"]
            elif header_name == "content-type":
                value = request.headers["content-type"]
            elif header_name == "content-length":
                value = request.headers["content-length"]
            else:
                try:
                    value = request.META[
                        "HTTP_%s" % header_name.upper().replace("-", "_")
                    ]
                except KeyError:
                    raise VerificationFormatError(
                        f"Signed header not present in request: {header_name}"
                    )
            headers[header_name] = value
        return "\n".join(f"{name.lower()}: {value}" for name, value in headers.items())

    @classmethod
    def parse_signature(cls, signature: str) -> "HttpSignatureDetails":
        bits = {}
        for item in signature.split(","):
            name, value = item.split("=", 1)
            value = value.strip('"')
            bits[name.lower()] = value
        try:
            signature_details: HttpSignatureDetails = {
                "headers": bits["headers"].split(),
                "signature": base64.b64decode(bits["signature"]),
                "algorithm": bits["algorithm"],
                "keyid": bits["keyid"],
            }
        except KeyError as e:
            key_names = " ".join(bits.keys())
            # Treat missing fields as a format error so the inbox view
            # returns 400 rather than 500. Foreign signature schemes
            # (e.g. RFC 9421 `Signature: sig1=:...:`) parse cleanly into
            # `bits` but lack the Cavage/HS2019 keys we need.
            raise VerificationFormatError(
                f"Missing item from details (have: {key_names}, error: {e})"
            )
        except binascii.Error:
            raise VerificationFormatError("Invalid base64 in signature")
        # Pull hs2019 timestamp parameters if present
        if "created" in bits:
            signature_details["created"] = bits["created"]
        if "expires" in bits:
            signature_details["expires"] = bits["expires"]
        return signature_details

    @classmethod
    def compile_signature(cls, details: "HttpSignatureDetails") -> str:
        value = f'keyId="{details["keyid"]}",headers="'
        value += " ".join(h.lower() for h in details["headers"])
        value += '",signature="'
        value += base64.b64encode(details["signature"]).decode("ascii")
        value += f'",algorithm="{details["algorithm"]}"'
        return value

    @classmethod
    def verify_signature(
        cls,
        signature: bytes,
        cleartext: str,
        public_key: str,
    ):
        public_key_instance: rsa.RSAPublicKey = cast(
            rsa.RSAPublicKey,
            serialization.load_pem_public_key(public_key.encode("ascii")),
        )
        try:
            public_key_instance.verify(
                signature,
                cleartext.encode("utf8"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except InvalidSignature:
            raise VerificationError("Signature mismatch")

    # 300 s matches Mastodon's clock-skew window (CLOCK_SKEW_MARGIN = 1 hour was
    # too broad; 300 s is the practical default used by most implementations).
    _DATE_SKEW_LIMIT = 300  # seconds

    @classmethod
    def _check_timestamp_skew(cls, timestamp: float, label: str) -> None:
        """Raise VerificationFormatError if |now - timestamp| exceeds the limit."""
        if not isinstance(timestamp, (int, float)) or not (timestamp == timestamp):
            # reject NaN / non-numeric values that would silently bypass the check
            raise VerificationFormatError(f"Invalid timestamp for {label}")
        skew = timezone.now().timestamp() - timestamp
        if abs(skew) > cls._DATE_SKEW_LIMIT:
            logger.warning(
                "Inbox: %s skew %.0fs (limit %ds)", label, skew, cls._DATE_SKEW_LIMIT
            )
            raise VerificationFormatError(f"{label} is too far away")

    @classmethod
    def check_digest_coverage(cls, key_id: str, signed_headers: list[str]) -> bool:
        """
        Reports whether a verified POST signature covers the Digest header.

        Mastodon and Misskey reject a POST whose signature does not cover Digest,
        because the body is then unauthenticated. This only logs for now, so we
        can measure which senders would break before making it a hard failure.
        Call it only after the signature verified, so forged requests cannot
        flood the log.
        """
        # parse_signature keeps the sender's casing; the signed payload is
        # built case-insensitively, so compare the same way.
        if "digest" in (name.lower() for name in signed_headers):
            return True
        logger.error(
            "Inbox: POST signature from %s does not cover Digest (headers=%s)",
            key_id,
            " ".join(signed_headers),
            extra={"keyid": key_id, "signed_headers": signed_headers},
        )
        return False

    @classmethod
    def verify_request(cls, request, public_key, skip_date=False):
        """
        Verifies that the request has a valid signature for its body
        """
        # Verify body digest
        if "digest" in request.headers:
            expected_digest = HttpSignature.calculate_digest(request.body)
            if request.headers["digest"] != expected_digest:
                raise VerificationFormatError("Digest is incorrect")
        # Verify date header. parse_http_date raises OverflowError or ValueError on
        # malformed input; surface those as VerificationFormatError (400) not 500.
        if "date" in request.headers and not skip_date:
            try:
                cls._check_timestamp_skew(
                    parse_http_date(request.headers["date"]), "Date header"
                )
            except (OverflowError, ValueError) as exc:
                raise VerificationFormatError(f"Invalid Date header: {exc}") from exc
        # Get the signature details
        if "signature" not in request.headers:
            raise VerificationFormatError("No signature header present")
        signature_details = cls.parse_signature(request.headers["signature"])
        # Reject unknown algorithms.
        # hs2019 is used by some libraries to obfuscate the real algorithm per the spec
        # https://datatracker.ietf.org/doc/html/draft-cavage-http-signatures-12
        if (
            signature_details["algorithm"] != "rsa-sha256"
            and signature_details["algorithm"] != "hs2019"
        ):
            raise VerificationFormatError("Unknown signature algorithm")
        # Validate hs2019 (created) timestamp when used in place of Date header.
        # Note: (expires) is intentionally not enforced here — neither Mastodon nor
        # Pleroma enforce it, and doing so unilaterally would break interop with
        # senders that set a past (expires) but are otherwise valid.
        if "(created)" in signature_details["headers"] and not skip_date:
            try:
                cls._check_timestamp_skew(
                    int(signature_details["created"]), "(created) parameter"
                )
            except KeyError, ValueError, TypeError:
                raise VerificationFormatError("Invalid (created) parameter")
        # Build the signed string, passing params so (created)/(expires) can be resolved.
        headers_string = cls.headers_from_request(
            request, signature_details["headers"], signature_details
        )
        cls.verify_signature(
            signature_details["signature"],
            headers_string,
            public_key,
        )
        if request.method == "POST":
            cls.check_digest_coverage(
                signature_details["keyid"], signature_details["headers"]
            )

    @classmethod
    def signed_request(
        cls,
        uri: str,
        body: dict | None,
        private_key: str,
        key_id: str,
        content_type: str = "application/activity+json",
        method: Literal["get", "post"] = "post",
        timeout: TimeoutTypes = settings.SETUP.REMOTE_TIMEOUT,
    ):
        if settings.SETUP.NO_FEDERATION:
            return httpx.Response(200, json={})
        """
        Performs an async request to the given path, with a document, signed
        as an identity.
        """
        if "://" not in uri:
            raise ValueError("URI does not contain a scheme")
        # A URI with no usable host ("https:///u/admin", "https://[bad/") can
        # never be reached. httpx rejects its None Host header with a
        # TypeError, and urlparse raises ValueError, both outside the
        # httpx.RequestError tree every caller guards on.
        try:
            uri_parts = urlparse(uri)
            host = uri_parts.hostname
        except ValueError:
            host = None
        if not host:
            raise httpx.ConnectError(f"No valid host in {uri}")
        # Create the core header field set
        date_string = http_date()
        headers = {
            "(request-target)": f"{method} {uri_parts.path}",
            "Host": host,
            "Date": date_string,
        }
        # If we have a body, add a digest and content type
        if body is not None:
            body_bytes = json.dumps(body).encode("utf8")
            headers["Digest"] = cls.calculate_digest(body_bytes)
            headers["Content-Type"] = content_type
        else:
            body_bytes = b""
        # GET requests get implicit accept headers added
        if method == "get":
            headers["Accept"] = "application/activity+json,application/ld+json"
        # Sign the headers
        signed_string = "\n".join(
            f"{name.lower()}: {value}" for name, value in headers.items()
        )
        private_key_instance: rsa.RSAPrivateKey = cast(
            rsa.RSAPrivateKey,
            serialization.load_pem_private_key(
                private_key.encode("ascii"),
                password=None,
            ),
        )
        signature = private_key_instance.sign(
            signed_string.encode("utf8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        headers["Signature"] = cls.compile_signature(
            {
                "keyid": key_id,
                "headers": list(headers.keys()),
                "signature": signature,
                "algorithm": "rsa-sha256",
            }
        )

        # Announce ourselves with an agent similar to Mastodon
        headers["User-Agent"] = settings.TAKAHE_USER_AGENT

        # Send the request with all those headers except the pseudo one
        del headers["(request-target)"]
        with httpx.Client(
            timeout=timeout,
            event_hooks={"request": [check_url_safety]},
        ) as client:
            try:
                response = client.request(
                    method,
                    uri,
                    headers=headers,
                    content=body_bytes,
                    follow_redirects=False,
                )
                # follow GET redirects one hop at a time and only within the
                # requested host: the id checks compare against that host,
                # so a peer redirecting elsewhere could have its objects
                # forged by the redirect target
                hops = 0
                while method == "get" and response.is_redirect:
                    hops += 1
                    try:
                        target = response.url.join(response.headers["location"])
                    except httpx.InvalidURL as ex:
                        # not an HTTPError, so it would escape the callers'
                        # request error handling
                        raise httpx.ConnectError(
                            f"Fetch of {uri} redirected to an invalid URL: {ex}"
                        ) from None
                    if target.host != httpx.URL(uri).host:
                        raise httpx.ConnectError(
                            f"Fetch of {uri} redirected to another host: {target.host}"
                        )
                    if hops > cls.MAX_FETCH_REDIRECTS:
                        raise httpx.TooManyRedirects(
                            f"Fetch of {uri} exceeded {cls.MAX_FETCH_REDIRECTS} redirects"
                        )
                    response = client.request(
                        method, target, headers=headers, follow_redirects=False
                    )
            except SSLError as invalid_cert:
                # Not our problem if the other end doesn't have proper SSL
                logger.info("Invalid cert on %s %s", uri, invalid_cert)
                raise SSLCertVerificationError(invalid_cert) from invalid_cert
            except idna.IDNAError as ex:
                # Emoji and other non-IDNA2008 hosts raise from httpx.URL.host,
                # outside the httpx.HTTPError tree; they are simply unreachable.
                raise httpx.ConnectError(f"Invalid IDNA host: {ex}") from None
            except SSRFAttemptError:
                logger.warning("SSRF blocked on %s %s", method, uri)
                raise

            sentry.count("ap.message.sent", attributes={"method": method})
            if (
                method == "post"
                and response.status_code >= 400
                and response.status_code < 500
                and response.status_code not in [404, 410]
            ):
                raise ActivityPubDeliveryError(
                    uri, response.status_code, response.content
                )
            return response


class HttpSignatureDetails(TypedDict):
    algorithm: str
    headers: list[str]
    signature: bytes
    keyid: str
    created: NotRequired[str]  # hs2019 (created) parameter (Unix timestamp string)
    expires: NotRequired[str]  # hs2019 (expires) parameter (Unix timestamp string)


class LDSignature:
    """
    Creates and verifies signatures of JSON-LD documents
    """

    @classmethod
    def verify_signature(cls, document: dict, public_key: str) -> None:
        """
        Verifies a document
        """
        try:
            # causing side effects to the original document is bad form
            document = document.copy()
            # Strip out the signature from the incoming document
            signature = document.pop("signature")
            # Create the options document
            options = {
                "@context": "https://w3id.org/identity/v1",
                "creator": signature["creator"],
                "created": signature["created"],
            }
        except KeyError:
            raise VerificationFormatError("Invalid signature section")
        if signature["type"].lower() != "rsasignature2017":
            raise VerificationFormatError("Unknown signature type")
        # Get the normalised hash of each document
        final_hash = cls.normalized_hash(options) + cls.normalized_hash(document)
        # Verify the signature
        public_key_instance: rsa.RSAPublicKey = cast(
            rsa.RSAPublicKey,
            serialization.load_pem_public_key(public_key.encode("ascii")),
        )
        try:
            public_key_instance.verify(
                base64.b64decode(signature["signatureValue"]),
                final_hash,
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except InvalidSignature:
            raise VerificationError("LDSignature mismatch")
        except binascii.Error:
            raise VerificationFormatError("Invalid base64 in signatureValue")

    @classmethod
    def create_signature(
        cls, document: dict, private_key: str, key_id: str
    ) -> dict[str, str]:
        """
        Creates the signature for a document
        """
        # Create the options document
        options: dict[str, str] = {
            "@context": "https://w3id.org/identity/v1",
            "creator": key_id,
            "created": format_ld_date(timezone.now()),
        }
        # Get the normalised hash of each document
        final_hash = cls.normalized_hash(options) + cls.normalized_hash(document)
        # Create the signature
        private_key_instance: rsa.RSAPrivateKey = cast(
            rsa.RSAPrivateKey,
            serialization.load_pem_private_key(
                private_key.encode("ascii"),
                password=None,
            ),
        )
        signature = base64.b64encode(
            private_key_instance.sign(
                final_hash,
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        )
        # Add it to the options document along with other bits
        options["signatureValue"] = signature.decode("ascii")
        options["type"] = "RsaSignature2017"
        return options

    @classmethod
    def normalized_hash(cls, document) -> bytes:
        """
        Takes a JSON-LD document and create a hash of its URDNA2015 form,
        in the same way that Mastodon does internally.

        Reference: https://socialhub.activitypub.rocks/t/making-sense-of-rsasignature2017/347
        """
        norm_form = jsonld.normalize(
            document,
            {"algorithm": "URDNA2015", "format": "application/n-quads"},
        )
        digest = hashes.Hash(hashes.SHA256())
        digest.update(norm_form.encode("utf8"))
        return digest.finalize().hex().encode("ascii")
