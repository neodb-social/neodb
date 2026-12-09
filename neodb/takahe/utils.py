import io
import logging
import mimetypes
import re
from collections.abc import Iterable
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar

import django_rq
from blurhash_rs import encode as blurhash_encode
from django.conf import settings
from django.core.cache import cache
from django.core.files import File
from django.core.files.images import ImageFile
from django.core.signing import b62_encode
from django.db.models import Count, Exists, OuterRef, Q, QuerySet, Subquery
from django.utils import timezone
from django.db import connections, transaction
from django.utils.dateparse import parse_datetime
from PIL import Image, ImageOps

from common.event_time import merge_event_changes
from common.models import SiteConfig
from common.validators import is_valid_url

from .models import *

DEV_CONSOLE_CLIENT_ID = "app-00000000000-dev"
DEV_CONSOLE_SCOPES = ["read", "write", "push"]

logger = logging.getLogger(__name__)

# same rule as takahe's Domain.is_valid_domain
_VALID_DOMAIN = re.compile(
    r"^(?:[a-z0-9](?:[a-z0-9-_]{0,61}[a-z0-9])?\.)+[a-z0-9][a-z0-9-_]{0,61}[a-z]$"
)

_PostQS = TypeVar("_PostQS", bound=QuerySet)

if TYPE_CHECKING:
    from users.models import User as NeoUser


class Takahe:
    Visibilities = Post.Visibilities
    # follows that count as accepted for who sees a followers-only post, as
    # takahe's FollowStates.group_accepted
    FOLLOW_ACCEPTED = ["accepting", "accepted"]

    @staticmethod
    def get_domain():
        domain = settings.SITE_INFO["site_domain"]
        d = Domain.objects.filter(domain=domain).first()
        if not d:
            logger.info(f"Creating takahe domain {domain}")
            d = Domain.objects.create(
                domain=domain,
                local=True,
                service_domain=None,
                notes="NeoDB",
                nodeinfo=None,
            )
        return d

    @staticmethod
    def get_node_name_for_domain(d: str):
        # ExternalResource.site_label calls this per rendered Fediverse
        # resource; caching keeps a page of 40 linked items from firing 40
        # identical domain lookups. Sentinel "" means "known to have no name".
        cache_key = f"takahe:node_name:{d}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached or None
        name = ""
        domain = Domain.objects.filter(domain=d).first()
        if domain and domain.nodeinfo:
            name = (domain.nodeinfo.get("metadata") or {}).get("nodeName") or ""
        cache.set(cache_key, name, 600)
        if name:
            return name

    @staticmethod
    def sync_password(u: "NeoUser"):
        user = User.objects.filter(pk=u.pk).first()
        if not user:
            raise ValueError(f"Cannot find takahe user {u}")
        elif user.password != u.password:
            logger.info(f"Updating takahe user {u} password")
            user.password = u.password
            user.save()

    @staticmethod
    def init_identity_for_local_user(u: "NeoUser"):
        """
        When a new local NeoDB user is created,
        create a takahe user with the NeoDB user pk,
        create a takahe identity,
        then create a NeoDB APIdentity with the takahe identity pk.
        """
        from users.models import APIdentity

        logger.info(f"User {u} initialize identity")
        if not u.username:
            logger.warning(f"User {u} has no username")
            return None
        # APIdentity / user writes go to the default db while takahe models
        # go to the takahe db; wrap both so neither side commits alone.
        # not a true two-phase commit: the takahe block commits first, so a
        # failed default-db commit can leave takahe rows behind, but those
        # writes are get-or-create style and a retry reconciles them
        with transaction.atomic(using="default"), transaction.atomic(using="takahe"):
            user = User.objects.filter(pk=u.pk).first()
            handler = "@" + u.username
            if not user:
                logger.info(f"Creating takahe user {u}")
                user = User.objects.create(pk=u.pk, email=handler, password=u.password)
            else:
                if user.email != handler:
                    logger.warning(f"Updating takahe user {u} email to {handler}")
                    user.email = handler
                    user.save()
            domain = Domain.objects.get(domain=settings.SITE_INFO["site_domain"])
            identity = Identity.objects.filter(username=u.username, local=True).first()
            if not identity:
                logger.info(f"Creating takahe identity {u}@{domain}")
                identity = Identity.objects.create(
                    actor_uri=f"https://{domain.uri_domain}/@{u.username}@{domain.domain}/",
                    profile_uri=u.absolute_url,
                    username=u.username,
                    domain=domain,
                    name=u.username,
                    local=True,
                    discoverable=True,
                )
            if not identity.private_key and not identity.public_key:
                identity.generate_keypair()
                identity.ensure_uris()
            if not user.identities.filter(pk=identity.pk).exists():
                user.identities.add(identity)
            apidentity = APIdentity.objects.filter(pk=identity.pk).first()
            if not apidentity:
                logger.info(f"Creating APIdentity for {identity}")
                apidentity = APIdentity.objects.create(
                    user=u,
                    id=identity.pk,
                    local=True,
                    username=u.username,
                    domain_name=domain.domain,
                    deleted=identity.deleted,
                )
            elif apidentity.username != identity.username:
                logger.warning(
                    f"Updating APIdentity {apidentity} username to {identity.username}"
                )
                apidentity.username = identity.username
                apidentity.save()
            if u.identity != apidentity:
                logger.warning(f"Linking user {u} identity to {apidentity}")
                u.identity = apidentity
                u.save(update_fields=["identity"])
            return apidentity

    @staticmethod
    def get_identity_by_handler(username: str, domain: str) -> Identity | None:
        return Identity.objects.filter(
            username__iexact=username, domain__domain__iexact=domain
        ).first()

    @staticmethod
    def resolve_handles(
        handles: Iterable[str], author_pk: int
    ) -> tuple[list[Identity], list[str]]:
        """The identities that handles name, as the post composer reads a
        mention: ``name`` here, ``name@host`` here or elsewhere, a remote one
        looked up by WebFinger when unknown; and the handles that name no
        one. Deleted identities name no one."""
        author = Identity.objects.get(pk=author_pk)
        found: list[Identity] = []
        unknown: list[str] = []
        for handle in handles:
            username, _, domain = handle.strip().lstrip("@").partition("@")
            domain = domain.lower()
            local = (
                not domain or Domain.objects.filter(domain=domain, local=True).exists()
            )
            # a peer's name is kept as typed; one known here in another case
            # is taken without a lookup when it is the only one
            known = (
                []
                if local
                else list(
                    Identity.objects.filter(
                        username__iexact=username, domain_id=domain, local=False
                    )[:2]
                )
            )
            try:
                identity = (
                    known[0]
                    if len(known) == 1 and known[0].username != username
                    else Identity.by_username_and_domain(
                        username=username,
                        domain=domain or author.domain_id,
                        fetch=not local,
                        local=local,
                    )
                )
            except Exception as e:
                logger.info(f"unable to resolve {handle}: {e}")
                identity = None
            if identity is None or identity.deleted:
                unknown.append(handle)
            elif identity not in found:
                found.append(identity)
        return found, unknown

    @staticmethod
    def request_delete_identity(identity_pk: int):
        i = Identity.objects.filter(pk=identity_pk).first()
        if i:
            InboxMessage.create_internal(
                {"type": "DeleteIdentity", "actor": i.actor_uri}
            )
            logger.warning(f"Identity {i} deletion requested")
            return True
        else:
            logger.error(f"Identity {i} not found")
            return False

    @staticmethod
    def create_internal_message(message: dict):
        InboxMessage.create_internal(message)

    @staticmethod
    def fetch_remote_identity(handler: str) -> int | None:
        d = handler.split("@")[-1]
        domain = Domain.objects.filter(domain=d).first()
        if domain and domain.recursively_blocked():
            return
        InboxMessage.create_internal({"type": "FetchIdentity", "handle": handler})

    @staticmethod
    def get_identity(pk: int):
        return Identity.objects.get(pk=pk)

    @staticmethod
    def prefetch_takahe_identities(owners):
        """Populate ``APIdentity.takahe_identity`` on each APIdentity in ``owners``.

        Without this, the first access of ``apidentity.takahe_identity`` (used by
        display_name, avatar, restricted, etc.) fires a single-row lookup on
        users_identity — one per unique APIdentity in the list.
        """
        # keyed by pk, but every instance is kept: select_related("owner")
        # hands each row its own APIdentity, and priming only the first one
        # leaves the rest of a single-owner page firing a lookup each
        seen: dict[int, list[Any]] = {}
        to_load: set[int] = set()
        for owner in owners:
            if owner is None:
                continue
            seen.setdefault(owner.pk, []).append(owner)
            if "takahe_identity" not in owner.__dict__:
                to_load.add(owner.pk)
        if not to_load:
            return
        identities = {
            i.pk: i
            for i in Identity.objects.filter(pk__in=to_load).select_related("domain")
        }
        for pk, instances in seen.items():
            identity = identities.get(pk)
            if identity is not None:
                for owner in instances:
                    owner.__dict__["takahe_identity"] = identity

    @staticmethod
    def get_identity_by_local_user(u: "NeoUser"):
        return (
            Identity.objects.filter(pk=u.identity.pk, local=True).first()
            if u and u.is_authenticated and u.identity
            else None
        )

    @staticmethod
    def get_or_create_remote_apidentity(identity: Identity):
        from users.models import APIdentity

        apid = APIdentity.objects.filter(pk=identity.pk).first()
        if not apid:
            if identity.local:
                raise ValueError(f"local takahe identity {identity} missing APIdentity")
            if not identity.domain_id:
                raise ValueError(f"remote takahe identity {identity} missing domain")
            apid = APIdentity.objects.get_or_create(
                id=identity.pk,
                defaults={
                    "user": None,
                    "local": False,
                    "username": identity.username,
                    "domain_name": identity.domain_id,
                    "deleted": identity.deleted,
                    "anonymous_viewable": False,
                },
            )[0]
        return apid

    @staticmethod
    def get_local_user_by_identity(identity: Identity):
        from users.models import User as NeoUser

        return NeoUser.objects.get(identity_id=identity.pk) if identity.local else None

    @staticmethod
    def get_is_following(identity_pk: int, target_pk: int):
        return Follow.objects.filter(
            source_id=identity_pk, target_id=target_pk, state="accepted"
        ).exists()

    @staticmethod
    def get_is_follow_requesting(identity_pk: int, target_pk: int):
        return Follow.objects.filter(
            source_id=identity_pk,
            target_id=target_pk,
            state__in=["unrequested", "pending_approval"],
        ).exists()

    @staticmethod
    def get_is_muting(identity_pk: int, target_pk: int):
        return Block.objects.filter(
            source_id=identity_pk,
            target_id=target_pk,
            state__in=["new", "sent", "awaiting_expiry"],
            mute=True,
        ).exists()

    @staticmethod
    def get_is_blocking(identity_pk: int, target_pk: int):
        return Block.objects.filter(
            source_id=identity_pk,
            target_id=target_pk,
            state__in=["new", "sent", "awaiting_expiry"],
            mute=False,
        ).exists()

    @staticmethod
    def get_existing_following_ids(source_pk: int, target_pks) -> set[int]:
        if not target_pks:
            return set()
        return set(
            Follow.objects.filter(
                source_id=source_pk,
                target_id__in=target_pks,
                state="accepted",
            ).values_list("target_id", flat=True)
        )

    @staticmethod
    def get_existing_blocking_ids(source_pk: int, target_pks) -> set[int]:
        if not target_pks:
            return set()
        return set(
            Block.objects.filter(
                source_id=source_pk,
                target_id__in=target_pks,
                state__in=["new", "sent", "awaiting_expiry"],
                mute=False,
            ).values_list("target_id", flat=True)
        )

    @staticmethod
    def get_existing_muting_ids(source_pk: int, target_pks) -> set[int]:
        if not target_pks:
            return set()
        return set(
            Block.objects.filter(
                source_id=source_pk,
                target_id__in=target_pks,
                state__in=["new", "sent", "awaiting_expiry"],
                mute=True,
            ).values_list("target_id", flat=True)
        )

    @staticmethod
    def get_following_ids(identity_pk: int):
        targets = Follow.objects.filter(
            source_id=identity_pk, state="accepted"
        ).values_list("target", flat=True)
        return list(targets)

    @staticmethod
    def get_follower_ids(identity_pk: int):
        targets = Follow.objects.filter(
            target_id=identity_pk, state="accepted"
        ).values_list("source", flat=True)
        return list(targets)

    @staticmethod
    def get_following_count(identity_pk: int) -> int:
        return Follow.objects.filter(source_id=identity_pk, state="accepted").count()

    @staticmethod
    def get_follower_count(identity_pk: int) -> int:
        return Follow.objects.filter(target_id=identity_pk, state="accepted").count()

    @staticmethod
    def get_following_page(
        identity_pk: int, last_pk: int = 0, limit: int = 60
    ) -> list[int]:
        qs = Follow.objects.filter(source_id=identity_pk, state="accepted")
        if last_pk:
            qs = qs.filter(target_id__gt=last_pk)
        return list(
            qs.order_by("target_id").values_list("target_id", flat=True)[:limit]
        )

    @staticmethod
    def get_following_group_page(
        identity_pk: int, last_pk: int = 0, limit: int = 60
    ) -> list[int]:
        qs = Follow.objects.filter(
            source_id=identity_pk, state="accepted", target__actor_type="group"
        )
        if last_pk:
            qs = qs.filter(target_id__gt=last_pk)
        return list(
            qs.order_by("target_id").values_list("target_id", flat=True)[:limit]
        )

    @staticmethod
    def prefetch_local_communities(posts: Iterable[Post]) -> None:
        """
        Batch-set ``local_community`` on posts, so a list page looks up the
        groups its cards name with one query.
        """
        by_url: dict[str, list[Post]] = {}
        for post in posts:
            details = post.converted_details
            url = details.get("community_url") if details else None
            if url:
                by_url.setdefault(url, []).append(post)
            else:
                post.__dict__["local_community"] = None
        if not by_url:
            return
        groups = {
            group.actor_uri: group
            for group in Identity.objects.filter(
                actor_uri__in=by_url.keys(), actor_type="group"
            )
        }
        for url, named in by_url.items():
            for post in named:
                post.__dict__["local_community"] = groups.get(url)

    @staticmethod
    def get_follower_page(
        identity_pk: int, last_pk: int = 0, limit: int = 60
    ) -> list[int]:
        qs = Follow.objects.filter(target_id=identity_pk, state="accepted")
        if last_pk:
            qs = qs.filter(source_id__gt=last_pk)
        return list(
            qs.order_by("source_id").values_list("source_id", flat=True)[:limit]
        )

    @staticmethod
    def get_mutual_page(
        identity_pk: int, last_pk: int = 0, limit: int = 60
    ) -> list[int]:
        following = Follow.objects.filter(
            source_id=identity_pk, state="accepted"
        ).values("target_id")
        qs = Follow.objects.filter(
            target_id=identity_pk, state="accepted", source_id__in=following
        )
        if last_pk:
            qs = qs.filter(source_id__gt=last_pk)
        return list(
            qs.order_by("source_id").values_list("source_id", flat=True)[:limit]
        )

    @staticmethod
    def get_following_request_ids(identity_pk: int):
        targets = Follow.objects.filter(
            source_id=identity_pk, state__in=["unrequested", "pending_approval"]
        ).values_list("target", flat=True)
        return list(targets)

    @staticmethod
    def get_requested_follower_ids(identity_pk: int):
        targets = Follow.objects.filter(
            target_id=identity_pk, state="pending_approval"
        ).values_list("source", flat=True)
        return list(targets)

    @staticmethod
    def update_follow_state(
        source_pk: int, target_pk: int, from_states: list[str], to_state: str
    ):
        follow = Follow.objects.filter(source_id=source_pk, target_id=target_pk).first()
        if (
            follow
            and (not from_states or follow.state in from_states)
            and follow.state != to_state
        ):
            Takahe.update_state(follow, to_state)
        return follow

    @staticmethod
    def follow(source_pk: int, target_pk: int, force_accept: bool = False):
        try:
            follow = Follow.objects.get(source_id=source_pk, target_id=target_pk)
            if follow.state != "accepted":
                Takahe.update_state(
                    follow, "accepted" if force_accept else "unrequested"
                )
        except Follow.DoesNotExist:
            source = Identity.objects.get(pk=source_pk)
            follow = Follow.objects.create(
                source_id=source_pk,
                target_id=target_pk,
                boosts=True,
                uri="",
                state="accepted" if force_accept else "unrequested",
            )
            follow.uri = source.actor_uri + f"follow/{follow.pk}/"
            follow.save()

    @staticmethod
    def unfollow(source_pk: int, target_pk: int):
        Takahe.update_follow_state(source_pk, target_pk, [], "undone")
        InboxMessage.create_internal(
            {
                "type": "ClearTimeline",
                "object": target_pk,
                "actor": source_pk,
            }
        )

    @staticmethod
    def accept_follow_request(source_pk: int, target_pk: int):
        Takahe.update_follow_state(source_pk, target_pk, [], "accepting")

    @staticmethod
    def reject_follow_request(source_pk: int, target_pk: int):
        Takahe.update_follow_state(source_pk, target_pk, [], "rejecting")

    @staticmethod
    def get_muting_ids(identity_pk: int) -> list[int]:
        targets = Block.objects.filter(
            source_id=identity_pk,
            mute=True,
            state__in=["new", "sent", "awaiting_expiry"],
        ).values_list("target", flat=True)
        return list(targets)

    @staticmethod
    def get_blocking_ids(identity_pk: int) -> list[int]:
        targets = Block.objects.filter(
            source_id=identity_pk,
            mute=False,
            state__in=["new", "sent", "awaiting_expiry"],
        ).values_list("target", flat=True)
        return list(targets)

    @staticmethod
    def get_rejecting_ids(identity_pk: int) -> list[int]:
        pks1 = Block.objects.filter(
            source_id=identity_pk,
            mute=False,
            state__in=["new", "sent", "awaiting_expiry"],
        ).values_list("target", flat=True)
        pks2 = Block.objects.filter(
            target_id=identity_pk,
            mute=False,
            state__in=["new", "sent", "awaiting_expiry"],
        ).values_list("source", flat=True)
        return list(set(list(pks1) + list(pks2)))

    @staticmethod
    def block_or_mute(source_pk: int, target_pk: int, is_mute: bool):
        source = Identity.objects.get(pk=source_pk)
        if not source.local:
            raise ValueError(f"Cannot block/mute from remote identity {source}")
        with transaction.atomic():
            block, _ = Block.objects.update_or_create(
                defaults={"state": "new"},
                source_id=source_pk,
                target_id=target_pk,
                mute=is_mute,
            )
            if block.state != "new" or not block.uri:
                block.state = "new"
                block.uri = source.actor_uri + f"block/{block.pk}/"
                block.save()
            if not is_mute:
                Takahe.unfollow(source_pk, target_pk)
                Takahe.reject_follow_request(target_pk, source_pk)
                InboxMessage.create_internal(
                    {
                        "type": "ClearTimeline",
                        "object": target_pk,
                        "actor": source_pk,
                        "fullErase": True,
                    }
                )
            return block

    @staticmethod
    def undo_block_or_mute(source_pk: int, target_pk: int, is_mute: bool):
        Block.objects.filter(
            source_id=source_pk, target_id=target_pk, mute=is_mute
        ).update(state="undone")

    @staticmethod
    def block(source_pk: int, target_pk: int):
        return Takahe.block_or_mute(source_pk, target_pk, False)

    @staticmethod
    def unblock(source_pk: int, target_pk: int):
        return Takahe.undo_block_or_mute(source_pk, target_pk, False)

    @staticmethod
    def mute(source_pk: int, target_pk: int):
        return Takahe.block_or_mute(source_pk, target_pk, True)

    @staticmethod
    def unmute(source_pk: int, target_pk: int):
        return Takahe.undo_block_or_mute(source_pk, target_pk, True)

    @staticmethod
    def identity_has_moved(identity_pk: int) -> bool:
        identity = Identity.objects.get(pk=identity_pk)
        return identity.state in ("moved", "moved_fanned_out")

    @staticmethod
    def identity_add_alias(identity_pk: int, actor_uri: str) -> None:
        identity = Identity.objects.get(pk=identity_pk)
        if not identity.aliases or actor_uri not in identity.aliases:
            identity.aliases = [actor_uri] + (identity.aliases or [])
            identity.save(update_fields=["aliases"])

    @staticmethod
    def identity_remove_alias(identity_pk: int, actor_uri: str) -> None:
        identity = Identity.objects.get(pk=identity_pk)
        identity.aliases = [x for x in (identity.aliases or []) if x != actor_uri]
        identity.save(update_fields=["aliases"])

    @staticmethod
    def identity_start_move(identity_pk: int, target_actor_uri: str) -> None:
        identity = Identity.objects.get(pk=identity_pk)
        identity.aliases = [target_actor_uri]
        identity.state = "moved"
        identity.save(update_fields=["aliases", "state"])

    @staticmethod
    def identity_cancel_move(identity_pk: int) -> None:
        identity = Identity.objects.get(pk=identity_pk)
        identity.aliases = []
        identity.state = "updated"
        identity.save(update_fields=["aliases", "state"])

    @staticmethod
    def resolve_identity_by_handle(handle: str) -> Identity | None:
        """Resolve a handle like user@domain to an Identity, fetching if needed."""
        handle = handle.lstrip("@")
        parts = handle.split("@")
        if len(parts) != 2:
            return None
        username, domain = parts
        identity = Identity.objects.filter(
            username__iexact=username, domain__domain__iexact=domain
        ).first()
        if identity:
            return identity
        # Try webfinger lookup for remote identities
        try:
            actor_uri, _ = Identity.fetch_webfinger(handle)
            if actor_uri:
                return Identity.objects.filter(actor_uri=actor_uri).first()
        except Exception as e:
            logger.error(f"webfinger lookup for {handle} failed: {e}")
        return None

    @staticmethod
    def get_identity_by_actor_uri(actor_uri: str) -> Identity | None:
        return Identity.objects.filter(actor_uri=actor_uri).first()

    @staticmethod
    def refresh_remote_identity(identity_pk: int) -> None:
        """Fetch latest actor data for a remote identity to refresh aliases etc."""
        from .auth import sign_get

        identity = Identity.objects.get(pk=identity_pk)
        if identity.local:
            return
        if not is_valid_url(identity.actor_uri):
            logger.warning(f"refresh {identity.actor_uri} skipped: not a public URL")
            return
        try:
            response = sign_get(
                identity.actor_uri,
                timeout=SiteConfig.system.mastodon_timeout,
            )
            if response.status_code == 200:
                data = response.json()
                identity.aliases = data.get("alsoKnownAs")
                identity.save(update_fields=["aliases"])
            else:
                # A non-200 leaves aliases stale, same as an exception would.
                logger.error(
                    f"refresh {identity.actor_uri} failed: HTTP {response.status_code}"
                )
        except Exception as e:
            logger.error(f"refresh {identity.actor_uri} failed: {e}")

    @staticmethod
    def identity_get_aliases(identity_pk: int) -> list[Identity]:
        """Return Identity objects for each alias URI."""
        identity = Identity.objects.get(pk=identity_pk)
        result = []
        for uri in identity.aliases or []:
            alias = Identity.objects.filter(actor_uri=uri).first()
            if alias:
                result.append(alias)
        return result

    @staticmethod
    def create_personal_token(
        identity_pk: int, user_pk: int, name: str, scope: str
    ) -> Token:
        import secrets as sec

        # a list, as takahe's OAuth flow stores it (`scope.split()`)
        scopes = ["read", "write", "push"] if scope == "write" else ["read"]
        app = Application.objects.create(
            client_id=sec.token_urlsafe(32),
            client_secret=sec.token_urlsafe(32),
            redirect_uris="urn:ietf:wg:oauth:2.0:oob",
            scopes=" ".join(scopes),  # Application.scopes is text, Token's JSON
            name=name,
        )
        token = Token.objects.create(
            application=app,
            user_id=user_pk,
            identity_id=identity_pk,
            token=sec.token_urlsafe(43),
            scopes=scopes,
        )
        return token

    @staticmethod
    def get_tokens_for_identity(identity_pk: int) -> QuerySet:
        return Token.objects.filter(
            identity_id=identity_pk,
            revoked__isnull=True,
        ).select_related("application")

    @staticmethod
    def revoke_token(token_pk: int, identity_pk: int) -> int | None:
        """Delete the token; returns its application id, None if not found."""
        token = Token.objects.filter(pk=token_pk, identity_id=identity_pk).first()
        if token:
            token.delete()
            return token.application_id
        return None

    @staticmethod
    def get_follow_block_mute_counts(identity_pk: int) -> dict[str, int]:
        return {
            "outbound_follows": Follow.objects.filter(
                source_id=identity_pk, state="accepted"
            ).count(),
            "inbound_follows": Follow.objects.filter(
                target_id=identity_pk, state="accepted"
            ).count(),
            "blocks": Block.objects.filter(
                source_id=identity_pk,
                mute=False,
                state__in=["new", "sent", "awaiting_expiry"],
            ).count(),
            "mutes": Block.objects.filter(
                source_id=identity_pk,
                mute=True,
                state__in=["new", "sent", "awaiting_expiry"],
            ).count(),
        }

    @staticmethod
    def _force_state_cycle():  # for unit testing only
        Follow.objects.filter(
            state__in=["rejecting", "undone", "pending_removal"]
        ).delete()
        Follow.objects.all().update(state="accepted")
        Block.objects.filter(state="new").update(state="sent")
        Block.objects.exclude(state="sent").delete()

    @staticmethod
    def upload_image(
        author_pk: int,
        filename: str,
        content: bytes,
        mimetype: str,
        description: str = "",
    ) -> PostAttachment:
        if len(content) > 1024 * 1024 * 5:
            raise ValueError("Image too large")
        main_file = ImageFile(io.BytesIO(content), name=filename)
        with Image.open(io.BytesIO(content)) as img:
            width, height = img.size
            # reduced-scale JPEG decode; 800 covers the box either way round
            img.draft(None, (800, 800))
            # a copy holds only the current frame, so save_all below cannot
            # seek into the extra frames of a multi-picture JPEG (iPhone MPO)
            resized_image = img.copy()
        draft_size = resized_image.size
        try:
            resized_image = ImageOps.exif_transpose(resized_image)
        except Exception:
            # malformed EXIF: a rotated thumbnail is better than no attachment
            pass
        if resized_image.size != draft_size:
            width, height = height, width
        resized_image.thumbnail((400, 225), resample=Image.Resampling.BILINEAR)
        new_image_bytes = io.BytesIO()
        resized_image.save(new_image_bytes, format="webp", save_all=True)
        thumbnail_file = ImageFile(new_image_bytes, name="image.webp")
        hash = blurhash_encode(resized_image, x_components=4, y_components=4)
        attachment = PostAttachment.objects.create(
            mimetype=mimetype,
            width=width,
            height=height,
            name=description or None,
            state="fetched",
            author_id=author_pk,
            file=main_file,
            thumbnail=thumbnail_file,
            blurhash=hash,
        )
        attachment.save()
        return attachment

    @staticmethod
    def upload_attachment(
        author_pk: int,
        filename: str,
        content: File,
        mimetype: str,
        description: str = "",
        poster: bytes | None = None,
    ) -> PostAttachment:
        """Store non-image media (audio/video) as a post attachment.

        Mirrors the non-image branch of takahe's Mastodon media upload, and the
        stored name keeps an extension so the web server serves it with the
        right Content-Type. Without a poster there is no thumbnail or blurhash;
        a poster image (a still of a video) gives the size, a thumbnail and a
        blurhash, as for an image.
        """
        attachment = PostAttachment.objects.create(
            mimetype=mimetype,
            name=description or None,
            state="fetched",
            author_id=author_pk,
        )
        if poster:
            with Image.open(io.BytesIO(poster)) as img:
                attachment.width, attachment.height = img.size
                still = img.convert("RGB")
            still.thumbnail((400, 225), resample=Image.Resampling.BILINEAR)
            thumb = io.BytesIO()
            still.save(thumb, format="webp")
            attachment.thumbnail = ImageFile(thumb, name="image.webp")
            attachment.blurhash = blurhash_encode(still, x_components=4, y_components=4)
        if "." not in filename.rsplit("/", 1)[-1]:
            filename += mimetypes.guess_extension(mimetype) or ""
        attachment.file.save(filename or "attachment", content)  # pyrefly: ignore[missing-attribute]
        return attachment

    @staticmethod
    def post(
        author_pk: int,
        content: str,
        visibility: Visibilities,
        prepend_content: str = "",
        append_content: str = "",
        summary: str | None = None,
        sensitive: bool = False,
        data: dict | None = None,
        post_pk: int | None = None,
        post_time: datetime.datetime | None = None,
        edit_time: datetime.datetime | None = None,
        reply_to_pk: int | None = None,
        quote_url: str | None = None,
        attachments: list | None = None,
        language: str = "",
        application_id: int | None = None,
        post_type: str | None = None,
        mentions: Iterable[Identity] | None = None,
        content_is_html: bool = False,
        extra_mentions: Iterable[Identity] | None = None,
    ) -> Post | None:
        """``content`` is plain text and gets escaped unless ``content_is_html``
        is set; ``prepend_content`` and ``append_content`` are raw HTML.
        ``extra_mentions`` are mentioned besides those in the content, on a
        new post and on each edit."""
        identity = Identity.objects.get(pk=author_pk)
        post = (
            Post.objects.filter(author=identity, pk=post_pk).first()
            if post_pk
            else None
        )
        if post_pk and not post:
            raise ValueError(f"Cannot find post to edit: {post_pk}")
        reply_to_post = (
            Post.objects.filter(pk=reply_to_pk).first() if reply_to_pk else None
        )
        if reply_to_pk and not reply_to_post:
            raise ValueError(f"Cannot find post to reply: {reply_to_pk}")
        if post:
            post.edit_local(
                content,
                prepend_content,
                append_content,
                summary,
                sensitive,
                type_data=data,
                published=post_time,
                edited=edit_time,
                attachments=attachments,
                language=language,
                post_type=post_type,
                content_is_html=content_is_html,
                extra_mentions=extra_mentions,
            )
        else:
            post = Post.create_local(
                identity,
                content,
                prepend_content,
                append_content,
                summary,
                sensitive,
                visibility=visibility,
                type_data=data,
                published=post_time,
                edited=None,
                reply_to=reply_to_post,
                quote_url=quote_url,
                attachments=attachments,
                language=language,
                application_id=application_id,
                post_type=post_type or "Note",
                mentions=mentions,
                content_is_html=content_is_html,
                extra_mentions=extra_mentions,
            )
            TimelineEvent.objects.get_or_create(
                identity=identity,
                type="post",
                subject_post=post,
                subject_identity=identity,
                defaults={"published": post_time or timezone.now()},
            )
        return post

    @staticmethod
    def get_post(post_pk: int) -> Post | None:
        return Post.objects.filter(pk=post_pk).first()

    @staticmethod
    def get_posts(post_pks: list[int]) -> PostQuerySet:
        return (
            Post.objects.get_queryset()
            .filter(pk__in=post_pks)
            .exclude(state__in=["deleted", "deleted_fanned_out"])
            .prefetch_related("author", "attachments", "mentions")
            .select_related("application")
        )

    @staticmethod
    def prefetch_interaction_flags(
        posts: list[Post] | QuerySet[Post], identity_id: int
    ) -> None:
        """Batch-set liked_by_current_user/boosted_by_current_user on posts."""
        post_list = list(posts)
        if not post_list:
            return
        post_ids = [p.pk for p in post_list]
        interactions = set(
            PostInteraction.objects.filter(
                identity_id=identity_id,
                post_id__in=post_ids,
                type__in=["like", "boost", "pin"],
                state__in=["new", "fanned_out"],
            ).values_list("post_id", "type")
        )
        for post in post_list:
            post.liked_by_current_user = (post.pk, "like") in interactions
            post.boosted_by_current_user = (post.pk, "boost") in interactions
            post.pinned_by_current_user = (post.pk, "pin") in interactions
        Takahe.prefetch_rsvp(post_list, identity_id)

    @staticmethod
    def get_post_url(post_pk: int) -> str | None:
        post = Post.objects.filter(pk=post_pk).first() if post_pk else None
        return post.object_uri if post else None

    @staticmethod
    def update_post(post_pk, **kwargs):
        Post.objects.filter(pk=post_pk).update(**kwargs)

    @staticmethod
    def remove_from_post(post_pk: int, object_id: str, content_class: str) -> bool:
        """Take one object of ``relatedWith``, the ``location``, and the HTML
        spans of ``content_class`` out of a local post, and send the edit.
        A post without the object is left as it is, as its location and spans
        tell about another one. Returns whether the post changed."""
        span = re.compile(rf'\s?<span class="{re.escape(content_class)}">.*?</span>')
        with transaction.atomic(using="takahe"):
            post = (
                Post.objects.select_for_update()
                .filter(pk=post_pk, local=True)
                .exclude(state__in=["deleted", "deleted_fanned_out"])
                .first()
            )
            if post is None:
                return False
            type_data = dict(post.type_data or {})
            obj = dict(type_data.get("object") or {})
            related = obj.get("relatedWith") or []
            kept = [
                o
                for o in related
                if not (isinstance(o, dict) and o.get("id") == object_id)
            ]
            if len(kept) == len(related):
                return False
            content = span.sub("", post.content or "")
            obj["relatedWith"] = kept
            obj.pop("location", None)
            type_data["object"] = obj
            post.type_data = type_data
            post.content = content
            post.edited = timezone.now()
            fields = ["type_data", "content", "edited"]
            # a pending retraction must still send its Delete
            if post.state != "made_private":
                post.state = "edited"
                post.state_changed = timezone.now()
                post.state_next_attempt = None
                post.state_locked_until = None
                fields += [
                    "state",
                    "state_changed",
                    "state_next_attempt",
                    "state_locked_until",
                ]
            post.save(update_fields=fields)
        return True

    # the stator normally retracts within seconds; the waits double from one
    # minute up to an hour, about a day in all, in case it is down
    RETRACTION_WAIT_ATTEMPTS = 30

    @staticmethod
    def delete_posts(post_pks: Iterable[int], attempt: int = 0) -> None:
        """A post made private is deleted once its retraction has gone out:
        deleted earlier, its Delete would reach only the author."""
        post_pks = list(post_pks)
        parent_posts = list(
            Post.objects.filter(
                object_uri__in=Post.objects.filter(
                    pk__in=post_pks, in_reply_to__isnull=False
                )
                .distinct("in_reply_to")
                .values_list("in_reply_to", flat=True)
            )
        )
        posts = Post.objects.filter(pk__in=post_pks)
        if attempt < Takahe.RETRACTION_WAIT_ATTEMPTS:
            posts = posts.exclude(state="made_private")
        posts.update(state="deleted")
        waiting = list(
            Post.objects.filter(pk__in=post_pks)
            .exclude(state__in=["deleted", "deleted_fanned_out"])
            .values_list("pk", flat=True)
        )
        if waiting:
            django_rq.get_queue("mastodon").enqueue_in(
                timedelta(minutes=min(2**attempt, 60)),
                delete_posts_later,
                waiting,
                attempt + 1,
            )
        for post in parent_posts:
            post.calculate_stats()
        # TimelineEvent.objects.filter(subject_post__in=[post.pk]).delete()
        PostInteraction.objects.filter(post__in=post_pks).exclude(
            post__in=waiting
        ).update(state="undone")

    # Settled states only: a post still being delivered would race the stator
    MAKE_PRIVATE_FROM_STATES = ("fanned_out", "edited_fanned_out", "question_open")

    @staticmethod
    def _shared(post_pks: Iterable[int]) -> QuerySet[Post]:
        """The posts that others can still see."""
        return (
            Post.objects.filter(pk__in=list(post_pks))
            .exclude(visibility=Takahe.Visibilities.mentioned)
            .exclude(state__in=["deleted", "deleted_fanned_out"])
        )

    @staticmethod
    def posts_in_delivery(post_pks: Iterable[int]) -> bool:
        """Whether a shared post is still being delivered, so cannot be made
        private yet."""
        return (
            Takahe._shared(post_pks)
            .filter(
                ~Q(state__in=Takahe.MAKE_PRIVATE_FROM_STATES)
                | Q(state_locked_until__isnull=False)
            )
            .exists()
        )

    @staticmethod
    def shared_posts(post_pks: Iterable[int]) -> set[int]:
        return set(Takahe._shared(post_pks).values_list("pk", flat=True))

    @staticmethod
    def make_posts_private(post_pks: Iterable[int], author_pk: int) -> list[int]:
        """Narrow local posts at once: until takahe's stator retracts them
        from other servers and timelines (see PostStates.handle_made_private)
        and clears their mentions, the people they mention can still see them
        here. The rows, replies and likes stay.
        Returns the ids narrowed: a post that is already private, or that is
        still being delivered, is left alone."""
        post_pks = list(post_pks)
        if not post_pks:
            return []
        with transaction.atomic(using="takahe"):
            pks = list(
                Post.objects.select_for_update(skip_locked=True)
                .filter(
                    pk__in=post_pks,
                    author_id=author_pk,
                    local=True,
                    state__in=Takahe.MAKE_PRIVATE_FROM_STATES,
                    state_locked_until__isnull=True,
                )
                .exclude(visibility=Takahe.Visibilities.mentioned)
                .values_list("pk", flat=True)
            )
            if pks:
                Post.objects.filter(pk__in=pks).update(
                    visibility=Takahe.Visibilities.mentioned,
                    state="made_private",
                    state_changed=timezone.now(),
                    state_next_attempt=None,
                    state_locked_until=None,
                )
        return pks

    @staticmethod
    def visibility_n2t(visibility: int, post_public_mode: int) -> Visibilities:
        if visibility == 1:
            return Takahe.Visibilities.followers
        elif visibility == 2:
            return Takahe.Visibilities.mentioned
        elif post_public_mode == 4:
            return Takahe.Visibilities.local_only
        elif post_public_mode == 1:
            return Takahe.Visibilities.unlisted
        else:
            return Takahe.Visibilities.public

    @staticmethod
    def visibility_t2n(visibility: int) -> int:
        match visibility:
            case 2:
                return 1
            case 3:
                return 2
            case _:
                return 0

    @staticmethod
    def interact_post(post_pk: int, identity_pk: int, type: str, flip=False):
        post = Post.objects.filter(pk=post_pk).first()
        if not post:
            logger.warning(f"Cannot find post {post_pk}")
            return
        identity = Identity.objects.filter(pk=identity_pk).first()
        if not identity:
            logger.warning(f"Cannot find identity {identity_pk}")
            return
        interaction, created = PostInteraction.objects.get_or_create(
            type=type,
            identity_id=identity_pk,
            post=post,
        )
        if flip and not created and interaction.state != "undone_fanned_out":
            Takahe.update_state(interaction, "undone")
        elif interaction.state not in ["new", "fanned_out"]:
            Takahe.update_state(interaction, "new")
        post.calculate_stats()
        return interaction

    RSVP_ANSWERS = ("going", "maybe", "declined")
    _LIVE_INTERACTION = ["new", "fanned_out"]
    # in the metadata of an answer: the key and repository of its
    # community.lexicon.calendar.rsvp record
    ANSWER_RECORD_KEY = "atproto_rsvp"

    @staticmethod
    def event_object(post: Post) -> dict[str, Any]:
        """The AS Event that an Event post keeps in its type_data."""
        data = post.type_data if isinstance(post.type_data, dict) else {}
        obj = data.get("object")
        return obj if isinstance(obj, dict) else {}

    @staticmethod
    def set_rsvp(
        post_pk: int, identity_pk: int, answer: str | None
    ) -> PostInteraction | None:
        """Give, change or, with None, take back the answer of a member to
        an event post; the stator sends what a peer is owed. One answer per
        member and post, changed in place. The ATProto record of an answer
        to a local event follows after the commit (queue_answer_record)."""
        if answer is not None and answer not in Takahe.RSVP_ANSWERS:
            raise ValueError(f"Unknown answer {answer}")
        with transaction.atomic(using="takahe"):
            # the post first, then the row, as the stator locks them
            post = (
                Post.objects.select_for_update(no_key=True).filter(pk=post_pk).first()
            )
            # deleted since the caller checked it, as a change of visibility
            # replaces the post
            if post is None or post.state in ("deleted", "deleted_fanned_out"):
                return None
            row = (
                PostInteraction.objects.select_for_update()
                .filter(type="rsvp", identity_id=identity_pk, post=post)
                .order_by("-pk")
                .first()
            )
            live = row is not None and row.state in Takahe._LIVE_INTERACTION
            had_record = row is not None and bool(
                (row.metadata or {}).get(Takahe.ANSWER_RECORD_KEY)
            )
            if answer is None:
                if row is not None and (live or had_record):
                    if live:
                        Takahe.update_state(row, "undone")
                    Takahe._answer_changed(post, identity_pk, had_record)
                return row
            if row is not None and live and row.value == answer:
                return row
            if row is None:
                row = PostInteraction(type="rsvp", identity_id=identity_pk, post=post)
            row.value = answer
            row.published = timezone.now()
            row.save()
            Takahe.update_state(row, "new")
            Takahe._answer_changed(post, identity_pk, had_record)
            return row

    @staticmethod
    def _answer_changed(post: Post, identity_pk: int, had_record: bool) -> None:
        # an event of a peer has no ATProto record to answer
        if post.local:
            transaction.on_commit(
                partial(Takahe.queue_answer_record, post.pk, identity_pk, had_record),
                using="takahe",
                robust=True,
            )

    @staticmethod
    def queue_answer_record(post_pk: int, identity_pk: int, had_record: bool) -> None:
        """Have the community.lexicon.calendar.rsvp record of an answer to a
        local event written, changed or deleted by a job
        (journal.models.event.sync_answer_record), for a member who
        publishes records or has one to take back. Never raises: the answer
        stands without its record."""
        try:
            if not had_record:
                # inline, as mastodon.models imports this module
                from mastodon.models import BlueskyAccount

                if not BlueskyAccount.objects.filter(
                    user__identity__pk=identity_pk,
                    user__preference__bluesky_publish_records=True,
                ).exists():
                    return
            django_rq.get_queue("mastodon").enqueue(
                "journal.models.event.sync_answer_record", post_pk, identity_pk
            )
        except Exception as e:
            logger.warning(
                f"queue answer record of {identity_pk} on post {post_pk} error {e}"
            )

    @staticmethod
    def local_rsvps(post_pk: int) -> list[PostInteraction]:
        """The answers standing on an event post given by members here."""
        return list(
            PostInteraction.objects.filter(
                post_id=post_pk,
                type="rsvp",
                state__in=Takahe._LIVE_INTERACTION,
                identity__local=True,
                identity__deleted__isnull=True,
            )
        )

    @staticmethod
    def rsvp_notices(post_pk: int) -> dict[int, TimelineEvent]:
        """The notifications of the organizer of an event post about the
        answers to it, by answerer: read before the post is replaced, whose
        deletion takes them."""
        return {
            event.subject_identity_id: event
            for event in TimelineEvent.objects.filter(
                subject_post_id=post_pk, type=TimelineEvent.Types.rsvp
            ).order_by("pk")
            if event.subject_identity_id
        }

    @staticmethod
    def carry_rsvps(
        post_pk: int,
        answers: Iterable[PostInteraction],
        notices: dict[int, TimelineEvent] | None = None,
    ) -> None:
        """Gives the answers of members here again on the new post of the
        same event. Nothing is owed to a peer for them, so they are stored
        as sent. The organizer's notifications about them (``notices``, from
        rsvp_notices of the old post) move along, seen as they were."""
        with transaction.atomic(using="takahe"):
            post = (
                Post.objects.select_for_update(no_key=True).filter(pk=post_pk).first()
            )
            if post is None:
                return
            given = set(
                PostInteraction.objects.filter(post=post, type="rsvp").values_list(
                    "identity_id", flat=True
                )
            )
            for answer in answers:
                if answer.identity_id in given:
                    continue
                carried = PostInteraction.objects.create(
                    type="rsvp",
                    identity_id=answer.identity_id,
                    post=post,
                    value=answer.value,
                    metadata=answer.metadata,
                    published=answer.published,
                    state="fanned_out",
                )
                notice = (notices or {}).get(answer.identity_id)
                if notice is None or notice.identity_id != post.author_id:
                    continue
                moved = TimelineEvent.objects.create(
                    identity_id=notice.identity_id,
                    type=TimelineEvent.Types.rsvp,
                    subject_post=post,
                    subject_identity_id=answer.identity_id,
                    subject_post_interaction=carried,
                    published=notice.published,
                    seen=notice.seen,
                    dismissed=notice.dismissed,
                    metadata=notice.metadata,
                )
                TimelineEvent.objects.filter(pk=moved.pk).update(created=notice.created)

    @staticmethod
    def event_post_by_uri(uri: str, viewer_pk: int) -> Post | None:
        """The Event post known here by its id, never fetched, if the viewer
        sees it."""
        posts = Post.objects.filter(object_uri=uri, type="Event").exclude(
            state__in=["deleted", "deleted_fanned_out"]
        )
        return Takahe.filter_posts_visible_to(posts, viewer_pk).first()

    @staticmethod
    def has_rsvp(post_pk: int, identity_pk: int) -> bool:
        """Whether ``identity_pk`` has an answer standing on the event post."""
        return PostInteraction.objects.filter(
            post_id=post_pk,
            identity_id=identity_pk,
            type="rsvp",
            state__in=Takahe._LIVE_INTERACTION,
        ).exists()

    @staticmethod
    def _counted_rsvp() -> Q:
        # an answer waiting for the organizer of a peer's event, or declined
        # by it, is not counted
        return (
            Q(metadata__isnull=True)
            | Q(metadata__approval__isnull=True)
            | Q(metadata__approval="accepted")
        )

    @staticmethod
    def _shown_rsvps(**filters: Any) -> QuerySet[PostInteraction]:
        """The answers standing on event posts that are counted and listed:
        not those of a deleted or suspended identity, nor of one that the
        organizer blocks."""
        blocked = Block.objects.filter(
            source_id=OuterRef("post__author_id"),
            target_id=OuterRef("identity_id"),
            mute=False,
            state__in=["new", "sent", "awaiting_expiry"],
        )
        return (
            PostInteraction.objects.filter(
                type="rsvp",
                state__in=Takahe._LIVE_INTERACTION,
                identity__deleted__isnull=True,
                **filters,
            )
            .exclude(identity__restriction=Identity.Restriction.blocked)
            .exclude(Exists(blocked))
            .filter(Takahe._counted_rsvp())
        )

    @staticmethod
    def rsvp_summaries(
        post_pks: list[int], identity_pk: int | None
    ) -> dict[int, dict[str, Any]]:
        """For each event post: how many are going and maybe, and the answer
        of ``identity_pk`` with the organizer's approval of it."""
        summaries: dict[int, dict[str, Any]] = {
            pk: {"going": 0, "maybe": 0, "mine": None, "approval": None}
            for pk in post_pks
        }
        if not post_pks:
            return summaries
        live = PostInteraction.objects.filter(
            post_id__in=post_pks,
            type="rsvp",
            state__in=Takahe._LIVE_INTERACTION,
            identity__deleted__isnull=True,
        )
        counts = (
            Takahe._shown_rsvps(post_id__in=post_pks, value__in=["going", "maybe"])
            .values("post_id", "value")
            .annotate(n=Count("identity_id", distinct=True))
        )
        for row in counts:
            summaries[row["post_id"]][row["value"]] = row["n"]
        if identity_pk:
            for post_id, value, metadata in (
                live.filter(identity_id=identity_pk)
                .order_by("pk")
                .values_list("post_id", "value", "metadata")
            ):
                # the newest answer wins, if a race left two
                summaries[post_id]["mine"] = value
                summaries[post_id]["approval"] = (
                    metadata.get("approval") if isinstance(metadata, dict) else None
                )
        return summaries

    @staticmethod
    def attendees_here(post: Post) -> list[int]:
        """Members here going or maybe to an event post who are told about
        it: not those whose Join the organizer declined, nor those who block
        or mute the organizer or whom it blocks, nor those who can no longer
        see the post."""
        rows = PostInteraction.objects.filter(
            post=post,
            type="rsvp",
            state__in=Takahe._LIVE_INTERACTION,
            value__in=["going", "maybe"],
            identity__local=True,
            identity__deleted__isnull=True,
        ).values_list("identity_id", "metadata")
        # a filter on a JSON key would also drop the rows without metadata
        ids = {
            identity_id
            for identity_id, metadata in rows
            if not (
                isinstance(metadata, dict) and metadata.get("approval") == "rejected"
            )
        }
        if not ids:
            return []
        author_id = post.author_id
        blocked = Block.objects.filter(
            Q(source_id__in=ids, target_id=author_id)
            | Q(source_id=author_id, target_id__in=ids, mute=False),
            state__in=["new", "sent", "awaiting_expiry"],
        ).values_list("source_id", "target_id")
        for source_id, target_id in blocked:
            ids.discard(source_id if source_id != author_id else target_id)
        if post.visibility == Post.Visibilities.mentioned:
            ids &= set(post.mentions.values_list("pk", flat=True))
        elif post.visibility == Post.Visibilities.followers and ids:
            ids &= set(post.mentions.values_list("pk", flat=True)) | set(
                Follow.objects.filter(
                    source_id__in=ids,
                    target_id=author_id,
                    state__in=Takahe.FOLLOW_ACCEPTED,
                ).values_list("source_id", flat=True)
            )
        return sorted(ids)

    @staticmethod
    def notify_event_updated(post_pk: int, changes: list[str]) -> int:
        """Tells the members here going or maybe to an event post what
        changed of it, one notification for each change. Returns how many
        were told."""
        post = (
            Post.objects.filter(pk=post_pk, type="Event")
            .exclude(state__in=["deleted", "deleted_fanned_out"])
            .first()
        )
        if post is None or not changes:
            return 0
        ids = set(Takahe.attendees_here(post))
        # as takahe's TimelineEvent.save_event_updated: into the notification
        # one has not seen yet, made newest, else in a new one
        unseen = list(
            TimelineEvent.objects.filter(
                identity_id__in=ids,
                type=TimelineEvent.Types.event_updated,
                subject_post=post,
                seen=False,
                dismissed=False,
            )
        )
        now = timezone.now()
        merged: set[int] = set()
        for event in unseen:
            if event.identity_id in merged:
                continue
            merged.add(event.identity_id)
            old = (event.metadata or {}).get("changes")
            event.metadata = {"changes": merge_event_changes(old, changes)}
            event.created = now
        TimelineEvent.objects.bulk_update(
            [e for e in unseen if e.created == now], ["metadata", "created"]
        )
        TimelineEvent.objects.bulk_create(
            [
                TimelineEvent(
                    identity_id=identity_id,
                    type=TimelineEvent.Types.event_updated,
                    subject_post=post,
                    subject_identity_id=post.author_id,
                    metadata={"changes": merge_event_changes([], changes)},
                )
                for identity_id in sorted(ids - merged)
            ]
        )
        return len(ids)

    EVENT_NOTIFICATION_TYPES = ["rsvp", "event_updated", "event_reminder"]

    @staticmethod
    def clear_event_notifications(identity_pk: int) -> None:
        """Deletes the event notifications of a member who leaves, and those
        that tell others about its answers; takahe deletes the rest of its
        notifications when it deletes the identity."""
        TimelineEvent.objects.filter(
            Q(identity_id=identity_pk)
            | Q(subject_identity_id=identity_pk, type="rsvp"),
            type__in=Takahe.EVENT_NOTIFICATION_TYPES,
        ).delete()

    @staticmethod
    def remove_mentioned_events(post_pk: int, identity_pks: Iterable[int]) -> None:
        """Takes the mention of a post off the notifications of those it no
        longer mentions, as an invitee taken off an event; and, of a
        followers-only post, the post off the timeline of those who do not
        follow its author. takahe does the same again, after it drops the
        deliveries not sent yet, which would put it back."""
        post = Post.objects.filter(pk=post_pk).first()
        ids = set(identity_pks) - set(
            post.mentions.values_list("pk", flat=True) if post else []
        )
        if post is None or not ids:
            return
        TimelineEvent.objects.filter(
            subject_post_id=post_pk,
            type=TimelineEvent.Types.mentioned,
            identity_id__in=ids,
        ).delete()
        if post.visibility != Takahe.Visibilities.followers:
            return
        following = set(
            Follow.objects.filter(
                source_id__in=ids,
                target_id=post.author_id,
                state__in=Takahe.FOLLOW_ACCEPTED,
            ).values_list("source_id", flat=True)
        )
        TimelineEvent.objects.filter(
            subject_post_id=post_pk,
            type=TimelineEvent.Types.post,
            identity_id__in=ids - following,
        ).delete()

    @staticmethod
    def prefetch_rsvp(posts: Iterable[Post], identity_pk: int | None) -> None:
        """Batch-set rsvp_summary on the event posts among ``posts``."""
        events = [p for p in posts if p.type == "Event"]
        summaries = Takahe.rsvp_summaries([p.pk for p in events], identity_pk)
        for post in events:
            post.rsvp_summary = summaries[post.pk]

    @staticmethod
    def rsvp_attendees(
        post_pk: int, answer: str, hidden_ids: Iterable[int], limit: int
    ) -> tuple[list[Identity], int, int]:
        """Who gave ``answer`` to an event post, the latest first, but those
        in ``hidden_ids``; at most ``limit`` of them. Also how many gave it,
        as the counts tell, and how many more than those listed the viewer
        could see."""
        shown = Takahe._shown_rsvps(post_id=post_pk, value=answer)
        total = shown.values("identity_id").distinct().count()
        rows = shown.exclude(identity_id__in=list(hidden_ids))
        seeable = rows.values("identity_id").distinct().count()
        identities: list[Identity] = []
        seen: set[int] = set()
        for row in rows.select_related("identity").order_by("-published")[: limit * 2]:
            if row.identity_id in seen:
                continue
            seen.add(row.identity_id)
            identities.append(row.identity)
            if len(identities) >= limit:
                break
        return identities, total, max(seeable - len(identities), 0)

    @staticmethod
    def uninteract_post(post_pk: int, identity_pk: int, type: str):
        post = Post.objects.filter(pk=post_pk).first()
        if not post:
            logger.warning(f"Cannot find post {post_pk}")
            return
        for interaction in PostInteraction.objects.filter(
            type=type,
            identity_id=identity_pk,
            post=post,
        ):
            interaction.state = "undone"
            interaction.save()
        post.calculate_stats()

    @staticmethod
    def reply_post(
        post_pk: int, identity_pk: int, content: str, visibility: Visibilities
    ):
        post = Post.objects.filter(pk=post_pk).first()
        if post and Takahe.get_is_blocking(post.author_id, identity_pk):
            return
        return Takahe.post(identity_pk, content, visibility, reply_to_pk=post_pk)

    @staticmethod
    def boost_post(post_pk: int, identity_pk: int):
        return Takahe.interact_post(post_pk, identity_pk, "boost", flip=True)

    @staticmethod
    def pin_post(post_pk: int, identity_pk: int):
        return Takahe.interact_post(post_pk, identity_pk, "pin", flip=True)

    @staticmethod
    def post_boosted_by(post_pk: int, identity_pk: int) -> bool:
        interaction = Takahe.get_user_interaction(post_pk, identity_pk, "boost")
        return interaction is not None and interaction.state in ["new", "fanned_out"]

    @staticmethod
    def like_post(post_pk: int, identity_pk: int):
        return Takahe.interact_post(post_pk, identity_pk, "like")

    @staticmethod
    def unlike_post(post_pk: int, identity_pk: int):
        return Takahe.uninteract_post(post_pk, identity_pk, "like")

    @staticmethod
    def post_liked_by(post_pk: int, identity_pk: int) -> bool:
        interaction = Takahe.get_user_interaction(post_pk, identity_pk, "like")
        return interaction is not None and interaction.state in ["new", "fanned_out"]

    @staticmethod
    def get_user_interaction(post_pk: int, identity_pk: int, type: str):
        if not post_pk or not identity_pk:
            return None
        post = Post.objects.filter(pk=post_pk).first()
        if not post:
            logger.warning(f"Cannot find post {post_pk}")
            return None
        return PostInteraction.objects.filter(
            type=type,
            identity_id=identity_pk,
            post=post,
        ).first()

    @staticmethod
    def get_post_stats(post_pk: int) -> dict:
        post = Post.objects.filter(pk=post_pk).first()
        if not post:
            logger.warning(f"Cannot find post {post_pk}")
            return {}
        return post.stats or {}

    @staticmethod
    def get_replies_for_posts(post_pks: list[int], identity_pk: int | None):
        post_uris = Post.objects.filter(pk__in=post_pks).values_list(
            "object_uri", flat=True
        )
        if not post_uris.exists():
            return Post.objects.none()
        identity = (
            Identity.objects.filter(pk=identity_pk).first() if identity_pk else None
        )
        child_queryset = (
            Post.objects.not_hidden()
            .prefetch_related(
                # "attachments",
                "mentions",
                "emojis",
            )
            .select_related(
                "author",
                "author__domain",
                "application",
            )
            .filter(in_reply_to__in=post_uris)
            .order_by("published")
        )
        child_queryset = child_queryset.visible_to(
            identity=identity, include_replies=True
        )
        return child_queryset

    @staticmethod
    def html2txt(html: str) -> str:
        if not html:
            return ""
        return FediverseHtmlParser(html).plain_text

    @staticmethod
    def txt2html(txt: str) -> str:
        if not txt:
            return ""
        return FediverseHtmlParser(linebreaks_filter(txt)).html

    @staticmethod
    def update_state(
        obj: Post | PostInteraction | Relay | Identity | Domain | Follow, state: str
    ):
        obj.state = state
        obj.state_changed = timezone.now()
        obj.state_next_attempt = None
        obj.state_locked_until = None
        obj.save(
            update_fields=[
                "state",
                "state_changed",
                "state_next_attempt",
                "state_locked_until",
            ]
        )

    @staticmethod
    def get_neodb_peers(active_only=True):
        cache_key = "neodb_peers"
        if active_only:
            cache_key += "_active"
        r = cache.get(cache_key, None)
        if r is None:
            peers = Domain.objects.filter(
                nodeinfo__protocols__contains="neodb",
                nodeinfo__metadata__nodeEnvironment="production",
                local=False,
                blocked=False,
            ).exclude(domain__in=[d.lower() for d in settings.SITE_DOMAINS])
            if active_only:
                peers = peers.exclude(state="connection_issue")
            r = list(peers.values_list("pk", flat=True))
            cache.set(cache_key, r, timeout=1800)
        return r

    BOOKWYRM_PEERS_CACHE_KEY = "bookwyrm_peers"

    @staticmethod
    def get_bookwyrm_peers() -> list[str]:
        r = cache.get(Takahe.BOOKWYRM_PEERS_CACHE_KEY, None)
        if r is None:
            r = list(
                Domain.objects.filter(
                    nodeinfo__software__name="bookwyrm",
                    local=False,
                    blocked=False,
                )
                .exclude(domain__in=[d.lower() for d in settings.SITE_DOMAINS])
                .values_list("pk", flat=True)
            )
            cache.set(Takahe.BOOKWYRM_PEERS_CACHE_KEY, r, timeout=1800)
        return r

    @staticmethod
    def register_bookwyrm_peers(hosts: dict[str, str]) -> int:
        """Record hosts a directory lists as BookWyrm, mapped to their version.

        A domain takahe has not seen, or has no nodeinfo for, gets a minimal
        nodeinfo naming bookwyrm and is left "outdated", so the stator fetches
        the real document and replaces it. A domain with nodeinfo is left
        alone: its own document beats the directory.
        """
        local = {d.lower() for d in settings.SITE_DOMAINS}
        known = {
            d.pk: d
            for d in Domain.objects.filter(pk__in=list(hosts.keys())).only(
                "pk", "nodeinfo", "local", "blocked"
            )
        }
        n = 0
        for host, version in hosts.items():
            if host in local or not _VALID_DOMAIN.match(host):
                continue
            nodeinfo = {"software": {"name": "bookwyrm", "version": version}}
            d = known.get(host)
            if d is None:
                Domain.objects.create(
                    domain=host, local=False, nodeinfo=nodeinfo, state="outdated"
                )
            elif d.nodeinfo or d.local or d.blocked:
                continue
            else:
                Domain.objects.filter(pk=host).update(
                    nodeinfo=nodeinfo,
                    state="outdated",
                    state_changed=timezone.now(),
                    state_next_attempt=None,
                )
            n += 1
        cache.delete(Takahe.BOOKWYRM_PEERS_CACHE_KEY)
        return n

    @staticmethod
    def get_neodb_search_endpoints() -> dict[str, str | None]:
        """
        Domains whose nodeinfo metadata.neodbFeatures lists catalog.search,
        mapped to the endpoint each advertises (None for the default). A
        domain that does not advertise it is not searched.
        """
        cache_key = "neodb_search_endpoints"
        r = cache.get(cache_key, None)
        if r is None:
            rows = Domain.objects.filter(
                nodeinfo__protocols__contains="neodb",
                nodeinfo__metadata__neodbFeatures__contains=["catalog.search"],
                local=False,
            ).values_list("pk", "nodeinfo__metadata__neodbFeatureParams")
            r = {}
            for pk, params in rows:
                search_params = (
                    params.get("catalog.search") if isinstance(params, dict) else None
                )
                endpoint = (
                    search_params.get("endpoint")
                    if isinstance(search_params, dict)
                    else None
                )
                r[pk] = endpoint if isinstance(endpoint, str) else None
            cache.set(cache_key, r, timeout=1800)
        return r

    @staticmethod
    def get_blocked_peers():
        cache_key = "blocked_peers"
        peers = cache.get(cache_key, None)
        if peers is None:
            peers = list(
                Domain.objects.filter(
                    local=False,
                    blocked=True,
                ).values_list("pk", flat=True)
            )
            cache.set(cache_key, peers, timeout=1800)
        return peers

    @staticmethod
    def verify_invite(token: str) -> bool:
        if not token:
            return False
        invite = Invite.objects.filter(token=token).first()
        return invite is not None and invite.valid

    @staticmethod
    def consume_invite(token: str) -> None:
        """Spend one use of an invite; `uses=None` means unlimited and is untouched.

        A spent invite stays at 0 uses, which `Invite.valid` already refuses.
        """
        if not token:
            return
        Invite.objects.filter(token=token, uses__gt=0).update(uses=models.F("uses") - 1)

    @staticmethod
    def get_announcements():
        now = timezone.now()
        return Announcement.objects.filter(
            models.Q(start__lte=now) | models.Q(start__isnull=True),
            models.Q(end__gte=now) | models.Q(end__isnull=True),
            published=True,
        ).order_by("-start", "-created")

    @staticmethod
    def get_announcements_for_user(u: "NeoUser"):
        identity = (
            Identity.objects.filter(pk=u.identity.pk, local=True).first()
            if u and u.is_authenticated and u.identity
            else None
        )
        user = identity.users.all().first() if identity else None
        now = timezone.now()
        qs = Announcement.objects.filter(
            models.Q(start__lte=now) | models.Q(start__isnull=True),
            models.Q(end__gte=now) | models.Q(end__isnull=True),
            published=True,
        ).order_by("-start", "-created")
        return qs.exclude(seen=user) if user else qs

    @staticmethod
    def mark_announcements_seen(u: "NeoUser"):
        identity = (
            Identity.objects.filter(pk=u.identity.pk, local=True).first()
            if u and u.is_authenticated and u.identity
            else None
        )
        user = identity.users.all().first() if identity else None
        if not user:
            return
        now = timezone.now()
        for a in (
            Announcement.objects.filter(
                models.Q(start__lte=now) | models.Q(start__isnull=True),
                published=True,
            )
            .order_by("-start", "-created")
            .exclude(seen=user)
        ):
            a.seen.add(user)

    @staticmethod
    def get_events(identity_id: int, types: list[str], excl_self: bool = True):
        qs = (
            TimelineEvent.objects.select_related(
                "subject_post",
                "subject_post__author",
                "subject_post__author__domain",
                "subject_post__application",
                "subject_identity",
                "subject_identity__domain",
                "subject_post_interaction",
                "subject_post_interaction__identity",
                "subject_post_interaction__identity__domain",
            )
            .prefetch_related(
                "subject_post__attachments",
                "subject_post__mentions",
                "subject_post__emojis",
            )
            .filter(identity=identity_id)
            .filter(type__in=types)
            # gone with its post, which is deleted a day after its Delete
            .exclude(subject_post__state__in=["deleted", "deleted_fanned_out"])
            # an answer taken back or declined hides its notification
            .exclude(type="rsvp", dismissed=True)
            .order_by("-created")
        )
        if excl_self:
            qs = qs.exclude(subject_identity_id=identity_id)
        return qs

    @staticmethod
    def get_conversations(identity_pk: int) -> QuerySet[Conversation]:
        """Direct conversations of an identity, most recently active first"""
        return (
            Conversation.objects.filter(
                memberships__identity_id=identity_pk,
                memberships__dismissed=False,
                last_post__isnull=False,
            )
            .annotate(
                viewer_unread=Subquery(
                    ConversationMembership.objects.filter(
                        conversation=OuterRef("pk"), identity_id=identity_pk
                    ).values("unread")[:1]
                )
            )
            .select_related("last_post", "last_post__author__domain")
            .prefetch_related(
                "participants",
                "participants__domain",
                "last_post__attachments",
                "last_post__emojis",
                "last_post__mentions__domain",
            )
            .order_by("-last_post_id")
        )

    @staticmethod
    def get_conversation(
        identity_pk: int, conversation_pk: int
    ) -> tuple[Conversation, ConversationMembership] | None:
        membership = (
            ConversationMembership.objects.select_related("conversation")
            .filter(identity_id=identity_pk, conversation_id=conversation_pk)
            .first()
        )
        if not membership:
            return None
        return membership.conversation, membership

    @staticmethod
    def get_conversation_posts(
        conversation_pk: int, before_pk: int | None = None, limit: int = 50
    ) -> list[Post]:
        """The latest posts of a conversation, oldest first"""
        qs = (
            Post.objects.not_hidden()
            .filter(conversation_id=conversation_pk)
            .select_related("author", "author__domain")
            .prefetch_related("attachments", "emojis")
            .order_by("-id")
        )
        if before_pk:
            qs = qs.filter(id__lt=before_pk)
        return list(reversed(qs[:limit]))

    @staticmethod
    def set_conversation_unread(
        membership: ConversationMembership, unread: bool
    ) -> None:
        if membership.unread != unread:
            membership.unread = unread
            membership.save(update_fields=["unread", "updated"])

    @staticmethod
    def mark_conversations_read(identity_pk: int) -> None:
        ConversationMembership.objects.filter(
            identity_id=identity_pk, unread=True
        ).update(unread=False, updated=timezone.now())

    @staticmethod
    def dismiss_conversation(membership: ConversationMembership) -> None:
        membership.dismissed = True
        membership.save(update_fields=["dismissed", "updated"])

    @staticmethod
    def has_unread_conversations(identity_pk: int) -> bool:
        return ConversationMembership.objects.filter(
            identity_id=identity_pk,
            unread=True,
            dismissed=False,
            conversation__last_post__isnull=False,
        ).exists()

    @staticmethod
    def post_in_conversation(
        author_pk: int, conversation: Conversation, content: str
    ) -> Post | None:
        """
        A message to every other participant, replying to the latest one so
        Mastodon and GoToSocial keep it in the same thread
        """
        recipients = [p for p in conversation.participants.all() if p.pk != author_pk]
        return Takahe.post(
            author_pk,
            content,
            Takahe.Visibilities.mentioned,
            reply_to_pk=conversation.last_post_id,
            mentions=recipients,
        )

    @staticmethod
    def _identity_handles_q(handles: list[str], prefix: str = "") -> Q:
        """Identities of accounts (``@user@domain``) or of whole domains."""
        q = Q()
        for handle in handles:
            handle = handle.strip().lstrip("@").lower()
            if "@" in handle:
                username, domain = handle.split("@", 1)
                q |= Q(**{f"{prefix}username__iexact": username}) & (
                    Q(**{f"{prefix}domain_id": domain})
                    | Q(**{f"{prefix}domain__service_domain": domain})
                )
            elif handle:
                q |= Q(**{f"{prefix}domain_id": handle}) | Q(
                    **{f"{prefix}domain__service_domain": handle}
                )
        return q

    @staticmethod
    def exclude_authors(qs: _PostQS, handles: list[str]) -> _PostQS:
        """Drop posts by accounts (``@user@domain``) or by whole domains."""
        q = Takahe._identity_handles_q(handles, "author__")
        return qs.exclude(q) if q else qs

    @staticmethod
    def get_identity_ids_by_handles(handles: list[str]) -> set[int]:
        """Ids of accounts (``@user@domain``) or of everyone on whole domains."""
        q = Takahe._identity_handles_q(handles)
        if not q:
            return set()
        return set(Identity.objects.filter(q).values_list("pk", flat=True))

    @staticmethod
    def get_public_posts(local_only: bool = False) -> PostQuerySet:
        qs = (
            Post.objects.get_queryset()
            .exclude(state__in=["deleted", "deleted_fanned_out"])
            .filter(visibility__in=[0, 4])
            .filter(in_reply_to__isnull=True)
            .filter(author__restriction=0)
            .exclude(author__discoverable=False)
            .order_by("-published")
        )
        if local_only:
            qs = qs.filter(local=True)
        return qs.prefetch_related("attachments", "author", "mentions").select_related(
            "application"
        )

    @staticmethod
    def get_recent_posts(
        author_pk: int,
        viewer_pk: int | None = None,
        days: int | None = 90,
        before_pk: int | None = None,
    ):
        qs = Post.objects.exclude(state__in=["deleted", "deleted_fanned_out"]).filter(
            author_id=author_pk
        )
        if days is not None:
            since = timezone.now() - timedelta(days=days)
            qs = qs.filter(published__gte=since)
        if before_pk:
            # Keyset on (-published, -pk): resolve the cursor pk to its
            # published time and compare the tuple, so paging holds when pk
            # order != published order. Sorting by published (not pk) also
            # avoids the ORDER BY id pathology.
            boundary = (
                Post.objects.filter(pk=before_pk)
                .values_list("published", flat=True)
                .first()
            )
            if boundary is not None:
                qs = qs.filter(
                    models.Q(published__lt=boundary)
                    | models.Q(published=boundary, pk__lt=before_pk)
                )
            else:
                qs = qs.filter(pk__lt=before_pk)
        qs = qs.order_by("-published", "-pk")
        if viewer_pk and Takahe.get_is_following(viewer_pk, author_pk):
            qs = qs.exclude(visibility=3)
        else:
            qs = qs.filter(visibility__in=[0, 1, 4])
        return qs.prefetch_related("attachments", "author", "mentions").select_related(
            "application"
        )

    @staticmethod
    def filter_posts_visible_to(qs: _PostQS, viewer_pk: int | None) -> _PostQS:
        """
        Keep the posts that ``_can_view_post`` lets the viewer open. The
        author's ``anonymous_viewable`` lives in the neodb database, so a
        caller that lists posts for anonymous viewers checks it itself.
        """
        blocked = Q(author__restriction=Identity.Restriction.blocked)
        public = Q(visibility__in=[0, 1, 4])
        qs = qs.filter(author__deleted__isnull=True)
        if not viewer_pk:
            return qs.filter(public).exclude(blocked)
        own = Q(author_id=viewer_pk)
        qs = qs.filter(own | ~blocked)
        rejected_ids = Takahe.get_rejecting_ids(viewer_pk)
        if rejected_ids:
            qs = qs.exclude(author_id__in=rejected_ids)
        following = Follow.objects.filter(source_id=viewer_pk, state="accepted").values(
            "target_id"
        )
        mentioned = Post.mentions.through.objects.filter(identity_id=viewer_pk).values(
            "post_id"
        )
        return qs.filter(
            own
            | public
            | Q(visibility=2, author_id__in=following)
            | Q(pk__in=mentioned)
        )

    @staticmethod
    def _posts_by_latest(
        source: QuerySet, time_field: str, before_pk: int | None
    ) -> PostQuerySet:
        """
        Posts named by ``source`` rows (interactions or bookmarks), newest row
        first by ``time_field``, then by pk. Each post gets ``cursor_pk``, the
        pk of its newest row, which is the keyset for ``before_pk``.
        """
        latest = source.filter(post_id=OuterRef("pk")).order_by(f"-{time_field}", "-pk")
        qs = (
            Post.objects.get_queryset()
            .exclude(state__in=["deleted", "deleted_fanned_out"])
            .filter(pk__in=source.values("post_id"))
            .annotate(
                cursor_time=Subquery(latest.values(time_field)[:1]),
                cursor_pk=Subquery(latest.values("pk")[:1]),
            )
        )
        if before_pk:
            boundary = (
                source.filter(pk=before_pk).values_list(time_field, flat=True).first()
            )
            if boundary is not None:
                qs = qs.filter(
                    Q(cursor_time__lt=boundary)
                    | Q(cursor_time=boundary, cursor_pk__lt=before_pk)
                )
            else:
                qs = qs.filter(cursor_pk__lt=before_pk)
        return (
            qs.order_by("-cursor_time", "-cursor_pk")
            .prefetch_related("attachments", "author", "mentions")
            .select_related("application")
        )

    @staticmethod
    def _interactions_of(
        identity_pk: int, interaction_type: str, days: int | None = None
    ) -> QuerySet[PostInteraction]:
        qs = PostInteraction.objects.filter(
            identity_id=identity_pk,
            type=interaction_type,
            state__in=["new", "fanned_out"],
        )
        if days is not None:
            qs = qs.filter(published__gte=timezone.now() - timedelta(days=days))
        return qs

    @staticmethod
    def get_boosted_posts(
        identity_pk: int,
        viewer_pk: int | None = None,
        days: int | None = 90,
        before_pk: int | None = None,
    ) -> PostQuerySet:
        """Posts the identity boosted; ``days`` limits the boost time."""
        qs = Takahe._posts_by_latest(
            Takahe._interactions_of(identity_pk, PostInteraction.Types.boost, days),
            "published",
            before_pk,
        )
        qs = qs.filter(author__restriction=Identity.Restriction.none)
        return Takahe.filter_posts_visible_to(qs, viewer_pk)

    @staticmethod
    def get_liked_posts(identity_pk: int, before_pk: int | None = None) -> PostQuerySet:
        """Posts the identity liked and can still open, for itself to see."""
        qs = Takahe._posts_by_latest(
            Takahe._interactions_of(identity_pk, PostInteraction.Types.like),
            "published",
            before_pk,
        )
        return Takahe.filter_posts_visible_to(qs, identity_pk)

    @staticmethod
    def get_bookmarked_posts(
        identity_pk: int, before_pk: int | None = None
    ) -> PostQuerySet:
        """Posts the identity bookmarked and can still open, for itself to see."""
        qs = Takahe._posts_by_latest(
            Bookmark.objects.filter(identity_id=identity_pk), "created", before_pk
        )
        return Takahe.filter_posts_visible_to(qs, identity_pk)

    @staticmethod
    def get_group_threads(
        group_pk: int, viewer_pk: int | None = None, before_pk: int | None = None
    ):
        """
        Top-level posts a group boosted, newest first by their own date.

        The boost order is not usable here: a boost read back from the
        group's outbox carries no date, so it is stored when it is fetched.
        """
        qs = (
            Post.objects.exclude(state__in=["deleted", "deleted_fanned_out"])
            .filter(
                Q(in_reply_to__isnull=True) | Q(in_reply_to=""),
                interactions__identity_id=group_pk,
                interactions__type=PostInteraction.Types.boost,
                interactions__state__in=["new", "fanned_out"],
                visibility__in=[0, 1, 4],
                author__restriction=Identity.Restriction.none,
            )
            .distinct()
        )
        if viewer_pk:
            rejected_ids = Takahe.get_rejecting_ids(viewer_pk)
            if rejected_ids:
                qs = qs.exclude(author_id__in=rejected_ids)
        if before_pk:
            boundary = (
                Post.objects.filter(pk=before_pk)
                .values_list("published", flat=True)
                .first()
            )
            if boundary is not None:
                qs = qs.filter(
                    Q(published__lt=boundary) | Q(published=boundary, pk__lt=before_pk)
                )
            else:
                qs = qs.filter(pk__lt=before_pk)
        return qs.order_by("-published", "-pk").select_related("author", "preview_card")

    THREAD_MAX_DEPTH = 50

    @staticmethod
    def get_thread_reply_counts(post_pks: list[int]) -> dict[int, int]:
        """
        Number of public replies below each post, at any depth.

        in_reply_to is text a remote server chose, so a loop is possible;
        the depth limit ends it.
        """
        if not post_pks:
            return {}
        table = Post._meta.db_table
        with connections["takahe"].cursor() as cursor:
            cursor.execute(
                f"""
                WITH RECURSIVE thread(root, uri, depth) AS (
                    SELECT id, object_uri, 0 FROM {table}
                    WHERE id = ANY(%s) AND object_uri IS NOT NULL
                  UNION ALL
                    SELECT t.root, p.object_uri, t.depth + 1
                    FROM {table} p JOIN thread t ON p.in_reply_to = t.uri
                    WHERE t.depth < %s
                      AND p.object_uri IS NOT NULL
                      AND p.visibility IN (0, 1, 4)
                      AND p.state NOT IN ('deleted', 'deleted_fanned_out')
                )
                SELECT root, COUNT(DISTINCT uri) - 1 FROM thread GROUP BY root
                """,
                [list(post_pks), Takahe.THREAD_MAX_DEPTH],
            )
            return dict(cursor.fetchall())

    THREAD_MAX_REPLIES = 200
    THREAD_RENDER_DEPTH = 6

    @staticmethod
    def get_reply_tree(post_pk: int, identity_pk: int | None) -> list[Post]:
        """
        Replies to a post with their own replies attached as
        ``thread_replies``, one query per level.

        Every direct reply is returned, as in the flat list. The levels
        below are loaded with them while the total stays within
        THREAD_MAX_REPLIES and THREAD_RENDER_DEPTH. A level is attached
        whole or not at all, so a reply shows all of its replies or none;
        its reply count shows the ones not loaded, and opening it loads them.
        """
        replies = list(
            Takahe.get_replies_for_posts([post_pk], identity_pk).prefetch_related(
                "attachments"
            )
        )
        seen = {post_pk} | {p.pk for p in replies}
        level = replies
        budget = Takahe.THREAD_MAX_REPLIES - len(replies)
        for _ in range(Takahe.THREAD_RENDER_DEPTH - 1):
            by_uri = {p.object_uri: p for p in level if p.object_uri}
            if not by_uri or budget <= 0:
                break
            children = list(
                Takahe.get_replies_for_posts(
                    [p.pk for p in level], identity_pk
                ).prefetch_related("attachments")[: budget + 1]
            )
            if len(children) > budget:
                break
            children = [p for p in children if p.pk not in seen]
            for child in children:
                seen.add(child.pk)
                parent = by_uri[child.in_reply_to]
                parent.thread_replies = [*(parent.thread_replies or []), child]
            budget -= len(children)
            level = children
        flat: list[Post] = []
        stack = list(replies)
        while stack:
            node = stack.pop()
            flat.append(node)
            stack.extend(node.thread_replies or [])
        if identity_pk:
            Takahe.prefetch_interaction_flags(flat, identity_pk)
        else:
            Takahe.prefetch_rsvp(flat, None)
        return replies

    @staticmethod
    def get_boosting_group(post: Post) -> Identity | None:
        """The group a top-level post was posted to, if a group boosted it."""
        if post.in_reply_to:
            return None
        boost = (
            PostInteraction.objects.filter(
                post=post,
                type=PostInteraction.Types.boost,
                state__in=["new", "fanned_out"],
                identity__actor_type="group",
            )
            .select_related("identity")
            .order_by("pk")
            .first()
        )
        return boost.identity if boost else None

    @staticmethod
    def pin_hashtag_for_user(identity_pk: int, hashtag: str):
        tag = Hashtag.ensure_hashtag(hashtag)
        identity = Identity.objects.get(pk=identity_pk)
        feature, created = identity.hashtag_features.get_or_create(hashtag=tag)
        if created:
            identity.fanout("tag_featured", subject_hashtag=tag)

    @staticmethod
    def unpin_hashtag_for_user(identity_pk: int, hashtag: str):
        identity = Identity.objects.get(pk=identity_pk)
        featured = HashtagFeature.objects.filter(
            identity=identity, hashtag_id=hashtag
        ).first()
        if featured:
            identity.fanout("tag_unfeatured", subject_hashtag_id=hashtag)
            featured.delete()

    @staticmethod
    def get_or_create_app(
        name: str,
        website: str,
        redirect_uris: str,
        owner_pk: int,
        scopes: str = "read write follow",
        client_id: str | None = None,
    ):
        client_id = client_id or (
            "app-" + b62_encode(owner_pk).zfill(11) + "-" + secrets.token_urlsafe(16)
        )
        client_secret = secrets.token_urlsafe(40)
        return Application.objects.get_or_create(
            client_id=client_id,
            defaults={
                "name": name,
                "website": website,
                "client_secret": client_secret,
                "redirect_uris": redirect_uris,
                "scopes": scopes,
            },
        )[0]

    @staticmethod
    def get_apps(owner_pk: int):
        return Application.objects.filter(
            name__startswith="app-" + b62_encode(owner_pk).zfill(11)
        )

    @staticmethod
    def refresh_token(app: Application, owner_pk: int, user_pk) -> str:
        # atomic, so the app never appears token-less to a concurrent reader
        # (webhook delivery drops webhooks of apps without a token)
        with transaction.atomic(using="takahe"):
            tk = Token.objects.filter(application=app, identity_id=owner_pk).first()
            if tk:
                tk.delete()
            return Token.objects.create(
                application=app,
                identity_id=owner_pk,
                user_id=user_pk,
                scopes=list(DEV_CONSOLE_SCOPES),
                token=secrets.token_urlsafe(43),
            ).token

    @staticmethod
    def get_token(token: str) -> Token | None:
        return Token.objects.filter(token=token).first()

    @staticmethod
    def bookmark(post_pk: int, identity_pk: int):
        Bookmark.objects.get_or_create(post_id=post_pk, identity_id=identity_pk)

    @staticmethod
    def report_post(post: Post, reporter_pk: int, reason: str):
        src = Identity.objects.get(pk=reporter_pk)
        Report.objects.create(
            subject_identity=post.author,
            subject_post=post,
            source_identity=src,
            source_domain=src.domain,
            type="other",
            complaint=reason,
            forward=not post.local,
        )

    @staticmethod
    def get_poll_info(post, identity_pk: int | None):
        type_data = post.type_data if isinstance(post.type_data, dict) else {}
        voted = (
            set(
                post.interactions.filter(
                    identity_id=identity_pk,
                    type="vote",
                    state__in=["new", "fanned_out"],
                ).values_list("value", flat=True)
            )
            if identity_pk is not None
            else set()
        )
        end_time_str = type_data.get("end_time")
        try:
            end_time = parse_datetime(end_time_str) if end_time_str else None
        except ValueError:
            end_time = None
        info = type_data.copy()
        info["options"] = [
            {**option, "chosen": option.get("name") in voted}
            for option in type_data.get("options", [])
            if isinstance(option, dict)
        ]
        info["end_time"] = end_time
        info["ended"] = timezone.now() > end_time if end_time else False
        info["voted"] = bool(
            identity_pk is not None and (post.author_id == identity_pk or bool(voted))
        )
        info["can_vote"] = bool(
            identity_pk is not None
            and post.author_id != identity_pk
            and not info["ended"]
            and not info["voted"]
        )
        return info

    @staticmethod
    def vote_post(post, identity_pk, choices):
        end_time_str = post.type_data.get("end_time")
        try:
            end_time = parse_datetime(end_time_str) if end_time_str else None
        except ValueError:
            end_time = None
        if end_time and timezone.now() > end_time:
            raise ValueError("Poll has ended")
        if post.author_id == identity_pk:
            raise ValueError("Cannot vote on your own poll")
        if Takahe.get_is_blocking(
            post.author_id, identity_pk
        ) or Takahe.get_is_blocking(identity_pk, post.author_id):
            raise ValueError("Cannot vote on this poll")
        options = [o["name"] for o in post.type_data["options"]]
        choices = set(choices)
        if not choices:
            raise ValueError("No choice")
        for choice in choices:
            if choice not in options:
                raise ValueError(f"Invalid choice: {choice}")
        if post.type_data.get("mode") == "oneOf" and len(choices) > 1:
            raise ValueError("Only one choice is allowed")
        identity = Identity.objects.get(pk=identity_pk)
        with transaction.atomic(using="takahe"):
            # same rules as takahe's create_votes: lock the poll so a double
            # submit cannot record two vote sets
            locked = Post.objects.select_for_update().get(pk=post.pk)
            if locked.interactions.filter(
                identity_id=identity_pk, type="vote"
            ).exists():
                raise ValueError("Already voted")
            for choice in choices:
                vote = PostInteraction.objects.create(
                    identity_id=identity_pk,
                    post=locked,
                    type=PostInteraction.Types.vote,
                    # the value column is 50 characters, as in takahe
                    value=choice[:50],
                )
                vote.object_uri = f"{identity.actor_uri}#votes/{vote.id}"
                vote.save()
            locked.calculate_type_data()
        # the caller renders its own instance right away
        post.type_data = locked.type_data


def delete_posts_later(post_pks: list[int], attempt: int) -> None:
    Takahe.delete_posts(post_pks, attempt)
