import copy
import logging
from typing import TYPE_CHECKING

import httpx
from django.db import models

from activities.models.timeline_event import TimelineEvent
from core.exceptions import ActivityPubDeliveryError
from core.files import SSRFAttemptError
from core.ld import canonicalise
from stator.exceptions import TryAgainLater
from stator.models import State, StateField, StateGraph, StatorModel
from users.models import Block, FollowStates, Identity
from users.models.system_actor import SystemActor

if TYPE_CHECKING:
    from activities.models.post_interaction import PostInteraction

logger = logging.getLogger(__name__)


# How long a Delete(actor) keeps being retried at an unreachable peer, against
# the three days every other fan-out gets.
IDENTITY_DELETED_MAX_AGE = 86400


class FanOutStates(StateGraph):
    new = State(try_interval=600)
    sent = State(delete_after=86400)
    skipped = State(delete_after=86400)
    failed = State(delete_after=86400)

    new.transitions_to(sent)
    new.transitions_to(skipped)
    new.times_out_to(failed, seconds=86400 * 3)

    @classmethod
    def _handle_group_actor_auto_boost(cls, identity: "Identity", post):
        """
        Handles automatic boosting for group actors
        """
        from activities.models import Post, PostInteraction, PostInteractionStates

        # Don't boost your own posts, or non-public posts
        if post.author_id == identity.id or post.visibility in [
            Post.Visibilities.followers,
            Post.Visibilities.mentioned,
        ]:
            return

        # Don't boost if this group already boosted this post
        if PostInteraction.objects.filter(
            identity=identity,
            post=post,
            type=PostInteraction.Types.boost,
            state__in=PostInteractionStates.group_active(),
        ).exists():
            return

        # Create a new boost interaction
        boost = PostInteraction.objects.create(
            identity=identity,
            post=post,
            type=PostInteraction.Types.boost,
        )
        boost.transition_perform(PostInteractionStates.new)

    @classmethod
    def _handle_group_actor_remove_boost(cls, identity: "Identity", post):
        """
        Removes any boosts by a group actor for a given post.
        """
        from activities.models import PostInteraction, PostInteractionStates

        boosts = PostInteraction.objects.filter(
            identity=identity,
            post=post,
            type=PostInteraction.Types.boost,
            state__in=PostInteractionStates.group_active(),
        )
        PostInteraction.transition_perform_queryset(
            boosts, PostInteractionStates.undone
        )

    @classmethod
    def _deliver(
        cls,
        sender: "Identity | SystemActor",
        instance: "FanOut",
        body: dict,
    ) -> State | None:
        """
        Sends body to the recipient's inbox, signed by sender.

        Returns a terminal state if it was refused for good, None to carry on,
        and raises TryAgainLater if another attempt can still succeed.
        """
        try:
            sender.signed_request(
                method="post",
                uri=(instance.identity.shared_inbox_uri or instance.identity.inbox_uri),
                body=body,
            )
        except SSRFAttemptError as error:
            # an inbox on a non-public address never becomes deliverable
            logger.info("FanOut %s was blocked: %s", instance.pk, error)
            return cls.failed
        except httpx.RequestError:
            raise TryAgainLater() from None
        except ActivityPubDeliveryError as error:
            if error.retryable:
                logger.info("FanOut %s was deferred: %s", instance.pk, error)
                raise TryAgainLater() from None
            # Resending the same activity cannot resolve any other 4xx
            logger.info("FanOut %s was refused: %s", instance.pk, error)
            return cls.failed
        return None

    @classmethod
    def _deliver_rsvp(cls, instance: "FanOut", interaction: "PostInteraction") -> State:
        """
        Sends the activity an answer to an event queued: from a member here
        to the organizer, or the organizer's Accept to a peer who joined.
        """
        post = interaction.post
        if not instance.subject_document or post.type != post.Types.event:
            return cls.skipped
        # a change of answer queues an Undo or Leave and then the new one,
        # which must arrive in that order
        if FanOut.objects.filter(
            subject_post_interaction=interaction,
            state=cls.new,
            pk__lt=instance.pk,
        ).exists():
            raise TryAgainLater()
        sender = (
            interaction.identity
            if interaction.identity.local
            else interaction.post.author
        )
        if not sender.local:
            return cls.skipped
        body = canonicalise(copy.deepcopy(instance.subject_document))
        return cls._deliver(sender, instance, body) or cls.sent

    @classmethod
    def handle_new(cls, instance: "FanOut"):
        """
        Sends the fan-out to the right inbox.
        """
        from activities.models import Post, PostInteraction

        # Don't try to fan out to identities that are not fetched yet
        if not (instance.identity.local or instance.identity.inbox_uri):
            return

        match (instance.type, instance.identity.local):
            # Handle creating/updating local posts
            case ((FanOut.Types.post | FanOut.Types.post_edited), True):
                post = instance.subject_post
                # If the author of the post is blocked or muted, skip out
                if (
                    Block.objects.active()
                    .filter(source=instance.identity, target=post.author)
                    .exists()
                ):
                    return cls.skipped
                # A reply is added only when we follow its author and it
                # mentions someone we follow, the author, or ourselves.
                add = True
                mentioned = {identity.id for identity in post.mentions.all()}
                if post.in_reply_to:
                    followed = set(
                        instance.identity.outbound_follows.filter(
                            state__in=FollowStates.group_active()
                        ).values_list("target_id", flat=True)
                    )
                    interested_in = followed.union(
                        {post.author_id, instance.identity_id}
                    )
                    add = (post.author_id in followed) and (
                        bool(mentioned.intersection(interested_in))
                    )
                if add:
                    TimelineEvent.add_post(
                        identity=instance.identity,
                        post=post,
                    )
                # We might have been mentioned
                if (
                    instance.identity.id in mentioned
                    and instance.identity_id != post.author_id
                ):
                    TimelineEvent.add_mentioned(
                        identity=instance.identity,
                        post=post,
                    )
                # We might have been quoted
                if post.quote_url:
                    quoted_post = (
                        Post.objects.filter(object_uri=post.quote_url)
                        .only("pk", "author_id")
                        .first()
                    )
                    if (
                        quoted_post
                        and quoted_post.author_id == instance.identity_id
                        and instance.identity_id != post.author_id
                    ):
                        TimelineEvent.add_quoted(
                            identity=instance.identity,
                            post=post,
                        )

                # Handle group actor automatic boosting
                if instance.identity.is_group:
                    cls._handle_group_actor_auto_boost(instance.identity, post)

            # Handle sending remote posts create
            case (FanOut.Types.post, False):
                post = instance.subject_post
                # Sign it (HTTP and, for public posts, LD) and send it
                if state := cls._deliver(
                    post.author, instance, post.to_fan_out_ap(instance.type)
                ):
                    return state

            # Handle sending remote posts update
            case (FanOut.Types.post_edited, False):
                post = instance.subject_post
                # Sign it (HTTP and, for public posts, LD) and send it
                if state := cls._deliver(
                    post.author, instance, post.to_fan_out_ap(instance.type)
                ):
                    return state

            # Handle deleting local posts
            case (FanOut.Types.post_deleted, True):
                if instance.identity.is_group:
                    cls._handle_group_actor_remove_boost(
                        instance.identity, instance.subject_post
                    )

            # Handle sending remote post deletes
            case (FanOut.Types.post_deleted, False):
                post = instance.subject_post
                # Send it to the remote inbox; a 4xx is expected if the remote
                # processed our identity deletion earlier. A retraction carries
                # its document, because the post no longer shows its old audience.
                if state := cls._deliver(
                    post.author,
                    instance,
                    instance.subject_document or post.to_fan_out_ap(instance.type),
                ):
                    return state

            # answers to events go to peers only
            case (
                (FanOut.Types.interaction | FanOut.Types.undo_interaction),
                True,
            ) if instance.subject_post_interaction.type == PostInteraction.Types.rsvp:
                return cls.skipped

            case (
                (FanOut.Types.interaction | FanOut.Types.undo_interaction),
                False,
            ) if instance.subject_post_interaction.type == PostInteraction.Types.rsvp:
                return cls._deliver_rsvp(instance, instance.subject_post_interaction)

            # Handle local boosts/likes
            case (FanOut.Types.interaction, True):
                interaction = instance.subject_post_interaction
                # If the author of the interaction is blocked or their notifications
                # are muted, skip out
                if (
                    Block.objects.active()
                    .filter(
                        models.Q(mute=False) | models.Q(include_notifications=True),
                        source=instance.identity,
                        target=interaction.identity,
                    )
                    .exists()
                ):
                    return cls.skipped
                # If blocked/muted the underlying post author, skip out
                if (
                    Block.objects.active()
                    .filter(
                        source=instance.identity,
                        target_id=interaction.post.author_id,
                    )
                    .exists()
                ):
                    return cls.skipped
                # Make a timeline event directly
                TimelineEvent.add_post_interaction(
                    identity=instance.identity,
                    interaction=interaction,
                )

                # If this is a boost and the identity is a group, also boost the post
                if (
                    instance.identity.is_group
                    and interaction.type == PostInteraction.Types.boost
                ):
                    cls._handle_group_actor_auto_boost(
                        instance.identity, interaction.post
                    )

            # Handle sending remote boosts/likes/votes/pins
            case (FanOut.Types.interaction, False):
                interaction = instance.subject_post_interaction
                # Send it to the remote inbox
                if interaction.type == interaction.Types.vote:
                    body = interaction.to_create_ap()
                elif interaction.type == interaction.Types.pin:
                    body = interaction.to_add_ap()
                else:
                    body = interaction.to_ap()
                if state := cls._deliver(
                    interaction.identity, instance, canonicalise(body)
                ):
                    return state

            # Handle undoing local boosts/likes
            case (FanOut.Types.undo_interaction, True):  # noqa:F841
                interaction = instance.subject_post_interaction

                # Delete any local timeline events
                TimelineEvent.delete_post_interaction(
                    identity=instance.identity,
                    interaction=interaction,
                )

                # If this is a boost and the identity is a group
                # and the post itself is not in the group's timeline
                if (
                    interaction.type == PostInteraction.Types.boost
                    and instance.identity.is_group
                    and not TimelineEvent.objects.filter(
                        identity=instance.identity,
                        subject_post=instance.subject_post,
                        type__in=[
                            TimelineEvent.Types.post,
                            TimelineEvent.Types.mentioned,
                        ],
                    ).exists()
                ):
                    cls._handle_group_actor_remove_boost(
                        instance.identity, interaction.post
                    )

            # Handle sending remote undoing boosts/likes/pins
            case (FanOut.Types.undo_interaction, False):  # noqa:F841
                interaction = instance.subject_post_interaction
                # Send an undo to the remote inbox
                if interaction.type == interaction.Types.pin:
                    body = interaction.to_remove_ap()
                else:
                    body = interaction.to_undo_ap()
                if state := cls._deliver(
                    interaction.identity, instance, canonicalise(body)
                ):
                    return state

            # Handle sending identity edited to remote
            case (FanOut.Types.identity_edited, False):
                identity = instance.subject_identity
                if state := cls._deliver(
                    identity, instance, canonicalise(identity.to_update_ap())
                ):
                    return state

            # Handle sending identity deleted to remote
            case (FanOut.Types.identity_deleted, False):
                identity = instance.subject_identity
                try:
                    if state := cls._deliver(
                        identity, instance, canonicalise(identity.to_delete_ap())
                    ):
                        return state
                except TryAgainLater:
                    # A peer that has refused the news for a day is not going
                    # to take it on the 400th attempt, and the actor endpoint
                    # tells it the same thing whenever it asks.
                    if instance.state_age > IDENTITY_DELETED_MAX_AGE:
                        logger.info(
                            "FanOut %s abandoned: peer unreachable for %ss",
                            instance.pk,
                            int(instance.state_age),
                        )
                        return cls.failed
                    raise

            # Handle move for local follower
            case (FanOut.Types.identity_moved, True):
                from users.services import IdentityService

                identity = instance.subject_identity
                if identity.has_moved() and identity.aliases:
                    follower = IdentityService(instance.identity)
                    new_identity = Identity.by_actor_uri(identity.aliases[0])
                    follower.unfollow(identity)
                    follower.follow(new_identity)

            # Handle sending identity moved to remote
            case (FanOut.Types.identity_moved, False):
                identity = instance.subject_identity
                if identity.has_moved() and identity.aliases:
                    if state := cls._deliver(
                        identity, instance, canonicalise(identity.to_move_ap())
                    ):
                        return state

            # Sending identity edited/deleted to local is a no-op
            case (FanOut.Types.identity_edited, True):
                pass
            case (FanOut.Types.identity_deleted, True):
                pass

            # Created identities make a timeline event
            case (FanOut.Types.identity_created, True):
                TimelineEvent.add_identity_created(
                    identity=instance.identity,
                    new_identity=instance.subject_identity,
                )

            case (FanOut.Types.tag_featured, True):
                pass

            case (FanOut.Types.tag_featured, False):
                identity = instance.subject_identity
                if state := cls._deliver(
                    identity,
                    instance,
                    canonicalise(instance.subject_hashtag.to_add_ap(identity)),
                ):
                    return state

            case (FanOut.Types.tag_unfeatured, True):
                pass

            case (FanOut.Types.tag_unfeatured, False):
                identity = instance.subject_identity
                if state := cls._deliver(
                    identity,
                    instance,
                    canonicalise(instance.subject_hashtag.to_remove_ap(identity)),
                ):
                    return state

            # Forward a third-party LD-signed activity concerning a local
            # thread (AP 7.1.2). The document is re-sent exactly as
            # received - its LD signature authenticates the true author -
            # while the system actor provides the delivery HTTP signature.
            case (FanOut.Types.forward, False):
                if not instance.subject_document:
                    return cls.skipped
                if state := cls._deliver(
                    SystemActor(), instance, instance.subject_document
                ):
                    return state

            # Forwards are only ever created for remote followers
            case (FanOut.Types.forward, True):
                return cls.skipped

            case _:
                raise ValueError(
                    f"Cannot fan out with type {instance.type} local={instance.identity.local}"
                )

        return cls.sent


class FanOut(StatorModel):
    """
    An activity that needs to get to an inbox somewhere.
    """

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
        tag_featured = "tag_featured"
        tag_unfeatured = "tag_unfeatured"
        forward = "forward"

    state = StateField(FanOutStates)

    # The user this event is targeted at
    # We always need this, but if there is a shared inbox URL on the user
    # we'll deliver to that and won't have fanouts for anyone else with the
    # same one.
    identity = models.ForeignKey(
        "users.Identity",
        on_delete=models.CASCADE,
        related_name="fan_outs",
    )

    # What type of activity it is
    type = models.CharField(max_length=100, choices=Types.choices)

    # Links to the appropriate objects
    subject_post = models.ForeignKey(
        "activities.Post",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="fan_outs",
    )
    subject_post_interaction = models.ForeignKey(
        "activities.PostInteraction",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="fan_outs",
    )
    subject_identity = models.ForeignKey(
        "users.Identity",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="subject_fan_outs",
    )
    subject_hashtag = models.ForeignKey(
        "activities.Hashtag",
        on_delete=models.CASCADE,
        blank=True,
        null=True,
        related_name="fan_outs",
    )

    # For forwards: the original LD-signed document to re-deliver verbatim.
    # Deliberately not tied to subject_post so forwarded deletes survive
    # the deletion of our local copy.
    subject_document = models.JSONField(blank=True, null=True)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
