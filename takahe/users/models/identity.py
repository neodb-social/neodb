import hashlib
import logging
import ssl
from collections.abc import Iterable
from functools import cached_property, partial
from typing import Literal, Optional
from urllib.parse import urlparse

import httpx
import urlman
from api.models.push import PushSubscription, PushType
from core.exceptions import ActorMismatchError
from core.files import SSRFAttemptError, check_url_safety
from core.html import ContentRenderer, FediverseHtmlParser
from core.json import clean_json, json_from_response
from core.ld import (
    canonicalise,
    format_ld_date,
    get_ap_link,
    get_first_concrete_type,
    get_first_image_url,
    get_list,
    get_str_or_id,
    media_type_from_filename,
)
from core.models import Config
from core.signatures import HttpSignature, RsaKeys
from core.snowflake import Snowflake
from core.uploads import upload_namer
from core.uris import (
    AutoAbsoluteUrl,
    ProxyAbsoluteUrl,
    RelativeAbsoluteUrl,
    StaticAbsoluteUrl,
)
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, models, transaction
from django.db.models.functions import Upper
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone
from lxml import etree
from pyld.jsonld import JsonLdError
from stator.exceptions import TryAgainLater
from stator.models import State, StateField, StateGraph, StatorModel

from users.models.domain import Domain, DomainStates
from users.models.inbox_message import InboxMessage
from users.models.system_actor import SystemActor

logger = logging.getLogger(__name__)

# Width of Identity's remote-sourced CharField columns (name, username,
# profile_uri, inbox_uri, ...).
_REMOTE_FIELD_MAX_LENGTH = 500

WEBFINGER_CONFIRMED_TTL = 7 * 24 * 3600
WEBFINGER_REFUTED_TTL = 3600


def _remote_text(value, max_length: int = _REMOTE_FIELD_MAX_LENGTH) -> str | None:
    """Clamp a remote AS text value to its column width.

    JSON-LD sometimes wraps these in a language construct ({"@value": ...}) or
    keeps several values in a list; take the first, as _natural_language_value
    does for posts.
    """
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("@value")
    return value[:max_length] if isinstance(value, str) else None


def _plausible_username(value: str) -> bool:
    # the username is built into handles, paths and hyperscript attributes,
    # so a value with whitespace, quotes, brackets or separators is refused
    return not any(c.isspace() or c in "\"'<>\\/@" for c in value)


def _toot_flag(document: dict, name: str, default: bool) -> bool:
    # A sender whose context defines the term (Mastodon) compacts to the
    # bare key; one that does not (Takahē) sends the prefixed key.
    for key in (name, f"toot:{name}"):
        value = document.get(key)
        if isinstance(value, bool):
            return value
    return default


def _remote_uri(value, max_length: int = _REMOTE_FIELD_MAX_LENGTH) -> str | None:
    """Coerce a remote AS URI value into something that fits its column.

    ActivityStreams lets these be a bare URI or an object carrying one, and a
    truncated URI is useless, so an over-long value is dropped rather than
    stored broken (which would raise DataError on save).
    """
    uri = get_str_or_id(value)
    return uri if uri and len(uri) <= max_length else None


class IdentityStates(StateGraph):
    """
    Identities sit in "updated" for up to system.identity_max_age, and then
    go back to "outdated" for refetching.

    When a local identity is "edited" or "deleted", it will fanout the change to
    all followers and transition to "updated"
    """

    outdated = State(try_interval=3600, force_initial=True)
    updated = State(try_interval=86400 * 7, attempt_immediately=False)
    connection_issue = State(externally_progressed=True)

    edited = State(try_interval=300, attempt_immediately=True)
    deleted = State(try_interval=300, attempt_immediately=True)
    deleted_broadcasting = State(try_interval=300, attempt_immediately=True)
    deleted_fanned_out = State(externally_progressed=True)

    moved = State(try_interval=300, attempt_immediately=True)
    moved_fanned_out = State(externally_progressed=True)

    deleted.transitions_to(deleted_broadcasting)
    deleted.transitions_to(deleted_fanned_out)
    deleted_broadcasting.transitions_to(deleted_fanned_out)

    edited.transitions_to(updated)
    updated.transitions_to(edited)
    edited.transitions_to(deleted)

    outdated.transitions_to(updated)
    updated.transitions_to(outdated)

    updated.transitions_to(moved)
    moved.transitions_to(moved_fanned_out)
    moved.transitions_to(updated)
    moved_fanned_out.transitions_to(updated)

    outdated.transitions_to(connection_issue)
    outdated.times_out_to(connection_issue, 60 * 60 * 24 * 14)

    @classmethod
    def group_deleted(cls):
        return [cls.deleted, cls.deleted_broadcasting, cls.deleted_fanned_out]

    @classmethod
    def targets_fan_out(cls, identity: "Identity", type_: str, broadcast=False) -> None:
        from activities.models import FanOut

        from users.models import Follow

        if broadcast:
            FanOut.objects.bulk_create(
                [
                    FanOut(identity=target, type=type_, subject_identity=identity)
                    for target in cls.acquainted_peers(identity)
                ],
                batch_size=500,
            )
            return
        # Fan out to each target
        shared_inboxes = set()
        fan_outs = []
        for follower in (
            Follow.objects.select_related("source", "target")
            .filter(target=identity)
            .exclude(source__state=IdentityStates.connection_issue)
        ):
            # Dedupe shared_inbox_uri
            shared_uri = follower.source.shared_inbox_uri
            if shared_uri and shared_uri in shared_inboxes:
                continue

            fan_outs.append(
                FanOut(
                    identity=follower.source,
                    type=type_,
                    subject_identity=identity,
                )
            )
            shared_inboxes.add(shared_uri)
        FanOut.objects.bulk_create(fan_outs, batch_size=500)

    @classmethod
    def acquainted_peers(cls, identity: "Identity") -> models.QuerySet["Identity"]:
        """
        Remote identities that already know this one, deduped by shared inbox.

        These are the peers a deletion has to reach reliably, so they get a
        FanOut each. Every other peer is told best effort, without a row.
        """
        from activities.models import Post, PostInteraction

        from users.models import Follow

        peer = models.OuterRef("pk")
        # Exists() rather than reverse-relation filters: four OR-ed multi-valued
        # joins multiply their rows before the distinct removes them again, so a
        # peer with many follows and interactions costs their product.
        return (
            Identity.objects.filter(local=False, shared_inbox_uri__isnull=False)
            .filter(
                models.Exists(Follow.objects.filter(source=peer, target=identity))
                | models.Exists(Follow.objects.filter(source=identity, target=peer))
                | models.Exists(
                    PostInteraction.objects.filter(identity=peer, post__author=identity)
                )
                | models.Exists(
                    Post.mentions.through.objects.filter(
                        identity=peer, post__author=identity
                    )
                )
            )
            .exclude(state=IdentityStates.connection_issue)
            .order_by("shared_inbox_uri")
            .distinct("shared_inbox_uri")
        )

    @classmethod
    def unacquainted_peer_inboxes(cls, identity: "Identity") -> list[str]:
        """
        Shared inboxes of every other reachable peer, deduped.

        A domain that has failed its nodeinfo fetch for a day is skipped. That
        is what keeps the broadcast inside its deadline, because a dead host
        costs a blocking DNS lookup before any HTTP timeout applies.
        """
        acquainted = cls.acquainted_peers(identity).values_list(
            "shared_inbox_uri", flat=True
        )
        return list(
            Identity.objects.filter(local=False, shared_inbox_uri__isnull=False)
            .exclude(state=IdentityStates.connection_issue)
            .exclude(domain__state=DomainStates.connection_issue)
            .exclude(domain__blocked=True)
            .exclude(shared_inbox_uri__in=list(acquainted))
            .order_by("shared_inbox_uri")
            .distinct("shared_inbox_uri")
            .values_list("shared_inbox_uri", flat=True)
        )

    @classmethod
    def handle_edited(cls, instance: "Identity"):
        from activities.models import FanOut

        if not instance.local:
            return cls.updated

        # Not really necessary here, but is an easy way to force a recalculation.
        instance.calculate_stats()
        cls.targets_fan_out(instance, FanOut.Types.identity_edited)
        return cls.updated

    @classmethod
    def handle_moved(cls, instance: "Identity"):
        from activities.models import FanOut

        if not instance.local:
            return cls.updated

        cls.targets_fan_out(instance, FanOut.Types.identity_moved)
        return cls.moved_fanned_out

    @classmethod
    def handle_deleted(cls, instance: "Identity"):
        from activities.models import (
            FanOut,
            Post,
            PostAttachment,
            PostInteraction,
            PostInteractionStates,
            PostStates,
            ScheduledStatus,
            TimelineEvent,
        )

        from users.models import (
            AccountNote,
            Block,
            Bookmark,
            FeatureAuthorization,
            Follow,
            FollowStates,
            HashtagFeature,
            HashtagFollow,
            List,
            Marker,
            Report,
        )

        if not instance.local:
            # Nothing to delete or announce for someone else's actor. This has
            # to be a state "deleted" can reach, or the transition raises and
            # the row retries every try_interval for good.
            return cls.deleted_fanned_out

        # Delete local data. The identity row itself is kept as a tombstone,
        # so every cascade that hangs off it is dead code: anything keyed on
        # this identity has to be removed by hand here.
        TimelineEvent.objects.filter(identity=instance).delete()
        Bookmark.objects.filter(identity=instance).delete()
        HashtagFollow.objects.filter(identity=instance).delete()
        HashtagFeature.objects.filter(identity=instance).delete()
        Report.objects.filter(source_identity=instance).delete()
        # Blocks carry mutes too, and an account note is private text this
        # identity wrote about someone else.
        Block.objects.filter(source=instance).delete()
        AccountNote.objects.filter(source=instance).delete()
        List.objects.filter(identity=instance).delete()
        Marker.objects.filter(identity=instance).delete()
        FeatureAuthorization.objects.filter(identity=instance).delete()
        ScheduledStatus.objects.filter(author=instance).delete()
        # Media uploaded through the API and never attached to a post has no
        # post to cascade from, so nothing would ever collect it. Deleting
        # the rows reclaims the files through the post_delete receiver. The
        # media of real posts is left alone here: the Delete activities still
        # have to serialize it, and it goes when the post rows do.
        PostAttachment.objects.filter(author=instance, post__isnull=True).delete()
        # Nullify all fields and fanout
        instance.name = ""
        instance.summary = ""
        instance.metadata = []
        instance.aliases = []
        instance.icon_uri = ""
        instance.discoverable = False
        instance.image.delete(save=False)
        instance.icon.delete(save=False)
        instance.save()
        cls.targets_fan_out(instance, FanOut.Types.identity_edited)
        # Delete all posts and interactions
        Post.transition_perform_queryset(instance.posts, PostStates.deleted)
        PostInteraction.transition_perform_queryset(
            instance.interactions, PostInteractionStates.undone
        )
        # Fanout the deletion and unfollow from both directions
        cls.targets_fan_out(instance, FanOut.Types.identity_deleted, broadcast=True)
        for follower in Follow.objects.filter(target=instance):
            follower.transition_perform(FollowStates.rejecting)
        for following in Follow.objects.filter(source=instance):
            following.transition_perform(FollowStates.undone)

        return cls.deleted_broadcasting

    @classmethod
    def handle_deleted_broadcasting(cls, instance: "Identity"):
        """
        Tells every remaining peer, best effort and without queue rows.

        This is its own state so that a crash, a deploy or an overrun repeats
        only the broadcast, where a duplicate Delete is harmless, and never the
        irreversible work that handle_deleted does.
        """
        from users.services.delete_broadcast import (
            broadcast_identity_deletion,
            identity_broadcast_lock,
        )

        if not instance.local:
            return cls.deleted_fanned_out

        with identity_broadcast_lock(instance.pk) as acquired:
            if not acquired:
                # Another stator replica is already broadcasting this one. Its
                # lock outlives our row lock, which stator clears after 300 s
                # whether or not the handler has finished. Stay in this state
                # rather than finishing on its behalf: if it then dies, the
                # retry is the only thing that would ever send the rest.
                logger.info(
                    "Delete broadcast for %s is already running elsewhere", instance.pk
                )
                return None
            broadcast_identity_deletion(
                instance, cls.unacquainted_peer_inboxes(instance)
            )
        return cls.deleted_fanned_out

    @classmethod
    def handle_outdated(cls, identity: "Identity"):
        # Local identities never need fetching
        if identity.local:
            identity.calculate_stats()
            return cls.updated
        # A row kept only to resolve one of an actor's URIs holds nothing to
        # refresh, and its endpoint is the other row's business
        if identity.canonical_id:
            return cls.updated
        # Run the actor fetch and progress to updated if it succeeds
        if identity.fetch_actor():
            return cls.updated

    @classmethod
    def handle_updated(cls, instance: "Identity"):
        if instance.state_age > Config.system.identity_max_age:
            return cls.outdated


class IdentityQuerySet(models.QuerySet):
    def not_deleted(self):
        query = self.exclude(state__in=IdentityStates.group_deleted())
        return query


class IdentityManager(models.Manager):
    def get_queryset(self):
        return IdentityQuerySet(self.model, using=self._db)

    def not_deleted(self):
        return self.get_queryset().not_deleted()


class Identity(StatorModel):
    """
    Represents both local and remote Fediverse identities (actors)
    """

    class Restriction(models.IntegerChoices):
        none = 0
        limited = 1
        blocked = 2

    ACTOR_TYPES = ["person", "service", "application", "group", "organization"]

    id = models.BigIntegerField(primary_key=True, default=Snowflake.generate_identity)

    # The Actor URI is essentially also a PK - we keep the default numeric
    # one around as well for making nice URLs etc.
    actor_uri = models.CharField(max_length=500, unique=True)

    state = StateField(IdentityStates)

    local = models.BooleanField(db_index=True)
    users = models.ManyToManyField(
        "users.User",
        related_name="identities",
        blank=True,
    )

    username = models.CharField(max_length=500, blank=True, null=True)
    # Must be a display domain if present
    domain = models.ForeignKey(
        "users.Domain",
        blank=True,
        null=True,
        on_delete=models.PROTECT,
        related_name="identities",
    )

    name = models.CharField(max_length=500, blank=True, null=True)
    summary = models.TextField(blank=True, null=True)
    manually_approves_followers = models.BooleanField(blank=True, null=True)
    discoverable = models.BooleanField(default=True)
    indexable = models.BooleanField(default=False)

    profile_uri = models.CharField(max_length=500, blank=True, null=True)
    inbox_uri = models.CharField(max_length=500, blank=True, null=True)
    shared_inbox_uri = models.CharField(max_length=500, blank=True, null=True)
    outbox_uri = models.CharField(max_length=500, blank=True, null=True)
    icon_uri = models.CharField(max_length=5000, blank=True, null=True)
    image_uri = models.CharField(max_length=5000, blank=True, null=True)
    followers_uri = models.CharField(max_length=500, blank=True, null=True)
    following_uri = models.CharField(max_length=500, blank=True, null=True)
    featured_collection_uri = models.CharField(max_length=500, blank=True, null=True)
    featured_tags_uri = models.CharField(max_length=500, blank=True, null=True)
    actor_type = models.CharField(max_length=100, default="person")

    icon = models.ImageField(
        upload_to=partial(upload_namer, "profile_images"), blank=True, null=True
    )
    image = models.ImageField(
        upload_to=partial(upload_namer, "background_images"), blank=True, null=True
    )

    # Should be a list of {"name":..., "value":...} dicts
    metadata = models.JSONField(blank=True, null=True)

    # Should be a list of object URIs (we don't want a full M2M here)
    pinned = models.JSONField(blank=True, null=True)

    # A list of other actor URIs - if this account was moved, should contain
    # the one URI it was moved to.
    aliases = models.JSONField(blank=True, null=True)

    # Set when this row turned out to be another actor under a second URI,
    # which several servers publish. The row is kept, because peers go on
    # addressing the actor by it, and everything it holds belongs to the
    # identity here.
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

    objects = IdentityManager()

    ### Model attributes ###

    class Meta:
        verbose_name_plural = "identities"
        unique_together = [("username", "domain")]
        # Non-empty so Stator can append its own state index (see
        # stator.models.add_stator_indexes). The functional index backs
        # case-insensitive handle lookups: by_username_and_domain() matches
        # both columns (exact domain_id), NeoDB's get_identity_by_handler()
        # matches Upper(username) and filters Upper(domain_id) on the rows.
        indexes: list = [
            models.Index(
                Upper("username"),
                models.F("domain"),
                name="ix_identity_handle_ci",
            ),
        ]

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

        def get_scheme(self, url):
            return "https"

        def get_hostname(self, url):
            return self.instance.domain.uri_domain

    def __str__(self):
        if self.username and self.domain_id:
            return self.handle
        return self.actor_uri

    def absolute_profile_uri(self):
        """
        Returns a profile URI that is always absolute, for sending out to
        other servers.
        """
        if self.local:
            return f"https://{self.domain.uri_domain}/@{self.username}/"
        else:
            return self.profile_uri

    def all_absolute_profile_uris(self) -> list[str]:
        """
        Returns alist of profile URIs that are always absolute. For local addresses,
        this includes the short and long form URIs.
        """
        if not self.local:
            return [self.profile_uri]
        return [
            f"https://{self.domain.uri_domain}/@{self.username}/",
            f"https://{self.domain.uri_domain}/@{self.username}@{self.domain_id}/",
        ]

    def local_icon_url(self) -> RelativeAbsoluteUrl:
        """
        Returns an icon for use by us, with fallbacks to a placeholder
        """
        if self.icon:
            return RelativeAbsoluteUrl(self.icon.url)
        elif self.icon_uri:
            return ProxyAbsoluteUrl(
                f"/proxy/identity_icon/{self.pk}/",
                remote_url=self.icon_uri,
            )
        else:
            return AutoAbsoluteUrl("/s/img/avatar.png")

    def local_image_url(self) -> RelativeAbsoluteUrl | None:
        """
        Returns a background image for us, returning None if there isn't one
        """
        if self.image:
            return AutoAbsoluteUrl(self.image.url)
        elif self.image_uri:
            return ProxyAbsoluteUrl(
                f"/proxy/identity_image/{self.pk}/",
                remote_url=self.image_uri,
            )
        return None

    @property
    def safe_summary(self):
        return ContentRenderer(local=True).render_identity_summary(self.summary, self)

    @property
    def safe_metadata(self):
        renderer = ContentRenderer(local=True)

        if not self.metadata:
            return []
        return [
            {
                "name": renderer.render_identity_data(data["name"], self, strip=True),
                "value": renderer.render_identity_data(data["value"], self, strip=True),
            }
            for data in self.metadata
        ]

    def ensure_uris(self):
        """
        Ensures that local identities have all the URIs populated on their fields
        (this lets us add new ones easily)
        """
        if self.local:
            self.inbox_uri = self.actor_uri + "inbox/"
            self.outbox_uri = self.actor_uri + "outbox/"
            self.featured_collection_uri = self.actor_uri + "collections/featured/"
            self.featured_tags_uri = self.actor_uri + "collections/tags/"
            self.followers_uri = self.actor_uri + "followers/"
            self.following_uri = self.actor_uri + "following/"
            self.shared_inbox_uri = f"https://{self.domain.uri_domain}/inbox/"

    def calculate_stats(self, save=True):
        if not self.local:
            return
        from users.models import FollowStates

        try:
            latest = self.posts.latest("created").created.date().isoformat()
        except ObjectDoesNotExist, AttributeError:
            latest = None
        # Match the follow-list endpoints: accepted inbound, active outbound.
        self.stats = {
            "last_status_at": latest,
            "statuses_count": self.posts.count(),
            "followers_count": self.inbound_follows.filter(
                state=FollowStates.accepted
            ).count(),
            "following_count": self.outbound_follows.filter(
                state__in=FollowStates.group_active()
            ).count(),
        }
        if save:
            self.save(update_fields=["stats"])

    def add_alias(self, actor_uri: str):
        if not self.aliases or actor_uri not in self.aliases:
            self.aliases = [actor_uri] + (self.aliases or [])
            self.save()

    def remove_alias(self, actor_uri: str):
        self.aliases = [x for x in (self.aliases or []) if x != actor_uri]
        self.save()

    def has_moved(self):
        return self.state in [IdentityStates.moved, IdentityStates.moved_fanned_out]

    ### Push Notifications ###

    def notify(
        self,
        type: PushType,
        source: Optional["Identity"] = None,
        title: str | None = None,
        body: str | None = None,
    ) -> bool:
        """
        Notifies this Identity of the specified push event type. In almost all cases, source will be
        the identity who performed the action.
        """
        if not self.local:
            return False
        sent = False
        for sub in (
            PushSubscription.objects.filter(
                token__identity=self, token__revoked__isnull=True
            )
            .exclude(policy="none")
            .select_related("token")
        ):
            if sub.notify(type, self, source=source, title=title, body=body):
                sent = True
        return sent

    ### Alternate constructors/fetchers ###

    @classmethod
    def by_handle(cls, handle, fetch: bool = False) -> Optional["Identity"]:
        h = handle.lstrip("@").split("@")
        if len(h) != 2:
            return None
        return cls.by_username_and_domain(username=h[0], domain=h[1], fetch=fetch)

    @classmethod
    def by_username_and_domain(
        cls,
        username: str,
        domain: str | Domain,
        fetch: bool = False,
        local: bool = False,
    ) -> Optional["Identity"]:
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
            domain_instance = Domain.get_domain(domain)
            local = domain_instance.local if domain_instance else local

        with transaction.atomic():
            try:
                if local:
                    return cls.objects.get(
                        username__iexact=username,
                        domain_id=domain,
                        local=True,
                    )
                else:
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

    @classmethod
    def by_actor_uri(cls, uri, create=False, transient=False) -> "Identity":
        if not uri:
            raise cls.DoesNotExist("No actor_uri provided")
        try:
            identity = cls.objects.get(actor_uri=uri)
            # A peer may go on addressing an actor by a URI we since learned
            # is a second name for another row. One hop only: a merge resolves
            # its own target first, so a chain never forms.
            return identity.canonical or identity
        except cls.DoesNotExist:
            if create:
                if transient:
                    # Some code (like inbox fetching) doesn't need this saved
                    # to the DB until the fetch succeeds
                    return cls(actor_uri=uri, local=False)
                else:
                    # parallelism may cause another simultaneous worker thread
                    # to try to create the same identity - so use database level
                    # constructs to avoid an integrity error
                    identity, created = cls.objects.update_or_create(
                        actor_uri=uri, local=False
                    )
                    return identity
            else:
                raise cls.DoesNotExist(f"No identity found with actor_uri {uri}")

    ### Dynamic properties ###

    @property
    def resolved(self) -> "Identity":
        """
        This identity, or the one it turned out to be a second URI for.

        A client holds the numeric id it was given, which may be one a merge
        has since emptied, and acting on that row would report success while
        doing nothing the actor ever sees.
        """
        return self.canonical or self

    def is_actor_uri(self, uri: str) -> bool:
        """
        Whether this identity is the actor named by a URI.

        A peer that knows the actor by one of its other URIs names that one in
        the activities it sends, so comparing against actor_uri alone rejects
        the actor's own deletes and undoes.
        """
        if not uri:
            return False
        if uri == self.actor_uri:
            return True
        return self.alias_identities.filter(actor_uri=uri).exists()

    @property
    def name_or_handle(self):
        return self.name or self.handle

    @cached_property
    def html_name_or_handle(self):
        """
        Return the name_or_handle with any HTML substitutions made
        """
        return ContentRenderer(local=True).render_identity_data(
            self.name_or_handle, self, strip=True
        )

    @property
    def handle(self):
        u = self.username or "-invalid-user-"
        d = self.domain_id or self.actor_domain or "domain.invalid"
        return f"{u}@{d}"

    @property
    def uri_domain(self):
        return self.domain.uri_domain if self.domain else self.actor_domain

    @property
    def actor_domain(self):
        return self.actor_uri.split("://")[1].split("/")[0].lower()

    @property
    def data_age(self) -> float:
        """
        How old our copy of this data is, in seconds
        """
        if self.local:
            return 0
        if self.fetched is None:
            return 10000000000
        return (timezone.now() - self.fetched).total_seconds()

    @property
    def outdated(self) -> bool:
        # TODO: Setting
        return self.data_age > 60 * 24 * 24

    @property
    def blocked(self) -> bool:
        return self.restriction == self.Restriction.blocked

    @property
    def limited(self) -> bool:
        return self.restriction == self.Restriction.limited

    @property
    def is_group(self) -> bool:
        return self.actor_type == "group"

    def has_local_follower(self) -> bool:
        from users.models import FollowStates

        return self.inbound_follows.filter(
            state__in=FollowStates.group_active(), source__local=True
        ).exists()

    def queue_outbox_backfill(self) -> None:
        """
        Asks for the threads a remote group announced before we followed it.
        """
        if self.local or not self.is_group or not self.outbox_uri:
            return
        if not self.has_local_follower():
            return
        InboxMessage.create_internal({"type": "FetchGroupOutbox", "identity": self.pk})

    ### ActivityPub (outbound) ###

    def to_webfinger(self):
        aliases = [self.absolute_profile_uri()]

        actor_links = []

        if self.restriction != Identity.Restriction.blocked:
            # Blocked users don't get a profile page
            actor_links.append(
                {
                    "rel": "http://webfinger.net/rel/profile-page",
                    "type": "text/html",
                    "href": self.absolute_profile_uri(),
                },
            )

        # TODO: How to handle Restriction.limited and Restriction.blocked?
        #       Exposing the activity+json will allow migrating off server
        actor_links.extend(
            [
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": self.actor_uri,
                }
            ]
        )

        return {
            "subject": f"acct:{self.handle}",
            "aliases": aliases,
            "links": actor_links,
        }

    @property
    def upcoming_events_uri(self) -> str:
        """The FEP-8a8e collection of the events to come of a local identity."""
        return self.actor_uri + "collections/events/"

    def to_ap(self):
        from activities.models import Emoji

        self.ensure_uris()
        response = {
            "id": self.actor_uri,
            "type": "Tombstone" if self.deleted else self.actor_type.title(),
            "inbox": self.inbox_uri,
            "outbox": self.outbox_uri,
            "featured": self.featured_collection_uri,
            "featuredTags": self.featured_tags_uri,
            "followers": self.followers_uri,
            "following": self.following_uri,
            "preferredUsername": self.username,
            "publicKey": {
                "id": self.public_key_id,
                "owner": self.actor_uri,
                "publicKeyPem": self.public_key,
            },
            "published": self.created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "url": self.absolute_profile_uri(),
            "toot:discoverable": self.discoverable,
            "toot:indexable": self.indexable,
        }
        if self.local:
            response["upcomingEvents"] = self.upcoming_events_uri
            # FEP-7aa9: consent to being listed in someone's featured
            # collection ("collection" / starter pack) follows the discovery
            # setting. Refusal is spelled as the actor's own id rather than an
            # empty list, which would vanish under JSON-LD canonicalisation.
            response["interactionPolicy"] = {
                "canFeature": {
                    "automaticApproval": [
                        "as:Public" if self.discoverable else self.actor_uri
                    ],
                }
            }
        if self.name:
            response["name"] = self.name
        if self.summary:
            response["summary"] = self.summary
        if self.icon:
            response["icon"] = {
                "type": "Image",
                "mediaType": media_type_from_filename(self.icon.name),
                "url": self.icon.url,
            }
        elif self.icon_uri:
            response["icon"] = {
                "type": "Image",
                "mediaType": media_type_from_filename(self.icon_uri),
                "url": self.icon_uri,
            }
        elif self.local and not self.deleted:
            response["icon"] = {
                "type": "Image",
                "mediaType": "image/png",
                "url": AutoAbsoluteUrl("/s/img/avatar.png").absolute,
            }
        if self.image:
            response["image"] = {
                "type": "Image",
                "mediaType": media_type_from_filename(self.image.name),
                "url": self.image.url,
            }
        if self.shared_inbox_uri:
            response["endpoints"] = {
                "sharedInbox": self.shared_inbox_uri,
            }
        if self.metadata:
            response["attachment"] = [
                {
                    "type": "PropertyValue",
                    "name": FediverseHtmlParser(item["name"]).plain_text,
                    "value": FediverseHtmlParser(item["value"]).html,
                }
                for item in self.metadata
            ]
        if self.aliases:
            response["alsoKnownAs"] = self.aliases
        if self.has_moved() and self.aliases:
            response["copiedTo"] = self.aliases[0]
        # Emoji
        emojis = Emoji.emojis_from_content(
            (self.name or "") + " " + (self.summary or ""), None
        )
        if emojis:
            response["tag"] = []
            for emoji in emojis:
                response["tag"].append(emoji.to_ap_tag())
        # Attribution (TODO: user setting for domains allowed to attribute content)
        if self.domain_id:
            response["attributionDomains"] = [self.domain_id]
        return response

    def to_ap_tag(self):
        """
        Return this Identity as an ActivityPub Tag
        """
        return {
            "href": self.actor_uri,
            "name": "@" + self.handle,
            "type": "Mention",
        }

    def to_update_ap(self):
        """
        Returns the AP JSON to update this object
        """
        object = self.to_ap()
        return {
            "type": "Update",
            "id": f"{self.actor_uri}#updates/{int(self.updated.timestamp())}",
            "actor": self.actor_uri,
            "object": object,
        }

    def to_delete_ap(self):
        """
        Returns the AP JSON to delete this object
        """
        object = self.to_ap()
        return {
            "type": "Delete",
            "id": f"{self.actor_uri}#deletes/{int(self.updated.timestamp())}",
            "actor": self.actor_uri,
            "object": object,
        }

    def to_move_ap(self):
        """
        Return AP JSON for move, see fep-7628
        """
        return {
            "type": "Move",
            "id": f"{self.actor_uri}#moves/{int(self.updated.timestamp())}",
            "actor": self.actor_uri,
            "object": self.actor_uri,
            "target": self.aliases[0],
        }

    ### ActivityPub (inbound) ###

    @classmethod
    def handle_update_ap(cls, data):
        """
        Takes an incoming update.person message and just forces us to add it
        to our fetch queue (don't want to bother with two load paths right now)
        """
        # Find by actor
        try:
            actor = cls.by_actor_uri(data["actor"])
            actor.transition_perform(IdentityStates.outdated)
        except cls.DoesNotExist:
            pass

    @classmethod
    def handle_delete_ap(cls, data):
        """
        Takes an incoming update.person message and just forces us to add it
        to our fetch queue (don't want to bother with two load paths right now)
        """
        # Assert that the actor matches the object
        if data["actor"] != data["object"]:
            raise ActorMismatchError(
                f"Actor {data['actor']} trying to delete identity {data['object']}"
            )
        # Find by actor
        try:
            actor = cls.by_actor_uri(data["actor"])
            settings.NEODB_MQ.enqueue("takahe.ap_handlers.identity_deleted", actor.pk)
            actor.delete()
        except cls.DoesNotExist:
            pass

    @classmethod
    def handle_feature_request_ap(cls, data):
        """
        Handles an incoming FeatureRequest (FEP-7aa9), i.e. someone asking to
        list this identity in their featured collection ("collection" on
        Mastodon). Auto-accepts for discoverable identities, rejects otherwise.

        The requester is `actor`, which the inbox fills in from the signer of
        the delivery: on the wire a FeatureRequest carries only `object` and
        `instrument`, its requester being implicitly the owner of that
        collection (see IMPLICIT_ACTOR_TYPES in users.views.activitypub).
        """
        from users.models import Block, FeatureAuthorization

        actor_uri = data.get("actor")
        object_uri = get_str_or_id(data.get("object"))
        collection_uri = get_str_or_id(data.get("instrument"))
        if not actor_uri or not object_uri or not collection_uri:
            logger.warning(
                "Ignoring FeatureRequest %s: needs actor, object and instrument",
                data.get("id"),
            )
            return
        # the requester's server mints the request and the collection; a
        # stamp names the collection, so it has to be the requester's
        actor_host = urlparse(actor_uri).hostname
        request_uri = data.get("id")
        if urlparse(collection_uri).hostname != actor_host or (
            isinstance(request_uri, str)
            and urlparse(request_uri).hostname != actor_host
        ):
            logger.warning(
                "Ignoring FeatureRequest %s: not on the host of %s",
                request_uri,
                actor_uri,
            )
            return
        try:
            identity = cls.by_actor_uri(object_uri)
        except cls.DoesNotExist:
            return
        if not identity.local or identity.deleted or identity.blocked:
            return
        try:
            requester = cls.by_actor_uri(actor_uri, create=True)
        except cls.DoesNotExist:
            return
        if not requester.inbox_uri:
            requester.fetch_actor()
        if not requester.inbox_uri:
            logger.warning("No inbox to answer FeatureRequest from %s", actor_uri)
            return
        if identity.discoverable and not Block.exists_between(identity, requester):
            auth = FeatureAuthorization.objects.create(
                identity=identity,
                collection_uri=collection_uri,
                request_uri=data.get("id"),
            )
            reply = {
                "type": "Accept",
                "id": f"{identity.actor_uri}#accept-{Snowflake.generate_identity()}",
                "actor": identity.actor_uri,
                "to": actor_uri,
                "object": data.get("id", actor_uri),
                "result": auth.to_ap(),
            }
        else:
            reply = {
                "type": "Reject",
                "id": f"{identity.actor_uri}#reject-{Snowflake.generate_identity()}",
                "actor": identity.actor_uri,
                "to": actor_uri,
                "object": data.get("id", actor_uri),
            }
        try:
            identity.signed_request(
                method="post",
                uri=requester.inbox_uri,
                body=canonicalise(reply),
            )
        except Exception as e:
            logger.warning("Error answering FeatureRequest: %s", e)

    ### Deletion ###

    def mark_deleted(self):
        """
        Marks the identity and all of its related content as deleted.
        """
        from api.models import Authorization, Token

        # Remove all login tokens
        Authorization.objects.filter(identity=self).delete()
        Token.objects.filter(identity=self).delete()
        # Remove all users from ourselves and mark deletion date. A login
        # left with no identity at all is still a usable login, so close it
        # here; one that still holds another identity is left alone. This
        # must run before the unlink, which empties the relation.
        for user in self.users.all():
            if not user.identities.exclude(pk=self.pk).exists():
                user.deleted = True
                user.save(update_fields=["deleted"])
        self.users.set([])
        self.deleted = timezone.now()
        self.save()
        # Move ourselves to deleted
        self.transition_perform(IdentityStates.deleted)
        settings.NEODB_MQ.enqueue("takahe.ap_handlers.identity_deleted", self.pk)

    ### Actor/Webfinger fetching ###

    @classmethod
    def fetch_webfinger_url(cls, domain: str):
        """
        Given a domain (hostname), returns the correct webfinger URL to use
        based on probing host-meta.
        """
        with httpx.Client(
            timeout=settings.SETUP.REMOTE_TIMEOUT,
            headers={"User-Agent": settings.TAKAHE_USER_AGENT},
            event_hooks={"request": [check_url_safety]},
        ) as client:
            try:
                response = client.get(
                    f"https://{domain}/.well-known/host-meta",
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
            except httpx.RequestError, SSRFAttemptError, etree.ParseError:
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
        except ssl.SSLCertVerificationError, SSRFAttemptError:
            return None, None

        # Go make a Webfinger request
        with httpx.Client(
            timeout=settings.SETUP.REMOTE_TIMEOUT,
            headers={"User-Agent": settings.TAKAHE_USER_AGENT},
            event_hooks={"request": [check_url_safety]},
        ) as client:
            try:
                response = client.get(
                    webfinger_url.format(uri=f"acct:{handle}"),
                    follow_redirects=True,
                    headers={"Accept": "application/json"},
                )
                response.raise_for_status()
            except (
                httpx.HTTPError,
                ssl.SSLCertVerificationError,
                SSRFAttemptError,
            ) as ex:
                response = getattr(ex, "response", None)
                if isinstance(ex, httpx.TimeoutException) or (
                    response and response.status_code in [408, 429, 504]
                ):
                    raise TryAgainLater() from ex
                elif (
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
            data = clean_json(response.json())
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
        except KeyError, AttributeError:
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
        not be checked.

        A server speaks only for its own domain. A subject on another domain is
        taken only once that domain's own WebFinger names the same actor, as
        Mastodon does; otherwise any server could claim a handle on a domain
        it does not run, and with it that domain's blocks.
        """
        parts = subject.split("@")
        if len(parts) != 2 or not parts[0]:
            return None
        claimed_domain = parts[1].lower()
        if claimed_domain == queried.split("@")[-1].lower():
            return True
        if not Domain.is_valid_domain(claimed_domain):
            return False
        claimed = Domain.get_domain(claimed_domain)
        if claimed and claimed.local:
            return False
        # every refresh of a split-domain actor would repeat these requests
        digest = hashlib.sha256(f"{actor_uri}\n{subject.lower()}".encode()).hexdigest()
        cache_key = f"webfinger_confirm:{digest}"
        cached = cache.get(cache_key)
        if isinstance(cached, bool):
            return cached
        try:
            confirmed_actor, confirmed_subject = cls.fetch_webfinger(subject)
        except TryAgainLater, ValueError:
            return None
        if confirmed_actor is None:
            return None
        confirmed = (
            confirmed_actor == actor_uri
            and (confirmed_subject or "").lower() == subject.lower()
        )
        cache.set(
            cache_key,
            confirmed,
            WEBFINGER_CONFIRMED_TTL if confirmed else WEBFINGER_REFUTED_TTL,
        )
        return confirmed

    @classmethod
    def fetch_collection(cls, client: httpx.Client, uri: str) -> tuple[int, list[dict]]:
        try:
            response = client.get(
                uri,
                follow_redirects=True,
                headers={"Accept": "application/activity+json"},
            )
            response.raise_for_status()
        except SSRFAttemptError:
            logger.info("Collection %s blocked as non-public", uri)
            return 0, []
        except (httpx.HTTPError, ssl.SSLCertVerificationError) as ex:
            response = getattr(ex, "response", None)
            if isinstance(ex, httpx.TimeoutException) or (
                response and response.status_code in [408, 429, 504]
            ):
                raise TryAgainLater() from ex
            elif (
                response
                and response.status_code < 500
                and response.status_code not in [401, 403, 404, 406, 410]
            ):
                logger.warning(
                    f"Error fetching collection {uri} {response.status_code}"
                )
            return 0, []

        try:
            json_data = json_from_response(response)
            data = canonicalise(json_data, include_security=True, outbound=False)
            total = data.get("totalItems", 0)
            # canonicalise seems to turn single-item `items` list into a dict?? gross
            if value := data.get("orderedItems"):
                items = list(reversed(value)) if isinstance(value, list) else [value]
            elif value := data.get("items"):
                items = value if isinstance(value, list) else [value]
            else:
                items = []
            return total, items
        except ValueError:
            logger.info(
                f"JSON parse error fetching collection {uri} {response.content}"
            )
            return 0, []

    @classmethod
    def fetch_pinned_post_uris(cls, client: httpx.Client, uri: str) -> list[str]:
        """
        Fetch an identity's featured collection (pins).
        """
        total, items = cls.fetch_collection(client, uri)
        ids = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "Note":
                ids.append(item["id"])
        return ids

    @classmethod
    def fetch_featured_tags(cls, client: httpx.Client, uri: str) -> list[str]:
        """
        Fetch an identity's featured tags.
        """
        total, items = cls.fetch_collection(client, uri)
        names = []
        for item in items:
            if not isinstance(item, dict):
                continue
            if item["type"] == "Hashtag":
                if name := item.get("name"):
                    names.append(name.lstrip("#"))
        return names

    def fetch_actor(self) -> bool:
        """
        Fetches the user's actor information, as well as their domain from
        webfinger if it's available.
        """
        from activities.models import Emoji

        if self.local:
            raise ValueError("Cannot fetch local identities")
        if self.canonical_id:
            # This row is a second URI for an actor stored elsewhere. Asking
            # the retired endpoint gains nothing and a 410 there would delete
            # the row, taking the mapping with it.
            return False
        if (self.actor_uri or "").lower().split(":")[0] not in ["http", "https"]:
            return False
        try:
            response = SystemActor().signed_request(
                method="get",
                uri=self.actor_uri,
            )
        except httpx.TimeoutException:
            raise TryAgainLater()
        except httpx.RequestError, ssl.SSLCertVerificationError, SSRFAttemptError:
            return False
        content_type = response.headers.get("content-type")
        if content_type and "html" in content_type:
            # Some servers don't properly handle "application/activity+json"
            return False
        status_code = response.status_code
        if status_code >= 400:
            if status_code in [408, 429, 504]:
                raise TryAgainLater()
            if status_code == 410 and self.pk:
                # Their account got deleted, so let's do the same. neodb must
                # hear of it as it does for a Delete, or the identity's pieces
                # stay visible with no takahe row behind them.
                settings.NEODB_MQ.enqueue(
                    "takahe.ap_handlers.identity_deleted", self.pk
                )
                Identity.objects.filter(pk=self.pk).delete()
            if status_code < 500 and status_code not in [401, 403, 404, 406, 410]:
                logger.info(
                    "Client error fetching actor: %d %s", status_code, self.actor_uri
                )
            return False
        try:
            json_data = json_from_response(response)
            document = canonicalise(json_data, include_security=True)
        except ValueError, JsonLdError:
            # servers with empty or invalid responses are inevitable
            logger.info(
                "Invalid response fetching actor %s",
                self.actor_uri,
                extra={
                    "content": response.content,
                },
            )
            return False
        if "type" not in document:
            return False
        # The guards below decide whether this document may take a handle, so
        # neither may disturb the handle a row already holds: it was fetched
        # successfully before they existed, and refusing or rewriting it would
        # strand a working identity in connection_issue. Repairing those rows
        # is a migration's job, not a read path's.
        stored_username = self.username
        stored_domain_id = self.domain_id
        unclaimed = not stored_username
        # An actor that names a different id is an alias of that actor, not
        # this row. Several servers publish one actor under several paths, and
        # the actor GET follows redirects, so actor_uri can be left pointing at
        # the alias. Storing it anyway lets the alias take the handle over the
        # canonical row, which then cannot be saved at all and strands its
        # posts under a handle-less author.
        document_id = document.get("id")
        if unclaimed and isinstance(document_id, str) and document_id != self.actor_uri:
            logger.info(
                "Actor %s identifies as %s, not storing it as a separate identity",
                self.actor_uri,
                document_id,
            )
            return False
        # Compare the normalised username, so a list/language-wrapped value
        # that decodes to the stored one doesn't look like a change
        username = _remote_text(document.get("preferredUsername"))
        if username and not _plausible_username(username):
            logger.info(
                "Actor %s has an unusable preferredUsername, not storing it",
                self.actor_uri,
            )
            return False
        _neodb_sync = self.username != username
        self.name = _remote_text(document.get("name"))
        # "url" may be a bare URI, an embedded Link, or an array of either
        # (some servers advertise http/ipns/hyper/bittorrent alternates), so
        # prefer the HTML permalink and ignore transports a browser can't
        # follow. Lemmy and some other implementations omit it entirely (the
        # actor id is the web profile), so fall back to actor_uri, which
        # fetch_actor already required to be http(s), keeping the link set.
        profile_uri, _ = get_ap_link(
            document.get("url"), preferred_media_type="text/html"
        )
        if not (profile_uri or "").startswith(("http://", "https://")):
            profile_uri = None
        self.profile_uri = _remote_uri(profile_uri) or self.actor_uri
        self.inbox_uri = _remote_uri(document.get("inbox"))
        self.outbox_uri = _remote_uri(document.get("outbox"))
        self.followers_uri = _remote_uri(document.get("followers"))
        self.following_uri = _remote_uri(document.get("following"))
        self.featured_collection_uri = _remote_uri(document.get("featured"))
        self.featured_tags_uri = _remote_uri(document.get("featuredTags"))
        # JSON-LD allows a list of types (e.g. ["Person", "foaf:Person"])
        self.actor_type = (
            get_first_concrete_type(document["type"], preferred=self.ACTOR_TYPES)
            or "person"
        )
        self.shared_inbox_uri = _remote_uri(
            document.get("endpoints", {}).get("sharedInbox")
        )
        self.summary = document.get("summary")
        self.username = username
        self.manually_approves_followers = document.get("manuallyApprovesFollowers")
        self.public_key = document.get("publicKey", {}).get("publicKeyPem")
        self.public_key_id = document.get("publicKey", {}).get("id")
        # Sometimes the public key PEM is in a language construct?
        if isinstance(self.public_key, dict):
            self.public_key = self.public_key["@value"]
        self.icon_uri = get_first_image_url(document.get("icon", None))
        self.image_uri = get_first_image_url(document.get("image", None))
        self.discoverable = _toot_flag(document, "discoverable", True)
        self.indexable = _toot_flag(document, "indexable", False)
        # Profile links/metadata
        self.metadata = []
        self.aliases = document.get("alsoKnownAs")
        for attachment in get_list(document, "attachment"):
            if (
                attachment.get("type") == "PropertyValue"
                and "name" in attachment
                and "value" in attachment
            ):
                self.metadata.append(
                    {
                        "name": attachment["name"],
                        "value": FediverseHtmlParser(attachment["value"]).html,
                    }
                )
        # Now go do webfinger with that info to see if we can get a canonical domain
        actor_url_parts = urlparse(self.actor_uri)
        if not actor_url_parts.hostname:
            return False
        # A remote row cannot live on one of our own domains: the Domain row
        # there is local, so get_remote_domain() would fail to insert it
        host_domain = Domain.get_domain(actor_url_parts.hostname)
        if host_domain and host_domain.local:
            return False
        self.domain = Domain.get_remote_domain(actor_url_parts.hostname)
        if self.username:
            queried = f"{self.username}@{actor_url_parts.hostname}"
            try:
                webfinger_actor, webfinger_handle = self.fetch_webfinger(queried)
                confirmed = (
                    self.confirm_webfinger_handle(
                        self.actor_uri, queried, webfinger_handle
                    )
                    if webfinger_handle and webfinger_actor == self.actor_uri
                    else None
                )
                if webfinger_handle and webfinger_actor != self.actor_uri:
                    # WebFinger answered for a different actor, so the handle
                    # it reports is that actor's, not ours. Never move this row
                    # onto it: keep the handle the row already holds, or the
                    # one derived from the actor's own host when it holds none
                    # yet, as Mastodon and Pleroma do. Keeping rather than
                    # skipping the check leaves rows stored before this guard
                    # untouched and still verifies every later refresh.
                    if stored_username and stored_domain_id:
                        self.username = stored_username
                        self.domain = Domain.get_remote_domain(stored_domain_id)
                    logger.info(
                        "WebFinger for %s points at %s, keeping %s@%s",
                        self.actor_uri,
                        webfinger_actor,
                        self.username,
                        self.domain_id,
                    )
                elif confirmed:
                    webfinger_username, webfinger_domain = webfinger_handle.split("@")
                    self.username = webfinger_username
                    self.domain = Domain.get_remote_domain(webfinger_domain)
                elif webfinger_handle:
                    # The subject names a domain that does not vouch for this
                    # actor. Refuted, it falls back to the host handle; merely
                    # unchecked, a row keeps the handle it already holds.
                    if confirmed is None and stored_username and stored_domain_id:
                        self.username = stored_username
                        self.domain = Domain.get_remote_domain(stored_domain_id)
                    logger.info(
                        "WebFinger subject %s for %s not confirmed, keeping %s@%s",
                        webfinger_handle,
                        self.actor_uri,
                        self.username,
                        self.domain_id,
                    )
            except TryAgainLater:
                # continue with original domain when webfinger times out
                logger.info("WebFinger timed out: %s", self.actor_uri)
                pass
            except ValueError as exc:
                logger.info(
                    "Can't parse WebFinger: %s %s",
                    exc.args[0],
                    self.actor_uri,
                    exc_info=exc,
                )
                return False
        # Emojis (we need the domain so we do them here)
        for tag in get_list(document, "tag"):
            if tag["type"].lower() in ["toot:emoji", "emoji"]:
                try:
                    Emoji.by_ap_tag(self.domain, tag, create=True)
                except KeyError, ValueError:
                    pass
        # Mark as fetched
        self.fetched = timezone.now()
        # Update the post stats
        self.calculate_stats(save=False)
        try:
            with transaction.atomic():
                # if we don't wrap this in its own transaction, the exception
                # handler is guaranteed to fail
                self.save()
        except IntegrityError as e:
            # See if we can fetch a PK and save there
            if self.pk is None:
                try:
                    other_row = Identity.objects.get(actor_uri=self.actor_uri)
                except Identity.DoesNotExist:
                    raise ValueError(
                        f"Could not save Identity at end of actor fetch: {e}"
                    )
                self.pk: int | None = other_row.pk
                with transaction.atomic():
                    self.save()
            else:
                # An existing row cannot take the handle it just fetched,
                # because another row already holds it: an alias actor_uri for
                # an actor already stored, or two actors the unique constraint
                # on (username, domain) cannot both hold, such as a Lemmy user
                # and a community of the same name. The save is lost either
                # way, so report the failure instead of continuing as if the
                # row now held the fetched values.
                other_row = (
                    Identity.objects.filter(username=self.username, domain=self.domain)
                    .exclude(pk=self.pk)
                    .first()
                )
                logger.info(
                    "Cannot save actor %s as %s@%s, already held by %s: %s",
                    self.actor_uri,
                    self.username,
                    self.domain_id,
                    other_row.actor_uri if other_row else "?",
                    e,
                )
                return False

        # Fetch featured tags, posts, counts in a followup task
        InboxMessage.create_internal(
            {
                "type": "SyncActor",
                "identity": self.pk,
            }
        )

        if _neodb_sync:
            settings.NEODB_MQ.enqueue("takahe.ap_handlers.identity_fetched", self.id)
        return True

    ### OpenGraph API ###

    def to_opengraph_dict(self) -> dict:
        return {
            "og:title": f"{self.name} (@{self.handle})",
            "og:type": "profile",
            "og:description": self.summary,
            "og:profile:username": self.handle,
            "og:image:url": self.local_icon_url().absolute,
            "og:image:height": 85,
            "og:image:width": 85,
        }

    ### Mastodon Client API ###

    def to_mastodon_mention_json(self):
        return {
            "id": str(self.pk),
            "username": self.username or "",
            "url": self.absolute_profile_uri() or self.actor_uri or "",
            "acct": self.handle or "",
        }

    def to_mastodon_json(self, source=False):
        from activities.models import Emoji, Post

        header_image = self.local_image_url()
        missing = StaticAbsoluteUrl("img/missing.png").absolute

        metadata_value_text = (
            " ".join([m["value"] for m in self.metadata]) if self.metadata else ""
        )
        emojis = Emoji.emojis_from_content(
            f"{self.name} {self.summary} {metadata_value_text}", self.domain
        )
        renderer = ContentRenderer(local=False)
        stats = self.stats or {}
        result = {
            "id": str(self.pk),
            "username": self.username or "",
            "acct": self.username if source else self.handle,
            "url": self.absolute_profile_uri() or "",
            "uri": self.actor_uri or "",
            "display_name": self.name or "",
            "note": self.summary or "",
            "avatar": self.local_icon_url().absolute,
            "avatar_static": self.local_icon_url().absolute,
            "header": header_image.absolute if header_image else missing,
            "header_static": header_image.absolute if header_image else missing,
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
            "last_status_at": stats.get("last_status_at"),
            "statuses_count": stats.get("statuses_count", 0),
            "followers_count": stats.get("followers_count", 0),
            "following_count": stats.get("following_count", 0),
            "hide_collections": not self.config_identity.visible_follows,
        }
        if source:
            privacy_map = {
                Post.Visibilities.public: "public",
                Post.Visibilities.unlisted: "unlisted",
                Post.Visibilities.local_only: "unlisted",
                Post.Visibilities.followers: "private",
                Post.Visibilities.mentioned: "direct",
            }
            result["source"] = {
                "note": FediverseHtmlParser(self.summary).plain_text
                if self.summary
                else "",
                "fields": (
                    [
                        {
                            "name": m["name"],
                            "value": FediverseHtmlParser(m["value"]).plain_text,
                            "verified_at": None,
                        }
                        for m in self.metadata
                    ]
                    if self.metadata
                    else []
                ),
                "privacy": privacy_map[self.config_identity.default_post_visibility],
                "sensitive": False,
                "language": "unk",
                "follow_requests_count": 0,
            }
        return result

    ### Cryptography ###

    def signed_request(
        self,
        method: Literal["get", "post"],
        uri: str,
        body: dict | None = None,
    ):
        """
        Performs a signed request on behalf of the System Actor.
        """
        return HttpSignature.signed_request(
            method=method,
            uri=uri,
            body=body,
            private_key=self.private_key,
            key_id=self.public_key_id,
        )

    def generate_keypair(self):
        if not self.local:
            raise ValueError("Cannot generate keypair for remote user")
        self.private_key, self.public_key = RsaKeys.generate_keypair()
        self.public_key_id = self.actor_uri + "#main-key"
        self.save()

    ### Config ###

    @cached_property
    def config_identity(self) -> Config.IdentityOptions:
        return Config.load_identity(self)

    @classmethod
    def prime_config_identity(cls, identities: Iterable["Identity | None"]) -> None:
        """
        Fills config_identity on every instance with one query, as rows from
        select_related are separate instances even for the same identity.
        """
        pending = [
            i
            for i in identities
            if i is not None and "config_identity" not in i.__dict__
        ]
        if not pending:
            return
        options = Config.load_identities(i.pk for i in pending)
        for identity in pending:
            identity.__dict__["config_identity"] = options[identity.pk]


@receiver(post_save, sender=Identity)
def _neodb_identity_handler(sender, instance: Identity, created: bool, **kwargs):
    if created and not instance.local and instance.username:
        settings.NEODB_MQ.enqueue("takahe.ap_handlers.identity_fetched", instance.id)
