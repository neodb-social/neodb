import datetime
import os
import re
import secrets
import ssl
import time
from html import unescape
from collections.abc import Iterable
from datetime import date, timedelta
from functools import cached_property, partial
from typing import TYPE_CHECKING, Any, ClassVar, Optional
from urllib.parse import quote, urlparse

import httpx
import urlman
from cachetools import TTLCache, cached
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.core.exceptions import SuspiciousOperation
from django.core.files.storage import Storage, storages
from django.db import models, transaction
from django.template.defaultfilters import linebreaks_filter
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _
from lxml import etree

from common.event_time import ap_event_status, read_event_times
from common.models import SiteConfig
from common.utils import json_ld_dumps
from common.validators import is_valid_url

from .html import ContentRenderer, FediverseHtmlParser
from .uris import *
from .uris import ProxyAbsoluteUrl, proxy_capability

if TYPE_CHECKING:
    from django_stubs_ext.db.models.manager import RelatedManager


DATETIME_MS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def format_ld_date(value: datetime.datetime) -> str:
    # We chop the timestamp to be identical to the timestamps returned by
    # Mastodon's API, because some clients like Toot! (for iOS) are especially
    # picky about timestamp parsing.
    return f"{value.strftime(DATETIME_MS_FORMAT)[:-4]}Z"


_AS_DURATION_RE = re.compile(r"PT(?=\d)(?:(\d{1,6})H)?(?:(\d{1,6})M)?(?:(\d{1,6})S)?")
_AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
_PLACE_PAGE_PATH = re.compile(r"^/place/[A-Za-z0-9]{21,22}/?$")
_LEADING_MENTIONS = re.compile(r"^(?:@[\w.\-]+(?:@[\w.\-]+)?[\s,:]*)+")


def _as_first(value: Any) -> Any:
    return (value[0] if value else None) if isinstance(value, list) else value


def _as_text(value: Any) -> str:
    value = _as_first(value)
    if not isinstance(value, str):
        return ""
    try:
        # strip_tags keeps character references; the template escapes again
        return unescape(strip_tags(value)).strip()
    except SuspiciousOperation:
        # strip_tags gives up on deeply nested markup
        return ""


def _as_http_url(value: Any) -> str | None:
    value = _as_first(value)
    if isinstance(value, dict):
        value = value.get("href") or value.get("id")
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    return None


def _url_host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return urlparse(url).hostname
    except ValueError:
        return None


def _as_duration(value: Any) -> int | None:
    m = _AS_DURATION_RE.fullmatch(value) if isinstance(value, str) else None
    if not m:
        return None
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s or None


def _as_place_address(address: Any) -> str:
    address = _as_first(address)
    if isinstance(address, dict):
        parts = (
            _as_text(address.get(k))
            for k in ("streetAddress", "addressLocality", "addressCountry")
        )
        return ", ".join(p for p in parts if p)
    return _as_text(address)


_EVENT_STATUS_LABELS = {
    "EventTentative": _("Tentative"),
    "EventCancelled": _("Cancelled"),
    "EventMovedOnline": _("Moved online"),
    "EventPostponed": _("Postponed"),
    "EventRescheduled": _("Rescheduled"),
}


def _event_details(obj: dict[str, Any]) -> dict[str, Any]:
    """Time, status and places of an AS Event, local or remote.

    Times are read as the mirror and the prune read them (common.event_time):
    in the zone of the event when it names one, else in the offset of
    startTime. An all-day event (FEP-8a8e) has dates only, and an end with
    displayEndTime false is not shown.
    """
    details: dict[str, Any] = {}
    times = read_event_times(obj)
    if times is not None:
        start, end = times.start, times.end
        details["start"] = start
        details["zone_abbr"] = start.tzname() or ""
        if times.all_day:
            details["all_day"] = True
            details["start_date"] = start.date()
            details["end_date"] = end.date() if end else start.date()
        elif end and times.end_shown:
            details["end"] = end
            details["end_same_day"] = end.date() == start.date()
        details["over"] = times.over_at <= timezone.now()
    status = ap_event_status(obj)
    if status in _EVENT_STATUS_LABELS:
        details["status"] = status
        details["status_label"] = _EVENT_STATUS_LABELS[status]
    locations = obj.get("location")
    if not isinstance(locations, list):
        locations = [locations]
    places = [p for p in locations if isinstance(p, dict)]
    online = next((p for p in places if p.get("type") == "VirtualLocation"), None)
    if online and _as_http_url(online.get("url")):
        details["online_url"] = _as_http_url(online.get("url"))
    else:
        # Mobilizon and NeoDB send the link of an event at a place so
        attachments = obj.get("attachment")
        for a in attachments if isinstance(attachments, list) else [attachments]:
            if (
                isinstance(a, dict)
                and a.get("type") == "Link"
                and a.get("name") == "Website"
                and (url := _as_http_url(a.get("href")) or _as_http_url(a.get("url")))
            ):
                details["online_url"] = url
                break
    places = [p for p in places if p.get("type") != "VirtualLocation"]
    place = next((p for p in places if p.get("type") == "Place"), None)
    place = place or (places[0] if places else None)
    if place:
        venue = _as_text(place.get("name"))
        if _as_http_url(venue):
            details.setdefault("online_url", venue)
        elif venue:
            details["venue"] = venue
            url = _as_http_url(place.get("url")) or _as_http_url(place.get("id"))
            # a link only to a place page of this site
            site = settings.SITE_INFO["site_url"]
            if url and url.startswith(site + "/"):
                if _PLACE_PAGE_PATH.match(url[len(site) :]):
                    details["venue_url"] = url
        address = _as_place_address(place.get("address"))
        if address and address != venue:
            details["address"] = address
    return details


class Snowflake:
    """
    Snowflake ID generator and parser.
    """

    # Epoch is 2022/1/1 at midnight, as these are used for _created_ times in our
    # own database, not original publish times (which would need an earlier one)
    EPOCH = 1641020400

    TYPE_POST = 0b000
    TYPE_POST_INTERACTION = 0b001
    TYPE_IDENTITY = 0b010
    TYPE_REPORT = 0b011
    TYPE_FOLLOW = 0b100

    @classmethod
    def generate(cls, type_id: int) -> int:
        """
        Generates a snowflake-style ID for the given "type". They are designed
        to fit inside 63 bits (a signed bigint)

        ID layout is:
        * 41 bits of millisecond-level timestamp (enough for EPOCH + 69 years)
        * 19 bits of random data (1% chance of clash at 10000 per millisecond)
        * 3 bits of type information

        We use random data rather than a sequence ID to try and avoid pushing
        this job onto the DB - we may do that in future. If a clash does
        occur, the insert will fail and Stator will retry the work for anything
        that's coming in remotely, leaving us to just handle that scenario for
        our own posts, likes, etc.
        """
        # Get the current time in milliseconds
        now: int = int((time.time() - cls.EPOCH) * 1000)
        # Generate random data
        rand_seq: int = secrets.randbits(19)
        # Compose them together
        return (now << 22) | (rand_seq << 3) | type_id

    @classmethod
    def generate_post_at(cls, t: float) -> int:
        """
        Generates a snowflake-style ID for post at given time

        post time before EPOCH (2022) will be mixed in with Jan 2022
        """
        if t > cls.EPOCH:
            now: int = int((t - cls.EPOCH) * 1000)
        else:
            now = int(t) if t > 0 else 0
        # Generate random data
        rand_seq: int = secrets.randbits(19)
        # Compose them together
        return (now << 22) | (rand_seq << 3) | cls.TYPE_POST

    @classmethod
    def get_type(cls, snowflake: int) -> int:
        """
        Returns the type of a given snowflake ID
        """
        if snowflake < (1 << 22):
            raise ValueError("Not a valid Snowflake ID")
        return snowflake & 0b111

    @classmethod
    def get_time(cls, snowflake: int) -> float:
        """
        Returns the generation time (in UNIX timestamp seconds) of the ID
        """
        if snowflake < (1 << 22):
            raise ValueError("Not a valid Snowflake ID")
        return ((snowflake >> 22) / 1000) + cls.EPOCH

    # Handy pre-baked methods for django model defaults
    @classmethod
    def generate_post(cls) -> int:
        return cls.generate(cls.TYPE_POST)

    @classmethod
    def generate_post_interaction(cls) -> int:
        return cls.generate(cls.TYPE_POST_INTERACTION)

    @classmethod
    def generate_identity(cls) -> int:
        return cls.generate(cls.TYPE_IDENTITY)

    @classmethod
    def generate_report(cls) -> int:
        return cls.generate(cls.TYPE_REPORT)

    @classmethod
    def generate_follow(cls) -> int:
        return cls.generate(cls.TYPE_FOLLOW)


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


class Invite(models.Model):
    """
    An invite token, good for one signup.
    """

    class Meta:
        # managed = False
        db_table = "users_invite"

    # Should always be lowercase
    token = models.CharField(max_length=500, unique=True)

    # Admin note about this code
    note = models.TextField(null=True, blank=True)

    # Uses remaining (null means "infinite")
    uses = models.IntegerField(null=True, blank=True)

    # Expiry date
    expires = models.DateTimeField(null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    @classmethod
    def create_random(cls, uses=None, expires=None, note=None):
        return cls.objects.create(
            token="".join(
                secrets.choice("abcdefghkmnpqrstuvwxyz23456789") for i in range(20)
            ),
            uses=uses,
            expires=expires,
            note=note,
        )

    @property
    def valid(self):
        if self.uses is not None:
            if self.uses <= 0:
                return False
        if self.expires is not None:
            return self.expires >= timezone.now()
        return True


class User(AbstractBaseUser):
    if TYPE_CHECKING:
        identities: RelatedManager["Identity"]

    class Meta:
        # managed = False
        db_table = "users_user"

    email = models.EmailField(unique=True)
    admin = models.BooleanField(default=False)
    moderator = models.BooleanField(default=False)
    banned = models.BooleanField(default=False)
    deleted = models.BooleanField(default=False)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    last_seen = models.DateTimeField(auto_now_add=True)
    USERNAME_FIELD = "email"
    EMAIL_FIELD = "email"
    REQUIRED_FIELDS: ClassVar[list[str]] = []

    @property
    def is_active(self):  # pyrefly: ignore[bad-override]
        return not (self.deleted or self.banned)

    @property
    def is_superuser(self):
        return self.admin

    @property
    def is_staff(self):
        return self.admin

    def has_module_perms(self, module):
        return self.admin

    def has_perm(self, perm):
        return self.admin

    # @cached_property
    # def config_user(self) -> Config.UserOptions:
    #     return Config.load_user(self)


class Domain(models.Model):
    """
    Represents a domain that a user can have an account on.

    For protocol reasons, if we want to allow custom usernames
    per domain, each "display" domain (the one in the handle) must either let
    us serve on it directly, or have a "service" domain that maps
    to it uniquely that we can serve on that.

    That way, someone coming in with just an Actor URI as their
    entrypoint can still try to webfinger preferredUsername@actorDomain
    and we can return an appropriate response.

    It's possible to just have one domain do both jobs, of course.
    This model also represents _other_ servers' domains, which we treat as
    display domains for now, until we start doing better probing.
    """

    domain = models.CharField(max_length=250, primary_key=True)
    service_domain = models.CharField(
        max_length=250,
        null=True,
        blank=True,
        db_index=True,
        unique=True,
    )

    # state = StateField(DomainStates)
    state = models.CharField(max_length=100, default="outdated")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    # nodeinfo 2.0 detail about the remote server
    nodeinfo = models.JSONField(null=True, blank=True)

    # If we own this domain
    local = models.BooleanField()

    # If we have blocked this domain from interacting with us
    blocked = models.BooleanField(default=False)

    # Domains can be joinable by any user of the instance (as the default one
    # should)
    public = models.BooleanField(default=False)

    # If this is the default domain (shown as the default entry for new users)
    default = models.BooleanField(default=False)

    # Domains can also be linked to one or more users for their private use
    # This should be display domains ONLY
    users = models.ManyToManyField("takahe.User", related_name="domains", blank=True)

    # Free-form notes field for admins
    notes = models.TextField(blank=True, null=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class urls(urlman.Urls):
        root = "/admin/domains/"
        create = "/admin/domains/create/"
        edit = "/admin/domains/{self.domain}/"
        delete = "{edit}delete/"
        root_federation = "/admin/federation/"
        edit_federation = "/admin/federation/{self.domain}/"

    class Meta:
        # managed = False
        db_table = "users_domain"
        indexes: list = []

    @classmethod
    def get_remote_domain(cls, domain: str) -> "Domain":
        return cls.objects.get_or_create(domain=domain.lower(), local=False)[0]

    @classmethod
    def get_domain(cls, domain: str) -> Optional["Domain"]:
        try:
            return cls.objects.get(
                models.Q(domain=domain.lower())
                | models.Q(service_domain=domain.lower())
            )
        except cls.DoesNotExist:
            return None

    @property
    def uri_domain(self) -> str:
        if self.service_domain:
            return self.service_domain
        return self.domain

    @classmethod
    def available_for_user(cls, user):
        """
        Returns domains that are available for the user to put an identity on
        """
        return cls.objects.filter(
            models.Q(public=True) | models.Q(users__id=user.id),
            local=True,
        ).order_by("-default", "domain")

    def __str__(self):
        return self.domain

    def recursively_blocked(self) -> bool:
        """
        Checks for blocks on all right subsets of this domain, except the very
        last part of the TLD.

        Yes, I know this weirdly lets you block ".co.uk" or whatever, but
        people can do that if they want I guess.
        """
        # Efficient short-circuit
        if self.blocked:
            return True
        # Build domain list
        domain_parts = [self.domain]
        while "." in domain_parts[-1]:
            domain_parts.append(domain_parts[-1].split(".", 1)[1])
        # See if any of those are blocked
        return Domain.objects.filter(domain__in=domain_parts, blocked=True).exists()


def upload_store() -> Storage:
    return storages["takahe"]


def upload_namer(prefix, instance, filename):
    """
    Names uploaded images.

    By default, obscures the original name with a random UUID.
    """
    _, old_extension = os.path.splitext(filename)
    new_filename = secrets.token_urlsafe(20)
    now = timezone.now()
    return f"{prefix}/{now.year}/{now.month}/{now.day}/{new_filename}{old_extension}"


class Identity(models.Model):
    """
    Represents both local and remote Fediverse identities (actors)
    """

    if TYPE_CHECKING:
        domain_id: str
        canonical_id: int | None
        inbound_follows: "models.QuerySet[Follow]"
        hashtag_features: "models.QuerySet[HashtagFeature]"

    class Restriction(models.IntegerChoices):
        none = 0
        limited = 1
        blocked = 2

    ACTOR_TYPES = ["person", "service", "application", "group", "organization"]

    id = models.BigIntegerField(primary_key=True, default=Snowflake.generate_identity)

    # The Actor URI is essentially also a PK - we keep the default numeric
    # one around as well for making nice URLs etc.
    actor_uri = models.CharField(max_length=500, unique=True)

    # state = StateField(IdentityStates)
    state = models.CharField(max_length=100, default="outdated")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    local = models.BooleanField(db_index=True)
    users = models.ManyToManyField(
        "takahe.User",
        related_name="identities",
        blank=True,
    )

    username = models.CharField(max_length=500, blank=True, null=True)
    # Must be a display domain if present
    domain = models.ForeignKey(
        Domain,
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        related_name="identities",
    )

    name = models.CharField(
        max_length=500, blank=True, null=True, verbose_name=_("Display Name")
    )
    summary = models.TextField(blank=True, null=True, verbose_name=_("Bio"))
    manually_approves_followers = models.BooleanField(
        default=False, verbose_name=_("Manually approve new followers")
    )
    discoverable = models.BooleanField(
        default=True,
        verbose_name=_("Include profile, marks and posts in discovery"),
    )
    indexable = models.BooleanField(
        default=True, verbose_name=_("Include posts in search results")
    )

    profile_uri = models.CharField(max_length=500, blank=True, null=True)
    inbox_uri = models.CharField(max_length=500, blank=True, null=True)
    shared_inbox_uri = models.CharField(max_length=500, blank=True, null=True)
    outbox_uri = models.CharField(max_length=500, blank=True, null=True)
    icon_uri = models.CharField(max_length=5000, blank=True, null=True)
    image_uri = models.CharField(max_length=5000, blank=True, null=True)
    followers_uri = models.CharField(max_length=500, blank=True, null=True)
    following_uri = models.CharField(max_length=500, blank=True, null=True)
    featured_collection_uri = models.CharField(max_length=500, blank=True, null=True)
    actor_type = models.CharField(max_length=100, default="person")

    icon = models.ImageField(
        upload_to=partial(upload_namer, "profile_images"),
        blank=True,
        null=True,
        verbose_name=_("Profile picture"),
        storage=upload_store,
    )
    image = models.ImageField(
        upload_to=partial(upload_namer, "background_images"),
        blank=True,
        null=True,
        verbose_name=_("Header picture"),
        storage=upload_store,
    )

    # Should be a list of {"name":..., "value":...} dicts
    metadata = models.JSONField(blank=True, null=True)

    # Should be a list of object URIs (we don't want a full M2M here)
    pinned = models.JSONField(blank=True, null=True)

    # A list of other actor URIs - if this account was moved, should contain
    # the one URI it was moved to.
    aliases = models.JSONField(blank=True, null=True)

    # Set when this row turned out to be another actor under a second URI.
    # Takahe writes it; fixapidentitymirror reads it to move the alias
    # mirror's data onto the identity it names.
    canonical = models.ForeignKey(
        "self",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="alias_identities",
    )

    # Calculated (or fetched) statistics: follower/post counts, etc.
    stats = models.JSONField(blank=True, null=True)

    # Admin-only moderation fields
    sensitive = models.BooleanField(default=False)
    restriction = models.IntegerField(
        choices=Restriction.choices, default=Restriction.none, db_index=True
    )
    admin_notes = models.TextField(null=True, blank=True)

    private_key = models.TextField(null=True, blank=True)
    public_key = models.TextField(null=True, blank=True)
    public_key_id = models.TextField(null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    fetched = models.DateTimeField(null=True, blank=True)
    deleted = models.DateTimeField(null=True, blank=True)

    # objects = IdentityManager()

    ### Model attributes ###

    class Meta:
        # managed = False
        db_table = "users_identity"
        verbose_name_plural = "identities"
        unique_together = [("username", "domain")]
        indexes: list = []  # We need this so Stator can add its own

    class urls(urlman.Urls):
        view = "/@{self.username}@{self.domain_id}/"
        replies = "{view}replies/"
        settings = "{view}settings/"
        action = "{view}action/"
        followers = "{view}followers/"
        following = "{view}following/"
        search = "{view}search/"
        activate = "{view}activate/"
        admin = "/admin/identities/"
        admin_edit = "{admin}{self.pk}/"
        djadmin_edit = "/djadmin/users/identity/{self.id}/change/"

        def get_scheme(self, url):  # pyrefly: ignore[bad-override]
            return "https"

        def get_hostname(self, url):
            return self.instance.domain.uri_domain

    def __str__(self):
        if self.username and self.domain:
            return self.handle
        return self.actor_uri

    def absolute_profile_uri(self):
        """
        Returns a profile URI that is always absolute, for sending out to
        other servers.
        """
        if self.local:
            assert self.domain is not None
            return f"https://{self.domain.uri_domain}/@{self.username}/"
        else:
            return self.profile_uri

    @property
    def handle(self):
        u = self.username or "-invalid-user-"
        d = self.domain_id or self.actor_domain
        return f"{u}@{d}"

    @property
    def uri_domain(self):
        return self.domain.uri_domain if self.domain else self.actor_domain

    @property
    def actor_domain(self):
        return self.actor_uri.split("://")[1].split("/")[0].lower()

    @property
    def url(self):
        return (
            f"/users/{self.username}/"
            if self.local
            else f"/users/@{self.username}@{self.domain_id}/"
        )

    @property
    def safe_summary(self):
        return ContentRenderer(local=True).render_identity_summary(self.summary, self)

    @property
    def safe_metadata(self):
        if not self.metadata:
            return []
        renderer = ContentRenderer(local=True)
        return [
            {
                "name": renderer.render_identity_data(data["name"], self, strip=True),
                "value": renderer.render_identity_data(data["value"], self, strip=True),
            }
            for data in self.metadata
        ]

    @property
    def user_pk(self):
        user = self.users.first()
        return user.pk if user else None

    @staticmethod
    def _check_webfinger_request(request: httpx.Request) -> None:
        # Runs on every redirect hop, not just the first URL
        if not is_valid_url(str(request.url)):
            raise ValueError(f"Refusing to fetch {request.url}")

    @classmethod
    def fetch_webfinger_url(cls, domain: str) -> str:
        """
        Given a domain (hostname), returns the correct webfinger URL to use
        based on probing host-meta.
        """
        host_meta_url = f"https://{domain}/.well-known/host-meta"
        if not is_valid_url(host_meta_url):
            return f"https://{domain}/.well-known/webfinger?resource={{uri}}"
        with httpx.Client(
            timeout=SiteConfig.system.mastodon_timeout,
            headers={"User-Agent": settings.TAKAHE_USER_AGENT},
            event_hooks={"request": [cls._check_webfinger_request]},
        ) as client:
            try:
                response = client.get(
                    host_meta_url,
                    follow_redirects=True,
                    headers={"Accept": "application/xml"},
                )

                # In the case of anything other than a success, we'll still try
                # hitting the webfinger URL on the domain we were given to handle
                # incorrectly setup servers.
                if response.status_code == 200 and response.content.strip():
                    parser = etree.XMLParser(resolve_entities=False, no_network=True)
                    tree = etree.fromstring(response.content, parser=parser)
                    template = tree.xpath(
                        "string(.//*[local-name() = 'Link' and @rel='lrdd' and (not(@type) or @type='application/jrd+json')]/@template)"
                    )
                    if template:
                        return template
            except httpx.RequestError, etree.ParseError, ValueError:
                pass

        return f"https://{domain}/.well-known/webfinger?resource={{uri}}"

    @classmethod
    def parse_webfinger_xrd(cls, content: bytes) -> dict | None:
        """
        Parses an XRD webfinger document into the JRD shape, or returns None
        if it is not one. A server behind a cache that ignores Vary: Accept
        can answer a JSON request with the XML variant of the same resource.
        """
        try:
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            tree = etree.fromstring(content, parser=parser)
        except etree.ParseError:
            return None
        subject = tree.findtext(".//{*}Subject")
        if not subject:
            return None
        return {
            "subject": subject.strip(),
            "links": [dict(link.attrib) for link in tree.findall(".//{*}Link")],
        }

    @classmethod
    def fetch_webfinger(cls, handle: str) -> tuple[str | None, str | None]:
        """
        Given a username@domain handle, returns a tuple of
        (actor uri, canonical handle) or None, None if it does not resolve.
        """
        domain = handle.split("@")[1].lower()
        try:
            webfinger_url = cls.fetch_webfinger_url(domain)
        except ssl.SSLCertVerificationError:
            return None, None

        # Go make a Webfinger request
        resolved_webfinger_url = webfinger_url.format(uri=f"acct:{handle}")
        if not is_valid_url(resolved_webfinger_url):
            return None, None
        with httpx.Client(
            timeout=SiteConfig.system.mastodon_timeout,
            headers={"User-Agent": settings.TAKAHE_USER_AGENT},
            event_hooks={"request": [cls._check_webfinger_request]},
        ) as client:
            try:
                response = client.get(
                    resolved_webfinger_url,
                    follow_redirects=True,
                    headers={"Accept": "application/json"},
                )
                response.raise_for_status()
            except ValueError:
                return None, None
            except (httpx.HTTPError, ssl.SSLCertVerificationError) as ex:
                response = getattr(ex, "response", None)
                if (
                    response
                    and response.status_code < 500
                    and response.status_code not in [400, 401, 403, 404, 406, 410]
                ):
                    raise ValueError(
                        f"Client error fetching webfinger: {response.status_code}",
                        response.content,
                    )
                return None, None

        try:
            data = response.json()
        except ValueError:
            data = cls.parse_webfinger_xrd(response.content)
            if data is None:
                # Some servers return these with a 200 status code!
                if b"not found" in response.content.lower():
                    return None, None
                raise ValueError(
                    "JSON parse error fetching webfinger",
                    response.content,
                )
        try:
            if data["subject"].startswith("acct:"):
                data["subject"] = data["subject"][5:]
            for link in data["links"]:
                if (
                    link.get("type") == "application/activity+json"
                    and link.get("rel") == "self"
                ):
                    return link["href"], data["subject"]
        except KeyError:
            # Server returning wrong payload structure
            pass
        return None, None

    @classmethod
    def confirm_webfinger_handle(
        cls, actor_uri: str, queried: str, subject: str
    ) -> bool | None:
        """
        Whether actor_uri may take the WebFinger subject returned for the
        queried handle: True if confirmed, False if refuted, None if it could
        not be checked. Mirrors takahe's Identity.confirm_webfinger_handle.
        """
        parts = subject.split("@")
        if len(parts) != 2 or not parts[0]:
            return None
        claimed_domain = parts[1].lower()
        if claimed_domain == queried.split("@")[-1].lower():
            return True
        claimed = Domain.get_domain(claimed_domain)
        if claimed and claimed.local:
            return False
        try:
            confirmed_actor, confirmed_subject = cls.fetch_webfinger(subject)
        except ValueError:
            return None
        if confirmed_actor is None:
            return None
        return (
            confirmed_actor == actor_uri
            and (confirmed_subject or "").lower() == subject.lower()
        )

    @classmethod
    def by_username_and_domain(
        cls,
        username: str,
        domain: str | Domain,
        fetch: bool = False,
        local: bool = False,
    ):
        """
        Get an Identity by username and domain.

        When fetch is True, a failed lookup will do a webfinger lookup to attempt to do
        a lookup by actor_uri, creating an Identity record if one does not exist. When
        local is True, lookups will be restricted to local domains.

        If domain is a Domain, domain.local is used instead of passsed local.

        """
        if username.startswith("@"):
            raise ValueError("Username must not start with @")

        domain_instance = None

        if isinstance(domain, Domain):
            domain_instance = domain
            local = domain.local
            domain = domain.domain
        else:
            domain = domain.lower()
        try:
            if local:
                return cls.objects.get(
                    username__iexact=username,
                    domain_id=domain,
                    local=True,
                )
            else:
                # exact, as takahe does: a peer may serve Alice and alice as
                # two actors, and iexact then raises MultipleObjectsReturned
                return cls.objects.get(
                    username=username,
                    domain_id=domain,
                )
        except cls.DoesNotExist:
            if fetch and not local:
                queried = f"{username}@{domain}"
                actor_uri, handle = cls.fetch_webfinger(queried)
                if handle is None or actor_uri is None:
                    return None
                # See if this actually does match an existing actor
                try:
                    return cls.objects.get(actor_uri=actor_uri)
                except cls.DoesNotExist:
                    pass
                # OK, make one
                if cls.confirm_webfinger_handle(actor_uri, queried, handle):
                    username, claimed_domain = handle.split("@")
                    if claimed_domain.lower() != domain:
                        domain_instance = Domain.get_remote_domain(claimed_domain)
                if not domain_instance:
                    domain_instance = Domain.get_remote_domain(domain)
                return cls.objects.create(
                    actor_uri=actor_uri,
                    username=username,
                    domain_id=domain_instance,
                    local=False,
                )
            return None

    def generate_keypair(self):
        if not self.local:
            raise ValueError("Cannot generate keypair for remote user")
        self.private_key, self.public_key = RsaKeys.generate_keypair()
        self.public_key_id = self.actor_uri + "#main-key"
        self.save()

    def ensure_uris(self):
        """
        Ensures that local identities have all the URIs populated on their fields
        (this lets us add new ones easily)
        """
        if self.local:
            self.inbox_uri = self.actor_uri + "inbox/"
            self.outbox_uri = self.actor_uri + "outbox/"
            self.featured_collection_uri = self.actor_uri + "collections/featured/"
            self.followers_uri = self.actor_uri + "followers/"
            self.following_uri = self.actor_uri + "following/"
            assert self.domain is not None
            self.shared_inbox_uri = f"https://{self.domain.uri_domain}/inbox/"
            self.save()

    def get_remote_targets(self):
        """
        Returns an iterable with Identities of followers that have unique
        shared_inbox among each other to be used as target.
        """
        if not self.local:
            return []
        remote_follower_ids = Follow.objects.filter(
            target=self,
            target__local=False,
            state__in=["unrequested", "pending_approval", "accepting", "accepted"],
        ).values_list("source", flat=True)
        deduped_targets = set()
        shared_inboxes = set()
        for target in Identity.objects.filter(pk__in=remote_follower_ids):
            if not target.shared_inbox_uri:
                deduped_targets.add(target)
            elif target.shared_inbox_uri not in shared_inboxes:
                shared_inboxes.add(target.shared_inbox_uri)
                deduped_targets.add(target)
        return deduped_targets

    def fanout(self, type: str, **kwargs):
        for target in self.get_remote_targets():
            FanOut.objects.create(
                identity=target, subject_identity=self, type=type, **kwargs
            )

    def local_icon_url(self):
        if self.local:
            return (
                self.icon.url
                if self.icon
                else self.icon_uri
                or (settings.SITE_INFO["site_url"] + SiteConfig.system.user_icon)
            )
        else:
            return f"/proxy/identity_icon/{self.pk}/"

    def local_image_url(self) -> str | None:
        """
        Returns a background image for us, returning None if there isn't one
        """
        if self.image:
            return AutoAbsoluteUrl(self.image.url).absolute
        elif self.image_uri:
            return ProxyAbsoluteUrl(
                f"/proxy/identity_image/{self.pk}/",
                remote_url=self.image_uri,
            ).absolute
        return None

    def to_mastodon_json(self, source=False):
        missing = StaticAbsoluteUrl("img/missing.png").absolute
        header_image = self.local_image_url() or missing
        # local_icon_url is also a template src, so it stays a path there
        # and is resolved here: an avatar in the api has to be absolute
        icon = self.local_icon_url()
        icon_image = AutoAbsoluteUrl(icon).absolute if icon else missing
        metadata_value_text = (
            " ".join([m["value"] for m in self.metadata]) if self.metadata else ""
        )
        emojis = Emoji.emojis_from_content(
            f"{self.name} {self.summary} {metadata_value_text}", self.domain
        )
        renderer = ContentRenderer(local=False)
        result = {
            "id": str(self.pk),
            "username": self.username or "",
            "acct": self.username if source else self.handle,
            "url": self.absolute_profile_uri() or "",
            "display_name": self.name or "",
            "note": self.summary or "",
            "avatar": icon_image,
            "avatar_static": icon_image,
            "header": header_image,
            "header_static": header_image,
            "locked": bool(self.manually_approves_followers),
            "fields": (
                [
                    {
                        "name": m["name"],
                        "value": renderer.render_identity_data(m["value"], self),
                        "verified_at": None,
                    }
                    for m in self.metadata
                ]
                if self.metadata
                else []
            ),
            "emojis": [emoji.to_mastodon_json() for emoji in emojis],
            "bot": self.actor_type.lower() in ["service", "application"],
            "group": self.actor_type.lower() == "group",
            "discoverable": self.discoverable,
            "indexable": self.indexable,
            "suspended": self.restriction == Identity.Restriction.blocked,
            "limited": self.restriction == Identity.Restriction.limited,
            "created_at": format_ld_date(
                self.created.replace(hour=0, minute=0, second=0, microsecond=0)
            ),
        }
        return result

    def to_mastodon_mention_json(self):
        return {
            "id": str(self.pk),
            "username": self.username or "",
            "url": self.absolute_profile_uri() or "",
            "acct": self.handle or "",
        }


class Follow(models.Model):
    """
    When one user (the source) follows other (the target)
    """

    id = models.BigIntegerField(primary_key=True, default=Snowflake.generate_follow)

    source = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="outbound_follows",
    )
    target = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="inbound_follows",
    )

    boosts = models.BooleanField(
        default=True, help_text="Also follow boosts from this user"
    )
    notify = models.BooleanField(
        default=False, help_text="Notify about posts from this user"
    )

    uri = models.CharField(blank=True, null=True, max_length=500)
    note = models.TextField(blank=True, null=True)

    # state = StateField(FollowStates)
    state = models.CharField(max_length=100, default="unrequested")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        # managed = False
        db_table = "users_follow"
        unique_together = [("source", "target")]
        indexes: list = []  # We need this so Stator can add its own

    def __str__(self):
        return f"#{self.id}: {self.source} → {self.target}"


class PostQuerySet(models.QuerySet):
    def not_hidden(self):
        query = self.exclude(state__in=["deleted", "deleted_fanned_out"])
        return query

    def public(self, include_replies: bool = False):
        query = self.filter(
            visibility__in=[
                Post.Visibilities.public,
                Post.Visibilities.local_only,
            ],
        )
        if not include_replies:
            return query.filter(in_reply_to__isnull=True)
        return query

    def local_public(self, include_replies: bool = False):
        query = self.filter(
            visibility__in=[
                Post.Visibilities.public,
                Post.Visibilities.local_only,
            ],
            local=True,
        )
        if not include_replies:
            return query.filter(in_reply_to__isnull=True)
        return query

    def unlisted(self, include_replies: bool = False):
        query = self.filter(
            visibility__in=[
                Post.Visibilities.public,
                Post.Visibilities.local_only,
                Post.Visibilities.unlisted,
            ],
        )
        if not include_replies:
            return query.filter(in_reply_to__isnull=True)
        return query

    def not_restricted(self, include_limited: bool = False):
        if include_limited:
            return self.exclude(author__restriction=Identity.Restriction.blocked)
        else:
            return self.filter(author__restriction=Identity.Restriction.none)

    def not_blocked_by(self, identity: Identity | None, include_muted: bool = False):
        if identity is None:
            return self
        params = {
            "source_id": identity.pk,
            "state__in": ["new", "sent", "awaiting_expiry"],
        }
        if include_muted:
            params["mute"] = False
        rejecting_ids = list(
            Block.objects.filter(**params).values_list("target", flat=True)
        ) + list(
            Block.objects.filter(
                target_id=identity.pk,
                mute=False,
                state__in=["new", "sent", "awaiting_expiry"],
            ).values_list("source", flat=True)
        )
        return self.exclude(author_id__in=rejecting_ids)

    def visible_to(
        self,
        identity: Identity | None,
        include_replies: bool = False,
        include_muted: bool = False,
        include_limited: bool = False,
    ):
        query = self.not_restricted(include_limited=include_limited)
        if identity is None:
            return query.unlisted(include_replies=include_replies)
        query = query.filter(
            models.Q(
                visibility__in=[
                    Post.Visibilities.public,
                    Post.Visibilities.local_only,
                    Post.Visibilities.unlisted,
                ]
            )
            | models.Q(
                visibility=Post.Visibilities.followers,
                author__inbound_follows__source=identity,
                author__inbound_follows__state__in=["accepting", "accepted"],
            )
            | models.Q(
                mentions=identity,
            )
            | models.Q(author=identity)
        ).distinct()
        if not include_replies:
            query = query.filter(in_reply_to__isnull=True)
        if identity:
            query = query.not_blocked_by(identity, include_muted=include_muted)
        return query


class PostManager(models.Manager):
    def get_queryset(self) -> "PostQuerySet":
        return PostQuerySet(self.model, using=self._db)

    def not_hidden(self):
        return self.get_queryset().not_hidden()

    def public(self, include_replies: bool = False):
        return self.get_queryset().public(include_replies=include_replies)

    def local_public(self, include_replies: bool = False):
        return self.get_queryset().local_public(include_replies=include_replies)

    def unlisted(self, include_replies: bool = False):
        return self.get_queryset().unlisted(include_replies=include_replies)

    # def tagged_with(self, hashtag: str | Hashtag):
    #     return self.get_queryset().tagged_with(hashtag=hashtag)


class PreviewCard(models.Model):
    """Read-only NeoDB mirror of Takahē's status preview-card metadata."""

    class CardTypes(models.TextChoices):
        link = "link", "Link"
        photo = "photo", "Photo"
        video = "video", "Video"
        rich = "rich", "Rich"

    state = models.CharField(max_length=100, default="needs_fetch")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)
    url = models.CharField(max_length=2048, unique=True, db_index=True)
    title = models.TextField(blank=True, default="")
    description = models.TextField(blank=True, default="")
    card_type = models.CharField(
        max_length=10,
        choices=CardTypes.choices,
        default=CardTypes.link,
    )
    author_name = models.CharField(max_length=500, blank=True, default="")
    author_url = models.CharField(max_length=2048, blank=True, default="")
    provider_name = models.CharField(max_length=500, blank=True, default="")
    provider_url = models.CharField(max_length=2048, blank=True, default="")
    embed_html = models.TextField(blank=True, default="")
    image_url = models.CharField(max_length=2048, blank=True, default="")
    image_width = models.IntegerField(null=True, blank=True)
    image_height = models.IntegerField(null=True, blank=True)
    blurhash = models.TextField(null=True, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    last_referenced_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "activities_previewcard"

    @property
    def image_proxy_url(self):
        if not self.image_url:
            return None
        return ProxyAbsoluteUrl(
            f"/proxy/preview_card/{self.pk}/",
            remote_url=self.image_url,
        )

    def to_mastodon_json(self) -> dict:
        image_proxy_url = self.image_proxy_url
        return {
            "url": self.url,
            "title": self.title,
            "description": self.description,
            "type": self.card_type,
            "author_name": self.author_name,
            "author_url": self.author_url,
            "provider_name": self.provider_name,
            "provider_url": self.provider_url,
            "html": self.embed_html,
            "width": self.image_width or 0,
            "height": self.image_height or 0,
            "image": image_proxy_url.absolute if image_proxy_url else None,
            "embed_url": "",
            "blurhash": self.blurhash,
        }


class Post(models.Model):
    """
    A post (status, toot) that is either local or remote.
    """

    liked_by_current_user = None
    boosted_by_current_user = None
    # whether the viewer pinned it, when a list loaded it for all its posts
    pinned_by_current_user: bool | None = None
    # the catalog place that the location of a plain Note of a peer names,
    # when a list resolved it for all its posts (journal prefetch)
    note_place: Any = None
    # going and maybe counts, and the viewer's answer, of an Event post
    rsvp_summary: dict[str, Any] | None = None
    # replies loaded with the post for a nested thread view
    thread_replies: "list[Post] | None" = None
    thread_reply_count: int | None = None

    if TYPE_CHECKING:
        author_id: int
        application_id: int | None
        preview_card_id: int | None
        conversation_id: int | None
        interactions: "models.QuerySet[PostInteraction]"
        attachments: "models.QuerySet[PostAttachment]"

    class Visibilities(models.IntegerChoices):
        public = 0
        local_only = 4
        unlisted = 1
        followers = 2
        mentioned = 3

    class Types(models.TextChoices):
        article = "Article"
        audio = "Audio"
        event = "Event"
        image = "Image"
        note = "Note"
        page = "Page"
        question = "Question"
        video = "Video"

    CONVERTED_TYPES: ClassVar[frozenset[str]] = frozenset(
        {
            Types.page,
            Types.image,
            Types.audio,
            Types.video,
            Types.event,
        }
    )

    id = models.BigIntegerField(primary_key=True, default=Snowflake.generate_post)

    # The author (attributedTo) of the post
    author = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="posts",
    )

    # The application used to create this post (if created via API)
    application = models.ForeignKey(
        "takahe.Application",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="posts",
    )

    preview_card = models.ForeignKey(
        "takahe.PreviewCard",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="posts",
    )

    # The state the post is in
    # state = StateField(PostStates)
    state = models.CharField(max_length=100, default="new")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    # If it is our post or not
    local = models.BooleanField()

    # The canonical object ID
    object_uri = models.CharField(max_length=2048, blank=True, null=True, unique=True)

    # Who should be able to see this Post
    visibility = models.IntegerField(
        choices=Visibilities.choices,
        default=Visibilities.public,
    )

    # The main (HTML) content
    content = models.TextField()

    # The language of the content
    language = models.CharField(default="", blank=True)

    type = models.CharField(
        max_length=20,
        choices=Types.choices,
        default=Types.note,
    )
    type_data = models.JSONField(
        blank=True,
        null=True,  # , encoder=PostTypeDataEncoder, decoder=PostTypeDataDecoder
    )

    # If the contents of the post are sensitive, and the summary (content
    # warning) to show if it is
    sensitive = models.BooleanField(default=False)
    summary = models.TextField(blank=True, null=True)

    # The public, web URL of this Post on the original server
    url = models.CharField(max_length=2048, blank=True, null=True)

    # The Post it is replying to as an AP ID URI
    # (as otherwise we'd have to pull entire threads to use IDs)
    in_reply_to = models.CharField(max_length=500, blank=True, null=True, db_index=True)

    # The Post this quotes, as an AP URI (FEP-044f)
    quote_url = models.CharField(max_length=2048, blank=True, null=True, db_index=True)

    # The conversation this post belongs to (only for direct messages)
    conversation = models.ForeignKey(
        "takahe.Conversation",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="posts",
    )

    # The identities the post is directly to (who can see it if not public)
    to = models.ManyToManyField(
        "takahe.Identity",
        related_name="posts_to",
        blank=True,
    )

    # The identities mentioned in the post
    mentions = models.ManyToManyField(
        "takahe.Identity",
        related_name="posts_mentioning",
        blank=True,
    )

    # Hashtags in the post
    hashtags = models.JSONField(blank=True, null=True)

    emojis = models.ManyToManyField(
        "takahe.Emoji",
        related_name="posts_using_emoji",
        blank=True,
    )

    # Like/Boost/etc counts
    stats = models.JSONField(blank=True, null=True)

    # When the post was originally created (as opposed to when we received it)
    published = models.DateTimeField(default=timezone.now)

    # If the post has been edited after initial publication
    edited = models.DateTimeField(blank=True, null=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    objects: ClassVar[PostManager] = PostManager()

    class Meta:
        # managed = False
        db_table = "activities_post"

    class urls(urlman.Urls):
        view = "{self.author.urls.view}posts/{self.id}/"
        object_uri = "{self.author.actor_uri}posts/{self.id}/"
        action_like = "{view}like/"
        action_unlike = "{view}unlike/"
        action_boost = "{view}boost/"
        action_unboost = "{view}unboost/"
        action_bookmark = "{view}bookmark/"
        action_unbookmark = "{view}unbookmark/"
        action_delete = "{view}delete/"
        action_edit = "{view}edit/"
        action_report = "{view}report/"
        action_reply = "/compose/?reply_to={self.id}"
        admin_edit = "/djadmin/activities/post/{self.id}/change/"

        def get_scheme(self, url):  # pyrefly: ignore[bad-override]
            return "https"

        def get_hostname(self, url):
            return self.instance.author.domain.uri_domain

    def __str__(self):
        return f"{self.author} #{self.id}"

    def get_absolute_url(self):
        return self.urls.view

    def absolute_object_uri(self):
        """
        Returns an object URI that is always absolute, for sending out to
        other servers.
        """
        if self.local:
            profile_uri = self.author.absolute_profile_uri()
            assert profile_uri is not None
            return profile_uri + f"posts/{self.id}/"
        else:
            return self.object_uri

    def in_reply_to_post(self) -> Optional["Post"]:
        """
        Returns the actual Post object we're replying to, if we can find it
        """
        if self.in_reply_to is None:
            return None
        return (
            Post.objects.filter(object_uri=self.in_reply_to)
            .select_related("author")
            .first()
        )

    @cached_property
    def in_reply_to_post_(self):
        return self.in_reply_to_post()

    def quoted_post(self) -> Optional["Post"]:
        """
        Returns the actual Post object we're quoting, if we can find it
        """
        if self.quote_url is None:
            return None
        return (
            Post.objects.filter(object_uri=self.quote_url)
            .select_related("author")
            .first()
        )

    @cached_property
    def quoted_post_(self):
        return self.quoted_post()

    def reply_prepend(self, exclude_handle: Identity | None = None) -> str:
        # an event mentions the people invited to it, whom a reply leaves out
        m = set(
            [self.author]
            + ([] if self.type == self.Types.event else list(self.mentions.all()))
        )
        if exclude_handle:
            m.discard(exclude_handle)
        return "".join(["@" + i.handle + " " for i in m])

    def add_to_timeline(self, owner: Identity):
        """
        Creates a TimelineEvent for this post on owner's timeline
        """
        return TimelineEvent.objects.update_or_create(
            identity=owner,
            type=TimelineEvent.Types.post,
            subject_post=self,
            subject_identity=self.author,
            defaults={
                "published": self.published,
            },
        )[0]

    @cached_property
    def piece(self):
        from journal.models import Piece
        from journal.models.common import pick_post_piece

        return pick_post_piece(list(Piece.objects.filter(posts=self.pk)))

    @cached_property
    def item(self):
        from journal.models import ShelfLogEntry

        p = self.piece
        if p:
            return p.item if hasattr(p, "item") else None
        log = ShelfLogEntry.objects.filter(shelflogentrypost__post_id=self.pk).first()
        return log.item if log else None

    @classmethod
    def create_local(
        cls,
        author: Identity,
        content: str,
        raw_prepend_content: str,
        raw_append_content: str,
        summary: str | None = None,
        sensitive: bool = False,
        visibility: int = Visibilities.public,
        reply_to: Optional["Post"] = None,
        quote_url: str | None = None,
        attachments: list | None = None,
        type_data: dict | None = None,
        published: datetime.datetime | None = None,
        edited: datetime.datetime | None = None,
        language: str = "",
        application_id=None,
        post_type: str = "Note",
        mentions: Iterable[Identity] | None = None,
        content_is_html: bool = False,
        extra_mentions: Iterable[Identity] | None = None,
    ) -> "Post":
        """``extra_mentions`` are mentioned besides those in the content, as
        the invitees of an event; ``mentions`` replaces both."""
        with transaction.atomic():
            if mentions is not None:
                # Exactly the chosen recipients: an @handle typed in a message
                # must not widen who receives it
                mentioned = {m for m in mentions if m.pk != author.pk}
            else:
                mentioned = cls.mentions_from_content(content, author)
                mentioned |= {m for m in extra_mentions or [] if m.pk != author.pk}
                if reply_to:
                    mentioned.add(reply_to.author)
            # Maintain local-only for replies
            if reply_to and reply_to.visibility == reply_to.Visibilities.local_only:
                visibility = reply_to.Visibilities.local_only
            # Find emoji in this post
            emojis = Emoji.emojis_from_content(content, None)
            # Strip all unwanted HTML and apply linebreaks filter to plain text,
            # grabbing hashtags on the way
            parser = FediverseHtmlParser(
                content if content_is_html else linebreaks_filter(content),
                find_hashtags=True,
            )
            content = (
                parser.html.replace("<p>", "<p>" + raw_prepend_content, 1)
                + raw_append_content
            )
            hashtags = (
                sorted([tag[: Hashtag.MAXIMUM_LENGTH] for tag in parser.hashtags])
                or None
            )
            post_obj: dict[str, object] = {
                "author": author,
                "content": content,
                "summary": summary or None,
                "sensitive": sensitive,
                "local": True,
                "visibility": visibility,
                "hashtags": hashtags,
                "in_reply_to": reply_to.object_uri if reply_to else None,
                "quote_url": quote_url,
                "language": language,
                "type": post_type,
            }
            if application_id:
                post_obj["application_id"] = application_id
            if edited:
                post_obj["edited"] = edited
            if published:
                _delta = timezone.now() - published
                if _delta > datetime.timedelta(0):
                    post_obj["published"] = published
                    if _delta > datetime.timedelta(
                        days=SiteConfig.system.fanout_limit_days
                    ):
                        # 19 random bits per millisecond: a backdated id can
                        # clash with one generated earlier for the same
                        # moment, so pick again instead of failing the insert
                        post_id = Snowflake.generate_post_at(published.timestamp())
                        while cls.objects.filter(pk=post_id).exists():
                            post_id = Snowflake.generate_post_at(published.timestamp())
                        post_obj["id"] = post_id
                        post_obj["state"] = "fanned_out"  # add post quietly if it's old
            with transaction.atomic(using="takahe"):
                # Make the Post object
                post = cls.objects.create(**post_obj)
                post.mentions.set(mentioned)
                post.emojis.set(emojis)
                post.object_uri = post.urls.object_uri
                post.url = post.absolute_object_uri()
                if attachments:
                    post.attachments.set(attachments)
                # if question: # FIXME
                #     post.type = question["type"]
                #     post.type_data = PostTypeData(__root__=question).__root__
                if type_data:
                    post.type_data = type_data
                post.save()
                # Assign to conversation if this is a direct message
                if visibility == cls.Visibilities.mentioned:
                    Conversation.update_for_post(post)
            # Recalculate parent stats for replies
            if reply_to:
                reply_to.calculate_stats()
            if post.state == "fanned_out":
                # add post to auther's timeline directly if it's old
                post.add_to_timeline(author)
        return post

    def edit_local(
        self,
        content: str,
        raw_prepend_content: str,
        raw_append_content: str,
        summary: str | None = None,
        sensitive: bool | None = None,
        attachments: list | None = None,
        attachment_attributes: list | None = None,
        type_data: dict | None = None,
        published: datetime.datetime | None = None,
        edited: datetime.datetime | None = None,
        language: str | None = None,
        post_type: str | None = None,
        content_is_html: bool = False,
        extra_mentions: Iterable[Identity] | None = None,
    ):
        with transaction.atomic(using="takahe"):
            # a narrowing committed since this post was loaded must survive
            self.refresh_from_db(
                fields=[
                    "visibility",
                    "state",
                    "state_changed",
                    "state_next_attempt",
                    "state_locked_until",
                ],
                from_queryset=Post.objects.select_for_update(),
            )
            # Strip all HTML and apply linebreaks filter to plain text
            parser = FediverseHtmlParser(
                content if content_is_html else linebreaks_filter(content),
                find_hashtags=True,
            )
            self.content = (
                parser.html.replace("<p>", "<p>" + raw_prepend_content, 1)
                + raw_append_content
            )
            self.hashtags = (
                sorted([tag[: Hashtag.MAXIMUM_LENGTH] for tag in parser.hashtags])
                or None
            )
            self.summary = summary or None
            self.sensitive = bool(sensitive)
            self.edited = edited or timezone.now()
            # A direct post's audience is fixed once sent: its recipients may
            # not appear in the text, and the edit must still reach them
            if self.visibility != self.Visibilities.mentioned:
                mentioned = self.mentions_from_content(content, self.author)
                mentioned |= {m for m in extra_mentions or [] if m.pk != self.author_id}
                # create_local names the parent's author on every reply
                reply_to = self.in_reply_to_post()
                if reply_to:
                    mentioned.add(reply_to.author)
                before = set(self.mentions.values_list("pk", flat=True))
                self.mentions.set(mentioned)
                after = {m.pk for m in mentioned}
                if (post_type or self.type) == self.Types.event and before != after:
                    # takahe takes the event from those no longer invited and
                    # sends it to peers newly invited
                    InboxMessage.create_internal(
                        {
                            "type": "EventInvitees",
                            "object": self.pk,
                            "removed": sorted(before - after),
                            "added": sorted(after - before),
                        }
                    )
            self.emojis.set(Emoji.emojis_from_content(content, None))
            if attachments is not None:
                self.attachments.set(attachments or [])  # type: ignore
            if language is not None:
                self.language = language
            if type_data:
                self.type_data = type_data
            if post_type is not None:
                self.type = post_type
            self.save()

            for attrs in attachment_attributes or []:
                attachment = next(
                    (a for a in attachments or [] if str(a.id) == attrs.id), None
                )
                if attachment is None:
                    continue
                attachment.name = attrs.description
                attachment.save()

            # the pending retraction must still send its Delete
            if self.state == "made_private":
                return
            self.state = "edited"
            self.state_changed = timezone.now()
            self.state_next_attempt = None
            self.state_locked_until = None
            self.save()

    @classmethod
    def mentions_from_content(cls, content, author) -> set[Identity]:
        mention_hits = FediverseHtmlParser(content, find_mentions=True).mentions
        mentions = set()
        for handle in mention_hits:
            handle = handle.lower()
            if "@" in handle:
                username, domain = handle.split("@", 1)
                local = False
            else:
                username = handle
                domain = author.domain_id
                local = author.local
            identity = Identity.by_username_and_domain(
                username=username, domain=domain, fetch=True, local=local
            )
            if (
                identity is not None
                and not identity.deleted
                and not Block.maybe_get(
                    source=identity, target=author, require_active=True
                )
            ):
                mentions.add(identity)
        return mentions

    def calculate_stats(self, save=True):
        """
        Recalculates our stats dict
        """
        self.stats = {
            "likes": self.interactions.filter(
                type=PostInteraction.Types.like,
                state__in=["new", "fanned_out"],
            ).count(),
            "boosts": self.interactions.filter(
                type=PostInteraction.Types.boost,
                state__in=["new", "fanned_out"],
            ).count(),
            # only count replies visible to post's author
            "replies": Post.objects.filter(  # pyrefly: ignore[missing-attribute]
                in_reply_to=self.object_uri
            )
            .visible_to(self.author, True)
            .exclude(state__in=["deleted", "deleted_fanned_out"])
            .count(),
        }
        if save:
            # a copy loaded before a concurrent narrowing must not undo it
            self.save(update_fields=["stats", "updated"])

    def calculate_type_data(self, save=True):
        """
        Recalculate type_data (used mostly for poll votes)
        """

        if self.local and self.type == "Question":
            assert self.type_data is not None
            self.type_data["voter_count"] = (
                self.interactions.filter(
                    type=PostInteraction.Types.vote,
                )
                .values("identity")
                .distinct()
                .count()
            )

            for option in self.type_data["options"]:
                option["votes"] = self.interactions.filter(
                    type=PostInteraction.Types.vote,
                    # votes store the first 50 characters of the option
                    value=option["name"][:50],
                ).count()
        if save:
            self.save(update_fields=["type_data", "updated"])

    @cached_property
    def converted_preview_card(self):
        if self.type not in self.CONVERTED_TYPES or not self.preview_card_id:
            return None
        try:
            card = self.preview_card
        except PreviewCard.DoesNotExist:
            return None
        assert card is not None
        return card if card.state == "fetched" else None

    @property
    def article_cover_url(self) -> str | None:
        """Lead image URL for a federated Article, if the AS object carries one.

        The AS ``image`` may be a bare URL string, an Image/Link object (with
        ``url`` or a top-level ``href``, either of which can itself be a Link),
        or a list of either; normalize to a single http(s) URL for the reading
        view. Returns None for non-Article posts or when no usable image is
        present.
        """
        if self.type != self.Types.article:
            return None
        if not isinstance(self.type_data, dict):
            return None
        obj = self.type_data.get("object")
        if not isinstance(obj, dict):
            return None
        image = obj.get("image")
        if isinstance(image, list):
            image = image[0] if image else None
        if isinstance(image, dict):
            url = image.get("url") or image.get("href")
            if isinstance(url, dict):
                url = url.get("href")
        elif isinstance(image, str):
            url = image
        else:
            url = None
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
        return None

    @cached_property
    def converted_details(self) -> dict[str, Any] | None:
        """Event time and place, Video duration, or Page link and community.

        Read from the AS object kept in type_data for the web UI only. Remote
        values arrive as strings, objects or lists, so each one is normalized
        before use and anything unexpected is dropped.
        """
        if self.type not in self.CONVERTED_TYPES or not isinstance(
            self.type_data, dict
        ):
            return None
        obj = self.type_data.get("object")
        if not isinstance(obj, dict):
            return None
        details: dict[str, Any] = {}
        if self.type == self.Types.event:
            details.update(_event_details(obj))
        elif self.type == self.Types.video:
            duration = _as_duration(_as_first(obj.get("duration")))
            if duration:
                h, rest = divmod(duration, 3600)
                m, s = divmod(rest, 60)
                details["duration"] = duration
                details["duration_text"] = f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"
            channel_url = _as_http_url(obj.get("audience"))
            if channel_url and channel_url != _AS_PUBLIC:
                details["channel_url"] = channel_url
        elif self.type == self.Types.page:
            own_hosts = {_url_host(self.url), _url_host(self.object_uri)} - {None}
            attachments = obj.get("attachment")
            if not isinstance(attachments, list):
                attachments = [attachments]
            for a in attachments:
                if not isinstance(a, dict) or a.get("type") != "Link":
                    continue
                href = _as_http_url(a.get("href"))
                host = _url_host(href)
                if host and host not in own_hosts:
                    details["link_url"] = href
                    details["link_host"] = host
                    break
            community_url = _as_http_url(obj.get("audience"))
            community_host = _url_host(community_url)
            if community_url and community_host and community_url != _AS_PUBLIC:
                name = urlparse(community_url).path.strip("/")
                if name:
                    details["community"] = f"{name}@{community_host}"
                    details["community_url"] = community_url
        return details or None

    @property
    def event_name(self) -> str:
        """The name of the event of an Event post, as plain text."""
        if self.type != self.Types.event or not isinstance(self.type_data, dict):
            return ""
        obj = self.type_data.get("object")
        return _as_text(obj.get("name"))[:500] if isinstance(obj, dict) else ""

    @property
    def note_locations(self) -> list[dict[str, str]]:
        """The locations of a plain Note of a peer, as takahe keeps them: of
        each, its type, id, url and name, as plain text and http URLs."""
        if (
            self.local
            or self.type != self.Types.note
            or not isinstance(self.type_data, dict)
        ):
            return []
        locations = self.type_data.get("location")
        if not isinstance(locations, list):
            return []
        return [loc for loc in locations if isinstance(loc, dict)]

    @property
    def note_location_name(self) -> str:
        """The name of the first named location of a plain Note of a peer."""
        for loc in self.note_locations:
            name = loc.get("name")
            if isinstance(name, str) and name:
                return name
        return ""

    @property
    def converted_text(self) -> str:
        """The plain text of a converted object, such as the description of
        an Event, without what the post content adds around it."""
        if self.type not in self.CONVERTED_TYPES or not isinstance(
            self.type_data, dict
        ):
            return ""
        obj = self.type_data.get("object")
        return _as_text(obj.get("content")) if isinstance(obj, dict) else ""

    @cached_property
    def local_community(self) -> "Identity | None":
        """
        The group known here at the community address of a Page, so its
        card can link to the group's page on this site. A list of posts
        sets it for all of them at once, through prefetch_pieces_for_posts.
        """
        details = self.converted_details
        url = details.get("community_url") if details else None
        if not url:
            return None
        return Identity.objects.filter(actor_uri=url, actor_type="group").first()

    @property
    def article_hashtags(self) -> list[tuple[str, str | None]]:
        """Hashtag names of a federated Article, each with its http(s) href."""
        if self.type != self.Types.article or not isinstance(self.type_data, dict):
            return []
        obj = self.type_data.get("object")
        tags = obj.get("tag") if isinstance(obj, dict) else None
        if not isinstance(tags, list):
            tags = [tags]
        return [
            (name, _as_http_url(t.get("href")))
            for t in tags
            if isinstance(t, dict)
            and t.get("type") == "Hashtag"
            and (name := _as_text(t.get("name")))
        ]

    _neodb_url_regex = re.compile(r'href="(https?://[^/"]+)/~neodb~(/[^"]+)"')

    @classmethod
    def _rewrite_neodb_urls(cls, content: str) -> str:
        """Rewrite ~neodb~ placeholder URLs to local search URLs for display."""
        # mark_safe: input is render_post output (already sanitized), and the
        # inserted href is quoted, so the rewrite introduces no unsafe markup.
        site_url = settings.SITE_INFO["site_url"].rstrip("/")
        return mark_safe(
            cls._neodb_url_regex.sub(
                lambda m: (
                    'href="'
                    + site_url
                    + "/search?r=1&q="
                    + quote(m.group(1) + m.group(2), safe="")
                    + '"'
                ),
                content,
            )
        )

    @property
    def safe_content_local(self):
        return self._rewrite_neodb_urls(
            ContentRenderer(local=True).render_post(self.content, self)
        )

    @cached_property
    def content_plain_text(self):
        return FediverseHtmlParser(self.content).plain_text

    @cached_property
    def thread_title(self) -> str:
        """
        Title for a thread list: the object's own name, else the first
        line of the text without the mentions that address it.
        """
        obj = self.type_data.get("object") if isinstance(self.type_data, dict) else None
        name = obj.get("name") if isinstance(obj, dict) else None
        if isinstance(name, str) and name.strip():
            return Truncator(name.strip()).chars(200)
        if self.summary:
            return Truncator(self.summary).chars(200)
        for line in self.content_plain_text.splitlines():
            line = _LEADING_MENTIONS.sub("", line).strip()
            if line:
                return Truncator(line).chars(120)
        return ""

    def _safe_content_note(self, *, local: bool = True):
        return ContentRenderer(local=local).render_post(self.content, self)

    def safe_content_remote(self):
        """
        Returns the content formatted for remote consumption
        """
        return self._safe_content_note(local=False)

    @property
    def stats_with_defaults(self):
        """
        Returns the stats dict with counts of likes/etc. in it
        """
        return {
            "likes": self.stats.get("likes", 0) if self.stats else 0,
            "boosts": self.stats.get("boosts", 0) if self.stats else 0,
            "replies": self.stats.get("replies", 0) if self.stats else 0,
        }

    def to_schema_org(self) -> dict[str, Any]:
        """Generate Schema.org structured data for the single post page."""
        item = self.item
        piece = self.piece
        rating_grade = getattr(piece, "rating_grade", None)
        if item and rating_grade:
            data: dict[str, Any] = {
                "@context": "https://schema.org",
                "@type": "Review",
                "itemReviewed": item.to_schema_org(),
                "reviewRating": {
                    "@type": "Rating",
                    "ratingValue": rating_grade,
                    "worstRating": 1,
                    "bestRating": 10,
                },
            }
            # the post content wraps the user's words in generated text
            # (action line, rating emojis), so prefer the piece's own text
            body = (
                getattr(piece, "comment_text", None)
                or getattr(piece, "text", None)
                or self.content_plain_text
            )
            if body:
                data["reviewBody"] = body
        elif self.type == self.Types.event:
            data = self._event_schema_org()
        else:
            data = {
                "@context": "https://schema.org",
                "@type": (
                    "Article"
                    if self.type == self.Types.article
                    else "SocialMediaPosting"
                ),
            }
            if self.content:
                data["articleBody"] = self.content_plain_text
            if item:
                data["about"] = item.to_schema_org()
        card = self.converted_preview_card
        headline = None
        if card and card.title:
            headline = card.title
        elif self.type == self.Types.article and isinstance(self.type_data, dict):
            obj = self.type_data.get("object")
            if isinstance(obj, dict) and isinstance(obj.get("name"), str):
                headline = obj["name"]
        elif self.summary:
            headline = self.summary
        if headline:
            data["headline"] = headline
        data["url"] = self.absolute_object_uri()
        data["datePublished"] = self.published.isoformat()
        data["dateModified"] = (self.edited or self.published).isoformat()
        if self.language:
            data["inLanguage"] = self.language
        data["author"] = {
            "@type": "Person",
            "name": self.author.name or self.author.username,
            "url": self.author.absolute_profile_uri(),
        }
        image = None
        if card and card.image_url:
            proxy_url = card.image_proxy_url
            image = proxy_url.absolute if proxy_url else None
        elif item and item.has_cover():
            image = item.cover_image_url
        elif self.article_cover_url:
            image = self.article_cover_url
        if image:
            data["image"] = image
        replies = self.stats.get("replies", 0) if self.stats else 0
        if replies:
            data["commentCount"] = replies
        return data

    def _event_schema_org(self) -> dict[str, Any]:
        """A schema.org Event from the AS Event of the post."""
        obj = self.type_data.get("object") if isinstance(self.type_data, dict) else None
        obj = obj if isinstance(obj, dict) else {}
        data: dict[str, Any] = {"@context": "https://schema.org", "@type": "Event"}
        name = _as_text(obj.get("name"))
        if name:
            data["name"] = name
        if self.content:
            data["description"] = self.content_plain_text
        details = self.converted_details or {}
        if details.get("start"):
            data["startDate"] = details["start"].isoformat()
        if details.get("end"):
            data["endDate"] = details["end"].isoformat()
        locations: list[dict[str, Any]] = []
        if details.get("venue") or details.get("address"):
            place: dict[str, Any] = {"@type": "Place"}
            if details.get("venue"):
                place["name"] = details["venue"]
            if details.get("address"):
                place["address"] = details["address"]
            locations.append(place)
        if details.get("online_url"):
            locations.append({"@type": "VirtualLocation", "url": details["online_url"]})
        if locations:
            data["location"] = locations[0] if len(locations) == 1 else locations
        status = ap_event_status(obj)
        # schema.org has no tentative status
        if status and status != "EventTentative":
            data["eventStatus"] = "https://schema.org/" + status
        data["organizer"] = {
            "@type": "Person",
            "name": self.author.name or self.author.username,
            "url": self.author.absolute_profile_uri(),
        }
        return data

    def to_schema_org_json(self) -> str:
        return json_ld_dumps(self.to_schema_org())

    def to_mastodon_json(self, interactions=None, bookmarks=None, identity=None):
        card = self.converted_preview_card
        reply_parent = None
        if self.in_reply_to:
            # Load the PK and author.id explicitly to prevent a SELECT on the entire author Identity
            reply_parent = (
                Post.objects.filter(object_uri=self.in_reply_to)
                .only("pk", "author_id")
                .first()
            )
        visibility_mapping: dict[int, str] = {
            self.Visibilities.public: "public",
            self.Visibilities.unlisted: "unlisted",
            self.Visibilities.followers: "private",
            self.Visibilities.mentioned: "direct",
            self.Visibilities.local_only: "public",
        }
        language = self.language
        if self.language == "":
            language = None
        content = self.safe_content_remote()
        value = {
            "id": str(self.pk),
            "uri": self.object_uri,
            "created_at": format_ld_date(self.published),
            "account": self.author.to_mastodon_json(),
            "content": content,
            "language": language,
            "visibility": visibility_mapping[self.visibility],
            "sensitive": self.sensitive,
            "spoiler_text": self.summary or "",
            "media_attachments": [
                attachment.to_mastodon_json() for attachment in self.attachments.all()
            ],
            "mentions": [
                mention.to_mastodon_mention_json() for mention in self.mentions.all()
            ],
            "tags": (
                [
                    {
                        "name": tag,
                        "url": f"https://{self.author.uri_domain}/tags/{tag}/",
                    }
                    for tag in self.hashtags
                ]
                if self.hashtags
                else []
            ),
            # Filter in the list comp rather than query because the common case is no emoji in the resultset
            # When filter is on emojis like `emojis.usable()` it causes a query that is not cached by prefetch_related
            "emojis": [
                emoji.to_mastodon_json()
                for emoji in self.emojis.all()
                if emoji.is_usable
            ],
            "reblogs_count": self.stats_with_defaults["boosts"],
            "favourites_count": self.stats_with_defaults["likes"],
            "replies_count": self.stats_with_defaults["replies"],
            "url": self.absolute_object_uri(),
            "in_reply_to_id": str(reply_parent.pk) if reply_parent else None,
            "in_reply_to_account_id": (
                str(reply_parent.author_id) if reply_parent else None
            ),
            "reblog": None,
            "poll": None,  # self.type_data.to_mastodon_json(self, identity) if isinstance(self.type_data, QuestionData) else None,
            "card": card.to_mastodon_json() if card else None,
            "text": content,
            "edited_at": format_ld_date(self.edited) if self.edited else None,
            "application": self.application.to_mastodon_status_json()
            if self.application
            else None,
        }
        if isinstance(self.type_data, dict) and "object" in self.type_data:
            value["ext_neodb"] = self.type_data["object"]
        if interactions:
            value["favourited"] = self.pk in interactions.get("like", [])
            value["reblogged"] = self.pk in interactions.get("boost", [])
            value["pinned"] = self.pk in interactions.get("pin", [])
        if bookmarks:
            value["bookmarked"] = self.pk in bookmarks
        return value


class FanOut(models.Model):
    """
    An activity that needs to get to an inbox somewhere.
    """

    class Meta:
        # managed = False
        db_table = "activities_fanout"

    class Types(models.TextChoices):
        post = "post"
        post_edited = "post_edited"
        post_deleted = "post_deleted"
        interaction = "interaction"
        undo_interaction = "undo_interaction"
        identity_edited = "identity_edited"
        identity_deleted = "identity_deleted"
        identity_created = "identity_created"
        identity_moved = "identity_moved"

    state = models.CharField(max_length=100, default="outdated")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)

    # The target user; shared-inbox delivery deduplicates other users there.
    identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="fan_outs",
    )

    # What type of activity it is
    type = models.CharField(max_length=100, choices=Types.choices)

    # Links to the appropriate objects
    subject_post = models.ForeignKey(
        "takahe.Post",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="fan_outs",
    )
    subject_post_interaction = models.ForeignKey(
        "takahe.PostInteraction",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="fan_outs",
    )
    subject_identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="subject_fan_outs",
    )

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)


class PostAttachment(models.Model):
    """
    An attachment to a Post. Could be an image, a video, etc.
    """

    post = models.ForeignKey(
        "takahe.post",
        on_delete=models.CASCADE,
        related_name="attachments",
        blank=True,
        null=True,
    )
    author = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="attachments",
        blank=True,
        null=True,
    )

    # state = StateField(graph=PostAttachmentStates)
    state = models.CharField(max_length=100, default="new")
    state_changed = models.DateTimeField(auto_now_add=True)

    mimetype = models.CharField(max_length=200)

    # Files may not be populated if it's remote and not cached on our side yet
    file = models.FileField(
        upload_to=partial(upload_namer, "attachments"),
        null=True,
        blank=True,
        storage=upload_store,
    )
    thumbnail = models.ImageField(
        upload_to=partial(upload_namer, "attachment_thumbnails"),
        null=True,
        blank=True,
        storage=upload_store,
    )

    remote_url = models.CharField(max_length=500, null=True, blank=True)

    # This is the description for images, at least
    name = models.TextField(null=True, blank=True)

    width = models.IntegerField(null=True, blank=True)
    height = models.IntegerField(null=True, blank=True)
    focal_x = models.FloatField(null=True, blank=True)
    focal_y = models.FloatField(null=True, blank=True)
    blurhash = models.TextField(null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        # managed = False
        db_table = "activities_postattachment"

    def is_image(self):
        return self.mimetype in [
            "image/apng",
            "image/avif",
            "image/gif",
            "image/jpeg",
            "image/png",
            "image/webp",
        ]

    def is_video(self):
        return self.mimetype in [
            "video/mp4",
            "video/ogg",
            "video/webm",
        ]

    def is_audio(self):
        return self.mimetype in [
            "audio/aac",
            "audio/flac",
            "audio/mp4",
            "audio/mpeg",
            "audio/ogg",
            "audio/opus",
            "audio/wav",
            "audio/webm",
        ]

    def proxy_url(self) -> ProxyAbsoluteUrl:
        # the capability, not the id, is what lets a non-public image through
        return ProxyAbsoluteUrl(
            f"/proxy/post_attachment/{self.pk}/",
            remote_url=self.remote_url,
            capability=proxy_capability("post_attachment", self.pk),
        )

    def thumbnail_url(self) -> RelativeAbsoluteUrl:
        # a storage url is schemeless whenever its base url is a path, and
        # RelativeAbsoluteUrl raises on that; an absolute one is kept as is
        if self.thumbnail:
            return AutoAbsoluteUrl(self.thumbnail.url)
        elif self.file:
            return AutoAbsoluteUrl(self.file.url)
        else:
            return self.proxy_url()

    def full_url(self):
        if self.file:
            return AutoAbsoluteUrl(self.file.url)
        # the proxy path also covers a stored remote_url with a scheme that
        # must never end up in an href, such as javascript:
        if self.is_image() or not (self.remote_url or "").startswith(
            ("http://", "https://")
        ):
            return self.proxy_url()
        assert self.remote_url is not None
        return RelativeAbsoluteUrl(self.remote_url)

    @property
    def file_display_name(self):
        if self.remote_url:
            return self.remote_url.rsplit("/", 1)[-1]
        if self.file:
            return (self.file.name or "").rsplit("/", 1)[-1]
        return f"attachment ({self.mimetype})"

    def to_mastodon_json(self):
        type_ = "unknown"
        if self.is_image():
            type_ = "image"
        elif self.is_video():
            type_ = "video"
        meta: dict[str, object] = {
            "focus": {
                "x": self.focal_x or 0,
                "y": self.focal_y or 0,
            },
        }
        value: dict[str, object] = {
            "id": str(self.pk),
            "type": type_,
            "url": self.full_url().absolute,
            "preview_url": self.thumbnail_url().absolute,
            "remote_url": None,
            "meta": meta,
            "description": self.name,
            "blurhash": self.blurhash,
        }
        if self.width and self.height:
            meta["original"] = {
                "width": self.width,
                "height": self.height,
                "size": f"{self.width}x{self.height}",
                "aspect": self.width / self.height,
            }
        return value


class EmojiQuerySet(models.QuerySet):
    def usable(self, domain: Domain | None = None):
        """
        Returns all usable emoji, optionally filtering by domain too.
        """
        visible_q = models.Q(local=True) | models.Q(public=True)
        if True:  # Config.system.emoji_unreviewed_are_public:
            visible_q |= models.Q(public__isnull=True)
        qs = self.filter(visible_q)

        if domain:
            if not domain.local:
                qs = qs.filter(domain=domain)

        return qs


class EmojiManager(models.Manager):
    def get_queryset(self):
        return EmojiQuerySet(self.model, using=self._db)

    def usable(self, domain: Domain | None = None):
        return self.get_queryset().usable(domain)


class Emoji(models.Model):
    class Meta:
        # managed = False
        db_table = "activities_emoji"

    # Normalized Emoji without the ':'
    shortcode = models.SlugField(max_length=100, db_index=True)

    domain = models.ForeignKey(
        "takahe.Domain", null=True, blank=True, on_delete=models.CASCADE
    )
    local = models.BooleanField(default=True)

    # Should this be shown in the public UI?
    public = models.BooleanField(null=True)

    object_uri = models.CharField(max_length=500, blank=True, null=True, unique=True)

    mimetype = models.CharField(max_length=200)

    # Files may not be populated if it's remote and not cached on our side yet
    file = models.ImageField(
        # upload_to=partial(upload_emoji_namer, "emoji"),
        null=True,
        blank=True,
        storage=upload_store,
    )

    # A link to the custom emoji
    remote_url = models.CharField(max_length=500, blank=True, null=True)

    # Used for sorting custom emoji in the picker
    category = models.CharField(max_length=100, blank=True, null=True)

    # State of this Emoji
    # state = StateField(EmojiStates)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    objects = EmojiManager()

    @classmethod
    def emojis_from_content(cls, content: str, domain: Domain | None) -> list["Emoji"]:
        """
        Return a parsed and sanitized of emoji found in content without
        the surrounding ':'.
        """
        emoji_hits = FediverseHtmlParser(
            content, find_emojis=True, emoji_domain=domain
        ).emojis
        emojis = sorted({emoji for emoji in emoji_hits})
        q = models.Q(local=True) | models.Q(public=True) | models.Q(public__isnull=True)
        if domain and not domain.local:
            q = q & models.Q(domain=domain)
        return list(
            cls.objects.filter(local=(domain is None) or domain.local)
            .filter(q)
            .filter(shortcode__in=emojis)
        )

    @staticmethod
    @cached(cache=TTLCache(maxsize=1000, ttl=60))
    def get_by_domain(shortcode: str, domain: Domain | None) -> "Emoji | None":
        """
        Given an emoji shortcode and optional domain, looks up the single
        emoji and returns it. Raises Emoji.DoesNotExist if there isn't one.
        """
        try:
            if domain is None or domain.local:
                return Emoji.objects.get(local=True, shortcode=shortcode)
            else:
                return Emoji.objects.get(domain=domain, shortcode=shortcode)
        except Emoji.DoesNotExist:
            return None

    @property
    def fullcode(self):
        return f":{self.shortcode}:"

    @property
    def is_usable(self) -> bool:
        """
        Return True if this Emoji is usable.
        """
        return self.public or self.public is None

    def full_url(self, always_show=False) -> RelativeAbsoluteUrl:
        if self.is_usable or always_show:
            if self.file:
                return AutoAbsoluteUrl(self.file.url)
            elif self.remote_url:
                return ProxyAbsoluteUrl(
                    f"/proxy/emoji/{self.pk}/",
                    remote_url=self.remote_url,
                )
        return StaticAbsoluteUrl("img/blank-emoji-128.png")

    def as_html(self):
        if self.is_usable:
            return mark_safe(
                f'<img src="{self.full_url().relative}" class="emoji" alt=":{self.shortcode}:" title=":{self.shortcode}:">'
            )
        return self.fullcode

    def to_mastodon_json(self):
        url = self.full_url().absolute
        data = {
            "shortcode": self.shortcode,
            "url": url,
            "static_url": self.remote_url or url,
            "visible_in_picker": True if self.public is None else self.public,
            "category": self.category or "",
        }
        return data


class HashtagQuerySet(models.QuerySet):
    def public(self):
        public_q = models.Q(public=True)
        if True:  # Config.system.hashtag_unreviewed_are_public:
            public_q |= models.Q(public__isnull=True)
        return self.filter(public_q)

    def hashtag_or_alias(self, hashtag: str):
        return self.filter(
            models.Q(hashtag=hashtag) | models.Q(aliases__contains=hashtag)
        )


class HashtagManager(models.Manager):
    def get_queryset(self):
        return HashtagQuerySet(self.model, using=self._db)

    def public(self):
        return self.get_queryset().public()

    def hashtag_or_alias(self, hashtag: str):
        return self.get_queryset().hashtag_or_alias(hashtag)


class Hashtag(models.Model):
    class Meta:
        # managed = False
        db_table = "activities_hashtag"

    MAXIMUM_LENGTH = 100

    # Normalized hashtag without the '#'
    hashtag = models.SlugField(primary_key=True, max_length=100)

    # Friendly display override
    name_override = models.CharField(max_length=100, null=True, blank=True)

    # Should this be shown in the public UI?
    public = models.BooleanField(null=True)

    # State of this Hashtag
    # state = StateField(HashtagStates)
    state = models.CharField(max_length=100, default="outdated")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    # Metrics for this Hashtag
    stats = models.JSONField(null=True, blank=True)
    # Timestamp of last time the stats were updated
    stats_updated = models.DateTimeField(null=True, blank=True)

    # List of other hashtags that are considered similar
    aliases = models.JSONField(null=True, blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    objects = HashtagManager()

    class urls(urlman.Urls):
        view = "/tags/{self.hashtag}/"
        follow = "/tags/{self.hashtag}/follow/"
        unfollow = "/tags/{self.hashtag}/unfollow/"
        admin = "/admin/hashtags/"
        admin_edit = "{admin}{self.hashtag}/"
        admin_enable = "{admin_edit}enable/"
        admin_disable = "{admin_edit}disable/"
        timeline = "/tags/{self.hashtag}/"

    hashtag_regex = re.compile(r"\B#([a-zA-Z0-9(_)]+\b)(?!;)")

    def save(self, *args, **kwargs):
        self.hashtag = self.hashtag.lstrip("#")
        if self.name_override:
            self.name_override = self.name_override.lstrip("#")
        return super().save(*args, **kwargs)

    @property
    def display_name(self):
        return self.name_override or self.hashtag

    def __str__(self):
        return self.display_name

    def usage_months(self, num: int = 12) -> dict[date, int]:
        """
        Return the most recent num months of stats
        """
        if not self.stats:
            return {}
        results = {}
        for key, val in self.stats.items():
            parts = key.split("-")
            if len(parts) == 2:
                year = int(parts[0])
                month = int(parts[1])
                results[date(year, month, 1)] = val
        return dict(sorted(results.items(), reverse=True)[:num])

    def usage_days(self, num: int = 7) -> dict[date, int]:
        """
        Return the most recent num days of stats
        """
        if not self.stats:
            return {}
        results = {}
        for key, val in self.stats.items():
            parts = key.split("-")
            if len(parts) == 3:
                year = int(parts[0])
                month = int(parts[1])
                day = int(parts[2])
                results[date(year, month, day)] = val
        return dict(sorted(results.items(), reverse=True)[:num])

    @property
    def needs_update(self):
        if self.stats_updated is None:
            return True
        return timezone.now() - self.stats_updated > timedelta(hours=1)

    @classmethod
    def ensure_hashtag(cls, name, update=None):
        """
        Properly strips/trims/lowercases the hashtag name, and makes sure a Hashtag
        object exists in the database, and returns it.
        """
        name = name.strip().lstrip("#").lower()[: Hashtag.MAXIMUM_LENGTH]
        hashtag, created = cls.objects.get_or_create(hashtag=name)
        if created or update or hashtag.needs_update:
            hashtag.state = "outdated"
            hashtag.state_changed = timezone.now()
            hashtag.state_next_attempt = None
            hashtag.state_locked_until = None
            hashtag.save(
                update_fields=[
                    "state",
                    "state_changed",
                    "state_next_attempt",
                    "state_locked_until",
                ]
            )
        return hashtag


class HashtagFeature(models.Model):
    identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="hashtag_features",
    )
    hashtag = models.ForeignKey(
        "takahe.Hashtag",
        on_delete=models.CASCADE,
        related_name="featurers",
    )

    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "users_hashtagfeature"


class PostInteraction(models.Model):
    """
    Handles both boosts and likes
    """

    class Types(models.TextChoices):
        like = "like"
        boost = "boost"
        vote = "vote"
        pin = "pin"
        rsvp = "rsvp"

    id = models.BigIntegerField(
        primary_key=True,
        default=Snowflake.generate_post_interaction,
    )

    # The state the boost is in
    # state = StateField(PostInteractionStates)
    state = models.CharField(max_length=100, default="new")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    # The canonical object ID
    object_uri = models.CharField(max_length=500, blank=True, null=True, unique=True)

    # What type of interaction it is
    type = models.CharField(max_length=100, choices=Types.choices)

    # The user who boosted/liked/etc.
    identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="interactions",
    )

    # The post that was boosted/liked/etc
    post = models.ForeignKey(
        "takahe.Post",
        on_delete=models.CASCADE,
        related_name="interactions",
    )

    # Used to store any interaction extra text value like the vote
    # in the question/poll case
    value = models.CharField(max_length=50, blank=True, null=True)

    # see takahe activities.models.post_interaction
    metadata = models.JSONField(blank=True, null=True)

    # When the activity was originally created (as opposed to when we received it)
    # Mastodon only seems to send this for boosts, not likes
    published = models.DateTimeField(default=timezone.now)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        # managed = False
        db_table = "activities_postinteraction"


class Block(models.Model):
    """
    When one user (the source) mutes or blocks another (the target)
    """

    # state = StateField(BlockStates)
    state = models.CharField(max_length=100, default="new")
    state_changed = models.DateTimeField(auto_now_add=True)

    source = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="outbound_blocks",
    )

    target = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="inbound_blocks",
    )

    uri = models.CharField(blank=True, null=True, max_length=500)

    # If it is a mute, we will stop delivering any activities from target to
    # source, but we will still deliver activities from source to target.
    # A full block (mute=False) stops activities both ways.
    mute = models.BooleanField()
    include_notifications = models.BooleanField(default=False)

    expires = models.DateTimeField(blank=True, null=True)
    note = models.TextField(blank=True, null=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        # managed = False
        db_table = "users_block"

    def __str__(self):
        return f"#{self.pk}: {self.source} blocks {self.target}"

    ### Alternate fetchers/constructors ###

    @classmethod
    def maybe_get(
        cls, source, target, mute=False, require_active=False
    ) -> Optional["Block"]:
        """
        Returns a Block if it exists between source and target
        """
        try:
            if require_active:
                return cls.objects.filter(
                    state__in=["new", "sent", "awaiting_expiry"]
                ).get(source=source, target=target, mute=mute)
            else:
                return cls.objects.get(source=source, target=target, mute=mute)
        except cls.DoesNotExist:
            return None

    @classmethod
    def create_local_block(cls, source, target) -> "Block":
        """
        Creates or updates a full Block from a local Identity to the target
        (which can be local or remote).
        """
        if not source.local:
            raise ValueError("You cannot block from a remote Identity")
        block = cls.maybe_get(source=source, target=target, mute=False)
        if block is not None:
            if block.state not in ["new", "sent", "awaiting_expiry"]:
                block.state = BlockStates.new  # type:ignore
            block.save()
        else:
            with transaction.atomic():
                block = cls.objects.create(
                    source=source,
                    target=target,
                    mute=False,
                )
                block.uri = source.actor_uri + f"block/{block.pk}/"
                block.save()
        return block

    @classmethod
    def create_local_mute(
        cls,
        source,
        target,
        duration=None,
        include_notifications=False,
    ) -> "Block":
        """
        Creates or updates a muting Block from a local Identity to the target
        (which can be local or remote).
        """
        if not source.local:
            raise ValueError("You cannot mute from a remote Identity")
        block = cls.maybe_get(source=source, target=target, mute=True)
        if block is not None:
            if block not in ["new", "sent", "awaiting_expiry"]:
                block.state = BlockStates.new  # type:ignore
            if duration:
                block.expires = timezone.now() + datetime.timedelta(seconds=duration)
            block.include_notifications = include_notifications
            block.save()
        else:
            with transaction.atomic():
                block = cls.objects.create(
                    source=source,
                    target=target,
                    mute=True,
                    include_notifications=include_notifications,
                    expires=(
                        timezone.now() + datetime.timedelta(seconds=duration)
                        if duration
                        else None
                    ),
                )
                block.uri = source.actor_uri + f"block/{block.pk}/"
                block.save()
        return block


class InboxMessage(models.Model):
    """
    an incoming inbox message that needs processing.

    Yes, this is kind of its own message queue built on the state graph system.
    It's fine. It'll scale up to a decent point.
    """

    message = models.JSONField()

    # state = StateField(InboxMessageStates)
    state = models.CharField(max_length=100, default="received")
    state_changed = models.DateTimeField(auto_now_add=True)

    class Meta:
        # managed = False
        db_table = "users_inboxmessage"

    @classmethod
    def create_internal(cls, payload):
        """
        Creates an internal action message
        """
        cls.objects.create(
            message={
                "type": "__internal__",
                "object": payload,
            }
        )


class TimelineEvent(models.Model):
    """
    Something that has happened to an identity that we want them to see on one
    or more timelines, like posts, likes and follows.
    """

    if TYPE_CHECKING:
        subject_post_id: int

    class Types(models.TextChoices):
        post = "post"
        boost = "boost"  # A boost from someone (post substitute)
        mentioned = "mentioned"
        liked = "liked"  # Someone liking one of our posts
        followed = "followed"
        follow_requested = "follow_requested"
        boosted = "boosted"  # Someone boosting one of our posts
        announcement = "announcement"  # Server announcement
        identity_created = "identity_created"  # New identity created
        rsvp = "rsvp"
        event_updated = "event_updated"
        event_reminder = "event_reminder"

    # The user this event is for
    identity = models.ForeignKey(
        Identity,
        on_delete=models.CASCADE,
        related_name="timeline_events",
    )

    # What type of event it is
    type = models.CharField(max_length=100, choices=Types.choices)

    # The subject of the event (which is used depends on the type)
    subject_post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="timeline_events",
    )
    subject_post_interaction = models.ForeignKey(
        PostInteraction,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="timeline_events",
    )
    subject_identity = models.ForeignKey(
        Identity,
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="timeline_events_about_us",
    )

    published = models.DateTimeField(default=timezone.now)
    seen = models.BooleanField(default=False)
    dismissed = models.BooleanField(default=False)

    # see takahe activities.models.timeline_event
    metadata = models.JSONField(blank=True, null=True)

    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            # This relies on a DB that can use left subsets of indexes
            models.Index(
                fields=["identity", "type", "subject_post", "subject_identity"]
            ),
            models.Index(fields=["identity", "type", "subject_identity"]),
            models.Index(fields=["identity", "created"]),
        ]
        # managed = False
        db_table = "activities_timelineevent"


class Config(models.Model):
    """
    A configuration setting for either the server or a specific user or identity.

    The possible options and their defaults are defined at the bottom of the file.
    """

    key = models.CharField(max_length=500)

    user = models.ForeignKey(
        User,
        blank=True,
        null=True,
        related_name="configs",
        on_delete=models.CASCADE,
    )

    identity = models.ForeignKey(
        Identity,
        blank=True,
        null=True,
        related_name="configs",
        on_delete=models.CASCADE,
    )

    domain = models.ForeignKey(
        Domain,
        blank=True,
        null=True,
        related_name="configs",
        on_delete=models.CASCADE,
    )

    json = models.JSONField(blank=True, null=True)
    image = models.ImageField(
        blank=True,
        null=True,
    )

    class Meta:
        # managed = False
        db_table = "core_config"
        unique_together = [
            ("key", "user", "identity", "domain"),
        ]


class Relay(models.Model):
    inbox_uri = models.CharField(max_length=500, unique=True)

    # state = StateField(RelayStates)
    state = models.CharField(max_length=100, default="new")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        # managed = False
        db_table = "users_relay"


class Announcement(models.Model):
    """
    A server-wide announcement that users all see and can dismiss.
    """

    text = models.TextField()

    published = models.BooleanField(
        default=False,
    )
    start = models.DateTimeField(
        null=True,
        blank=True,
    )
    end = models.DateTimeField(
        null=True,
        blank=True,
    )

    include_unauthenticated = models.BooleanField(default=False)

    # Note that this is against User, not Identity - it's one of the few places
    # where we want it to be per login.
    seen = models.ManyToManyField("User", blank=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        # managed = False
        db_table = "users_announcement"

    @property
    def html(self) -> str:
        from journal.models import render_md

        return mark_safe(render_md(self.text))


class Application(models.Model):
    """
    OAuth applications
    """

    class Meta:
        db_table = "api_application"

    client_id = models.CharField(max_length=500)
    client_secret = models.CharField(max_length=500)

    redirect_uris = models.TextField()
    scopes = models.TextField()

    name = models.CharField(max_length=500)
    website = models.CharField(max_length=500, blank=True, null=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    def to_mastodon_status_json(self) -> dict[str, str | None]:
        return {
            "name": self.name,
            "website": self.website,
        }


class Authorization(models.Model):
    """
    An authorization code as part of the OAuth flow
    """

    class Meta:
        db_table = "api_authorization"

    application = models.ForeignKey(
        "takahe.Application",
        on_delete=models.CASCADE,
        related_name="authorizations",
    )

    user = models.ForeignKey(
        "takahe.User",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        related_name="authorizations",
    )

    identity = models.ForeignKey(
        "takahe.Identity",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        related_name="authorizations",
    )

    code = models.CharField(max_length=128, blank=True, null=True, unique=True)
    token = models.OneToOneField(
        "takahe.Token",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
    )

    scopes = models.JSONField()
    redirect_uri = models.TextField(blank=True, null=True)
    valid_for_seconds = models.IntegerField(default=60)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)


class Token(models.Model):
    """
    An (access) token to call the API with.

    Can be either tied to a user, or app-level only.
    """

    class Meta:
        db_table = "api_token"

    identity_id: int | None
    application_id: int | None
    application = models.ForeignKey(
        "takahe.Application",
        on_delete=models.CASCADE,
        related_name="tokens",
    )

    user = models.ForeignKey(
        "takahe.User",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        related_name="tokens",
    )

    identity = models.ForeignKey(
        "takahe.Identity",
        blank=True,
        null=True,
        on_delete=models.CASCADE,
        related_name="tokens",
    )

    token = models.CharField(max_length=500, unique=True)
    scopes = models.JSONField()

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    revoked = models.DateTimeField(blank=True, null=True)


class PushSubscription(models.Model):
    class Meta:
        db_table = "api_pushsubscription"

    token = models.OneToOneField(
        "takahe.Token",
        on_delete=models.CASCADE,
        related_name="push_subscription",
    )
    endpoint = models.CharField(max_length=500)
    keys = models.JSONField(blank=True, null=True)
    alerts = models.JSONField(blank=True, null=True)
    policy = models.CharField(max_length=8, default="all")


class PushNotification(models.Model):
    class Meta:
        db_table = "api_pushnotification"

    token = models.ForeignKey(
        "takahe.Token",
        on_delete=models.CASCADE,
        related_name="push_notifications",
    )
    locale = models.CharField(max_length=2, default="en")
    type = models.CharField(max_length=20)
    icon = models.CharField(max_length=500)
    title = models.CharField(max_length=100)
    body = models.CharField(max_length=500)

    # state = StateField(PushNotificationStates)
    state = models.CharField(max_length=100, default="sending")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)


class Bookmark(models.Model):
    class Meta:
        db_table = "users_bookmark"

    identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="bookmarks",
    )
    post = models.ForeignKey(
        "takahe.Post",
        on_delete=models.CASCADE,
        related_name="bookmarks",
    )

    created = models.DateTimeField(auto_now_add=True)


class Report(models.Model):
    class Meta:
        db_table = "users_report"

    id = models.BigIntegerField(primary_key=True, default=Snowflake.generate_report)

    # state = StateField(ReportStates)
    state = models.CharField(max_length=100, default="new")
    state_changed = models.DateTimeField(auto_now_add=True)
    state_next_attempt = models.DateTimeField(blank=True, null=True)
    state_locked_until = models.DateTimeField(null=True, blank=True, db_index=True)

    subject_identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="reports",
    )
    subject_post = models.ForeignKey(
        "takahe.Post",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="reports",
    )

    source_identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="filed_reports",
    )
    source_domain = models.ForeignKey(
        "takahe.Domain",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="filed_reports",
    )

    moderator = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="moderated_reports",
    )

    type = models.CharField(max_length=100, default="other")
    complaint = models.TextField()
    forward = models.BooleanField(default=False)
    valid = models.BooleanField(null=True)

    seen = models.DateTimeField(blank=True, null=True)
    resolved = models.DateTimeField(blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)


class Conversation(models.Model):
    """
    A direct message conversation between a set of participants.
    """

    if TYPE_CHECKING:
        last_post_id: int | None

    id = models.BigIntegerField(primary_key=True, default=Snowflake.generate_post)

    # SHA-256 hash of sorted participant Identity IDs for fast lookup
    participant_hash = models.CharField(max_length=64, unique=True)

    # The participants in this conversation
    participants = models.ManyToManyField(
        "takahe.Identity",
        related_name="conversations",
        blank=True,
    )

    # Denormalized: most recent direct post in the conversation
    last_post = models.ForeignKey(
        "takahe.Post",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    uri = models.CharField(max_length=500, blank=True, null=True, db_index=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "activities_conversation"

    @staticmethod
    def local_uri_for(conversation_id: int, actor_uri: str) -> str:
        return f"{actor_uri}conversations/{conversation_id}/"

    @staticmethod
    def compute_participant_hash(identity_ids: set[int]) -> str:
        import hashlib

        sorted_ids = sorted(identity_ids)
        raw = ",".join(str(i) for i in sorted_ids)
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def get_or_create_for_participants(cls, identity_ids: set[int]) -> "Conversation":
        h = cls.compute_participant_hash(identity_ids)
        conversation, created = cls.objects.get_or_create(
            participant_hash=h,
        )
        if created:
            conversation.participants.set(Identity.objects.filter(pk__in=identity_ids))
        return conversation

    @classmethod
    def update_for_post(cls, post: "Post") -> None:
        if post.visibility != Post.Visibilities.mentioned:
            return
        participant_ids = set(post.mentions.values_list("pk", flat=True))
        participant_ids.add(post.author_id)
        if len(participant_ids) < 2:
            return
        conversation = cls.get_or_create_for_participants(participant_ids)
        Post.objects.filter(pk=post.pk).update(conversation=conversation)
        post.conversation = conversation
        update_fields = []
        if not conversation.uri and post.local:
            conversation.uri = cls.local_uri_for(conversation.pk, post.author.actor_uri)
            update_fields.append("uri")
        if conversation.last_post_id is None or post.pk > conversation.last_post_id:
            conversation.last_post = post
            update_fields.append("last_post")
        if update_fields:
            conversation.save(update_fields=update_fields + ["updated"])
        for pid in participant_ids:
            is_author = pid == post.author_id
            membership, created = ConversationMembership.objects.get_or_create(
                identity_id=pid,
                conversation=conversation,
                defaults={"unread": not is_author},
            )
            if created:
                continue
            updates = []
            if membership.unread != (not is_author):
                membership.unread = not is_author
                updates.append("unread")
            if membership.dismissed:
                membership.dismissed = False
                updates.append("dismissed")
            if updates:
                membership.save(update_fields=updates + ["updated"])


class ConversationMembership(models.Model):
    """Per-identity state for a conversation."""

    identity = models.ForeignKey(
        "takahe.Identity",
        on_delete=models.CASCADE,
        related_name="conversation_memberships",
    )
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    unread = models.BooleanField(default=True)
    dismissed = models.BooleanField(default=False)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "activities_conversationmembership"
        unique_together = [("identity", "conversation")]
