import logging
from functools import cached_property
from typing import TYPE_CHECKING, Self, overload

from django.conf import settings
from django.db import models
from django.db.models.functions import Upper
from django.utils import timezone

from common.models import SiteConfig
from mastodon.models.mastodon import MastodonAccount
from takahe.models import Identity as TakaheIdentity
from takahe.utils import Takahe

from .preference import Preference
from .user import User

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from catalog.models import VerifiedCreator


class APIdentity(models.Model):
    """
    An identity/actor in ActivityPub service.

    This model is used as 1:1 mapping to Takahe Identity Model
    """

    if TYPE_CHECKING:
        verified_works: "models.QuerySet[VerifiedCreator]"
    user: User
    user_id: int
    user = models.OneToOneField(  # pyrefly: ignore[bad-assignment]
        User, models.SET_NULL, related_name="identity", null=True
    )
    local = models.BooleanField()
    username = models.CharField(max_length=500, blank=True, null=True)
    domain_name = models.CharField(max_length=500, blank=True, null=True)
    deleted = models.DateTimeField(null=True, blank=True)
    anonymous_viewable = models.BooleanField(null=False, default=True)

    class Meta:
        indexes = [
            models.Index(fields=["local", "username"]),
            models.Index(fields=["domain_name", "username"]),
            # Backs the case-insensitive local handle lookup in get_by_handle().
            models.Index(
                Upper("username"),
                condition=models.Q(local=True, deleted__isnull=True),
                name="ix_apidentity_local_uname_ci",
            ),
            # Backs the case-insensitive remote handle lookup in get_remote().
            models.Index(
                Upper("username"),
                Upper("domain_name"),
                condition=models.Q(deleted__isnull=True),
                name="ix_apidentity_handle_ci",
            ),
        ]

    def __str__(self):
        return f"{self.pk}:{self.username}@{self.domain_name}"

    @overload
    @classmethod
    def from_takahe(cls, t: TakaheIdentity) -> Self: ...

    @overload
    @classmethod
    def from_takahe(cls, t: TakaheIdentity | None) -> Self | None: ...

    @classmethod
    def from_takahe(cls, t: TakaheIdentity | None) -> Self | None:
        if not t:
            return None
        i = cls.objects.get_or_create(
            pk=t.pk,
            defaults={
                "username": t.username,
                "domain_name": t.domain_id,
                "local": t.local,
                "deleted": t.deleted,
            },
        )[0]
        return i

    @cached_property
    def takahe_identity(self):
        return Takahe.get_identity(self.pk)

    @classmethod
    def by_takahe_identity(cls, identity) -> Self | None:
        if not identity:
            return None
        return cls.objects.filter(
            pk=identity.pk,
        ).first()

    @property
    def is_active(self) -> bool:
        if self.user:
            return self.user.is_active
        if self.deleted:
            return False
        # takahe drops the row of a remote actor that went 410 before neodb
        # clears this one, so a missing row is an identity on its way out
        try:
            return self.takahe_identity.deleted is None
        except TakaheIdentity.DoesNotExist:
            return False

    @staticmethod
    def active_q() -> models.Q:
        return models.Q(user__isnull=False, user__is_active=True) | models.Q(
            user__isnull=True, deleted__isnull=True
        )

    @property
    def actor_type(self):
        return self.takahe_identity.actor_type

    @property
    def is_person(self):
        return self.takahe_identity.actor_type in ("person", "", None)

    @property
    def is_group(self):
        return self.takahe_identity.actor_type == "group"

    @property
    def is_bot(self):
        return self.takahe_identity.actor_type in ["application", "service"]

    @property
    def name(self):
        return self.takahe_identity.name

    @property
    def discoverable(self):
        return self.takahe_identity.discoverable

    @property
    def locked(self):
        return self.takahe_identity.manually_approves_followers

    @property
    def actor_uri(self):
        return self.takahe_identity.actor_uri

    @property
    def icon_uri(self):
        return self.takahe_identity.icon_uri

    @property
    def profile_uri(self):
        # Some implementations (e.g. Lemmy) don't provide a separate web
        # profile url; the actor uri is the web profile. Fall back to it so
        # already-fetched identities aren't left with an empty link.
        return self.takahe_identity.profile_uri or self.takahe_identity.actor_uri

    @cached_property
    def display_name(self):
        # a row-less identity is on its way out (see is_active), but lists
        # still serialize it until neodb clears it
        try:
            return self.takahe_identity.name or self.username
        except TakaheIdentity.DoesNotExist:
            return self.username

    @cached_property
    def summary(self):
        return self.takahe_identity.summary or ""

    @property
    def safe_metadata(self):
        return self.takahe_identity.safe_metadata

    @property
    def safe_summary(self):
        return self.takahe_identity.safe_summary

    @property
    def avatar(self):
        try:
            identity = self.takahe_identity
        except TakaheIdentity.DoesNotExist:
            return SiteConfig.system.user_icon
        if self.local:
            return (
                identity.icon.url
                if identity.icon
                else identity.icon_uri or SiteConfig.system.user_icon
            )
        elif identity.icon_uri:
            return f"/proxy/identity_icon/{self.pk}/"
        else:
            # Remote identity without an avatar: the icon proxy would 404, so
            # fall back to the default user icon instead of a broken image.
            return SiteConfig.system.user_icon

    @property
    def url(self):
        return f"/users/{self.handle}/" if self.local else f"/users/@{self.handle}/"

    @property
    def preference(self):
        return self.user.preference if self.user else Preference()

    @property
    def full_handle(self):
        return f"{self.username}@{self.domain_name}"

    @property
    def handle(self):
        if self.local:
            return self.username
        else:
            return f"{self.username}@{self.domain_name}"

    @property
    def restricted(self):
        """a restricted identity can only be viewed and interacted with by themself their followers"""
        return self.takahe_identity.restriction == 2

    @property
    def has_verified_works(self) -> bool:
        from catalog.models import VerifiedCreator

        return self.verified_works.filter(state=VerifiedCreator.State.VERIFIED).exists()

    @property
    def following(self):
        return Takahe.get_following_ids(self.pk)

    @property
    def followers(self):
        return Takahe.get_follower_ids(self.pk)

    @property
    def following_count(self) -> int:
        return Takahe.get_following_count(self.pk)

    @property
    def follower_count(self) -> int:
        return Takahe.get_follower_count(self.pk)

    @property
    def muting(self):
        return Takahe.get_muting_ids(self.pk)

    @property
    def blocking(self):
        return Takahe.get_blocking_ids(self.pk)

    @property
    def following_identities(self):
        return APIdentity.objects.filter(pk__in=self.following)

    @property
    def follower_identities(self):
        return APIdentity.objects.filter(pk__in=self.followers)

    @property
    def muting_identities(self):
        return APIdentity.objects.filter(pk__in=self.muting)

    @property
    def blocking_identities(self):
        return APIdentity.objects.filter(pk__in=self.blocking)

    @property
    def requested_follower_identities(self):
        return APIdentity.objects.filter(pk__in=self.requested_followers)

    @property
    def follow_requesting_identities(self):
        return APIdentity.objects.filter(pk__in=self.following_requests)

    @property
    def rejecting(self):
        return Takahe.get_rejecting_ids(self.pk)

    @property
    def ignoring(self):
        return self.muting + self.rejecting

    def follow(self, target: "APIdentity", force_accept: bool = False):
        Takahe.follow(self.pk, target.pk, force_accept)

    def unfollow(self, target: "APIdentity"):  # this also cancels follow request
        Takahe.unfollow(self.pk, target.pk)

    @property
    def requested_followers(self):
        return Takahe.get_requested_follower_ids(self.pk)

    @property
    def following_requests(self):
        return Takahe.get_following_request_ids(self.pk)

    def accept_follow_request(self, target: "APIdentity"):
        Takahe.accept_follow_request(target.pk, self.pk)

    def reject_follow_request(self, target: "APIdentity"):
        Takahe.reject_follow_request(target.pk, self.pk)

    def block(self, target: "APIdentity"):
        Takahe.block(self.pk, target.pk)

    def unblock(self, target: "APIdentity"):
        Takahe.unblock(self.pk, target.pk)

    def mute(self, target: "APIdentity"):
        Takahe.mute(self.pk, target.pk)

    def unmute(self, target: "APIdentity"):
        Takahe.unmute(self.pk, target.pk)

    def is_rejecting(self, target: "APIdentity"):
        return self != target and (
            target.is_blocked_by(self) or target.is_blocking(self)
        )

    def is_blocking(self, target: "APIdentity"):
        return Takahe.get_is_blocking(self.pk, target.pk)

    def is_blocked_by(self, target: "APIdentity"):
        return Takahe.get_is_blocking(target.pk, self.pk)

    def is_muting(self, target: "APIdentity"):
        return Takahe.get_is_muting(self.pk, target.pk)

    def is_following(self, target: "APIdentity"):
        return Takahe.get_is_following(self.pk, target.pk)

    def is_followed_by(self, target: "APIdentity"):
        return Takahe.get_is_following(target.pk, self.pk)

    def is_requesting(self, target: "APIdentity"):
        return Takahe.get_is_follow_requesting(self.pk, target.pk)

    def is_requested(self, target: "APIdentity"):
        return Takahe.get_is_follow_requesting(target.pk, self.pk)

    @classmethod
    def get_remote(cls, username, domain):
        i = cls.objects.filter(
            username__iexact=username, domain_name__iexact=domain, deleted__isnull=True
        ).first()
        if i:
            if Takahe.get_identity_by_handler(username, domain):
                return i
            else:
                logger.error(f"Identity {i} not found in Takahe.")
                return None
        if domain != settings.SITE_DOMAIN:
            identity = Takahe.get_identity_by_handler(username, domain)
            if identity:
                return Takahe.get_or_create_remote_apidentity(identity)

    @classmethod
    def get_by_linked_handle(cls, handler: str) -> "APIdentity":
        """
        Handler format
        'id@site' - local identity with linked mastodon handle == 'id@site'
        """
        s = handler.split("@")
        if len(s) == 2:
            account = (
                MastodonAccount.objects.select_related("user__identity")
                .filter(handle__iexact=handler)
                .first()
            )
            if not account or not account.user or not account.user.identity:
                raise cls.DoesNotExist(f"Could not resolve identity for {handler}")
            i = account.user.identity
            if i.deleted:
                raise cls.DoesNotExist(f"Identity deleted {handler}")
            return i
        else:
            raise cls.DoesNotExist(f"Identity handle invalid {handler}")

    @classmethod
    def get_by_handle(cls, handler: str, match_linked=False) -> "APIdentity":
        """
        Handler format
        'id' - local identity with username 'id'
        'id@site'
            match_linked = True - local identity with linked mastodon id == 'id@site' (for backward compatibility)
            match_linked = False - remote activitypub identity 'id@site'
        '@id' - local identity with username 'id'
        '@id@site' - remote activitypub identity 'id@site'
        """
        s = handler.split("@")
        sl = len(s)
        if sl == 1 or (sl == 2 and s[0] == ""):
            return cls.objects.get(
                username__iexact=s[0] if sl == 1 else s[1],
                local=True,
                deleted__isnull=True,
            )
        elif sl == 2:
            if match_linked:
                i = cls.get_by_linked_handle(handler)
                return i
            else:
                i = cls.get_remote(s[0], s[1])
                if i:
                    return i
                raise cls.DoesNotExist(f"Identity not found {handler}")
        elif sl == 3 and s[0] == "":
            i = cls.get_remote(s[1], s[2])
            if i:
                return i
            raise cls.DoesNotExist(f"Identity not found {handler}")
        else:
            raise cls.DoesNotExist(f"Identity handle invalid {handler}")

    @cached_property
    def shelf_manager(self):
        from journal.models import ShelfManager

        return ShelfManager(self)

    @cached_property
    def tag_manager(self):
        from journal.models import TagManager

        return TagManager(self)

    def clear(self):
        """delete data for this identity"""
        from journal.models import remove_data_by_identity

        remove_data_by_identity(self)
        if self.user_id:
            # the link of the private calendar feed stops working
            Preference.objects.filter(user_id=self.user_id).update(calendar_token=None)
        Takahe.clear_event_notifications(self.pk)
        self.deleted = timezone.now()
        self.save()
        logger.warning(f"Identity {self} cleared.")
