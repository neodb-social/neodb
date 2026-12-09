import datetime
import hashlib
import logging
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlparse

from core.event_time import (
    RSVP_ACCEPT,
    RSVP_JOIN,
    needs_approval,
    parse_time,
    rsvp_dialect,
    takes_attendees,
)
from core.exceptions import ActivityPubFormatError, ActorMismatchError
from core.ld import (
    format_ld_date,
    get_first_concrete_type,
    get_str_or_id,
    parse_ld_date,
)
from core.snowflake import Snowflake
from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from stator.models import State, StateField, StateGraph, StatorModel

from activities.models.fan_out import FanOut, FanOutStates
from activities.models.post import Post, PostStates
from activities.models.post_types import QuestionData, vote_value
from activities.models.timeline_event import TimelineEvent
from users.models import Block, Follow, FollowStates, Identity

logger = logging.getLogger(__name__)

# the answers of an rsvp interaction, in its value
RSVP_GOING = "going"
RSVP_MAYBE = "maybe"
RSVP_DECLINED = "declined"
RSVP_ANSWERS = (RSVP_GOING, RSVP_MAYBE, RSVP_DECLINED)
# what the organizer said to a Join of a member here, in its metadata
RSVP_PENDING = "pending"
RSVP_ACCEPTED = "accepted"
RSVP_REJECTED = "rejected"
# the answer each activity of a peer gives, by lowercased type
_RSVP_FROM_AP = {
    "join": RSVP_GOING,
    "accept": RSVP_GOING,
    "tentativeaccept": RSVP_MAYBE,
    "reject": RSVP_DECLINED,
    "tentativereject": RSVP_DECLINED,
}
_RSVP_TO_AP = {
    RSVP_GOING: "Accept",
    RSVP_MAYBE: "TentativeAccept",
    RSVP_DECLINED: "Reject",
}
_DELETED_POST_STATES = ("deleted", "deleted_fanned_out")


def _answer_time(value: Any) -> datetime.datetime | None:
    """When a peer published an answer, or a Leave or Undo of it: in UTC
    and not after now. None when it is missing or does not parse."""
    when = parse_time(value)
    if when is None:
        return None
    return min(when.astimezone(datetime.UTC), timezone.now())


def _kept_time(meta: dict[str, Any], *keys: str) -> datetime.datetime | None:
    """The latest of the times kept under ``keys`` in an answer's metadata."""
    times = [_answer_time(meta.get(key)) for key in keys]
    return max((t for t in times if t is not None), default=None)


class PostInteractionStates(StateGraph):
    new = State(try_interval=300)
    fanned_out = State(externally_progressed=True)
    undone = State(try_interval=300)
    undone_fanned_out = State(delete_after=24 * 60 * 60)

    new.transitions_to(fanned_out)
    fanned_out.transitions_to(undone)
    undone.transitions_to(undone_fanned_out)
    new.transitions_to(undone_fanned_out)

    @classmethod
    def group_active(cls):
        return [cls.new, cls.fanned_out]

    @classmethod
    def handle_new(cls, instance: "PostInteraction"):
        """
        Creates all needed fan-out objects for a new PostInteraction.
        """
        # Boost: send a copy to all people who follow this user (limiting
        # to just local follows if it's a remote boost)
        # Pin: send Add activity to all people who follow this user

        if instance.type == PostInteraction.Types.rsvp:
            return cls.handle_rsvp(instance)
        # Discard if blocked
        if Block.maybe_get(
            source=instance.post.author_id,
            target=instance.identity_id,
            require_active=True,
        ):
            return cls.undone_fanned_out
        # Boost: add TimelineEvent for local booster and remote group
        if instance.type == PostInteraction.Types.boost and (
            instance.identity.local or instance.identity.actor_type == "group"
        ):
            TimelineEvent.objects.create(
                identity=instance.identity,
                type=TimelineEvent.Types.boost,
                subject_identity=instance.identity,
                subject_post=instance.post,
                subject_post_interaction=instance,
            )
        if instance.type == instance.Types.boost or instance.type == instance.Types.pin:
            for target in instance.get_targets():
                FanOut.objects.create(
                    type=FanOut.Types.interaction,
                    identity=target,
                    subject_post=instance.post,
                    subject_post_interaction=instance,
                )
        # Like: send a copy to the original post author only,
        # if the liker is local or they are
        elif instance.type == instance.Types.like:
            if (
                instance.identity.local or instance.post.local
            ) and instance.identity_id != instance.post.author_id:
                FanOut.objects.create(
                    type=FanOut.Types.interaction,
                    identity_id=instance.post.author_id,
                    subject_post=instance.post,
                    subject_post_interaction=instance,
                )
        # Vote: send a copy of the vote to the original
        # post author only if it's a local interaction
        # to a non local post
        elif instance.type == instance.Types.vote:
            if instance.identity.local and not instance.post.local:
                FanOut.objects.create(
                    type=FanOut.Types.interaction,
                    identity_id=instance.post.author_id,
                    subject_post=instance.post,
                    subject_post_interaction=instance,
                )
        else:
            raise ValueError("Cannot fan out unknown type")
        settings.NEODB_MQ.enqueue(
            "takahe.ap_handlers.post_interacted",
            instance.pk,
            instance.type,
            instance.post.pk,
            instance.identity_id,
        )
        return cls.fanned_out

    @classmethod
    def handle_undone(cls, instance: "PostInteraction"):
        """
        Creates all needed fan-out objects to undo a PostInteraction.
        """
        # Undo Boost: send a copy to all people who follow this user
        # Undo Pin: send a Remove activity to all people who follow this user
        if instance.type == PostInteraction.Types.rsvp:
            return cls.handle_rsvp(instance)
        if instance.type == instance.Types.boost or instance.type == instance.Types.pin:
            for follow in instance.identity.inbound_follows.select_related(
                "source", "target"
            ):
                if follow.source.local or follow.target.local:
                    FanOut.objects.create(
                        type=FanOut.Types.undo_interaction,
                        identity_id=follow.source_id,
                        subject_post=instance.post,
                        subject_post_interaction=instance,
                    )
        # Undo Like: send a copy to the original post author only
        elif instance.type == instance.Types.like:
            FanOut.objects.create(
                type=FanOut.Types.undo_interaction,
                identity_id=instance.post.author_id,
                subject_post=instance.post,
                subject_post_interaction=instance,
            )
        # Vote: no fan-out needed for undo (votes can reach here when
        # a post is deleted and all its interactions are bulk-transitioned
        # to undone)
        elif instance.type == instance.Types.vote:
            pass
        else:
            raise ValueError("Cannot fan out unknown type")
        # And one for themselves if they're local and it's a boost
        if instance.type == PostInteraction.Types.boost and instance.identity.local:
            FanOut.objects.create(
                identity_id=instance.identity_id,
                type=FanOut.Types.undo_interaction,
                subject_post=instance.post,
                subject_post_interaction=instance,
            )
        settings.NEODB_MQ.enqueue(
            "takahe.ap_handlers.post_uninteracted",
            instance.pk,
            instance.type,
            instance.post.pk,
            instance.identity_id,
        )
        return cls.undone_fanned_out

    @classmethod
    def handle_rsvp(cls, instance: "PostInteraction") -> None:
        """
        Sends what an answer to an event, given or taken back, owes a peer.

        NeoDB changes the answer in place and sets the state again, maybe
        while this runs on an older copy; so the row is read again under a
        lock, and the state is set here, in the same transaction, rather
        than by the stator after it.
        """
        with transaction.atomic():
            # the post first, then the row, as everywhere answers change
            Post.objects.select_for_update(no_key=True).filter(
                pk=instance.post_id
            ).first()
            row = (
                PostInteraction.objects.select_for_update(of=("self",))
                .select_related("identity", "post", "post__author")
                .filter(pk=instance.pk)
                .first()
            )
            if row is None or row.state not in [cls.new, cls.undone]:
                return None
            active = row.state == cls.new
            row.fan_out_rsvp(active)
            row.notify_organizer(active)
            row.transition_perform(cls.fanned_out if active else cls.undone_fanned_out)
        return None


class PostInteraction(StatorModel):
    """
    Handles both boosts and likes
    """

    class Types(models.TextChoices):
        like = "like"
        boost = "boost"
        vote = "vote"
        pin = "pin"
        # an answer to an Event post, going, maybe or declined in value
        rsvp = "rsvp"

    id = models.BigIntegerField(
        primary_key=True,
        default=Snowflake.generate_post_interaction,
    )

    # The state the boost is in
    state = StateField(PostInteractionStates)

    # The canonical object ID
    object_uri = models.CharField(max_length=500, blank=True, null=True, unique=True)

    # What type of interaction it is
    type = models.CharField(max_length=100, choices=Types.choices)

    # The user who boosted/liked/etc.
    identity = models.ForeignKey(
        "users.Identity",
        on_delete=models.CASCADE,
        related_name="interactions",
    )

    # The post that was boosted/liked/etc
    post = models.ForeignKey(
        "activities.Post",
        on_delete=models.CASCADE,
        related_name="interactions",
    )

    # Used to store any interaction extra text value like the vote
    # in the question/poll case
    value = models.CharField(max_length=50, blank=True, null=True)

    # What else a type keeps. rsvp: of a peer, "dialect" (join or accept);
    # of a member here to a peer's event, "sent" (the activity the peer has
    # and not taken back), "seq" (the last activity number) and "approval"
    # (pending, accepted or rejected, for a Join that the organizer approves)
    metadata = models.JSONField(blank=True, null=True)

    # When the activity was originally created (as opposed to when we received it)
    # Mastodon only seems to send this for boosts, not likes
    published = models.DateTimeField(default=timezone.now)

    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["type", "identity", "post"])]

    def transition_attempt(self) -> State | None:
        """
        As for every stator model. But handle_rsvp sets the state of an
        answer itself, and NeoDB may set it again in the meantime; the next
        attempt that the stator then schedules would hold that change back
        by one interval, so it is taken back when the state changed since
        this attempt began.
        """
        changed = self.state_changed
        result = super().transition_attempt()
        if result is None and self.type == self.Types.rsvp:
            PostInteraction.objects.filter(pk=self.pk).exclude(
                state_changed=changed
            ).update(state_next_attempt=None)
        return result

    @classmethod
    def transition_delete_due(cls) -> int | None:
        """
        As for every stator model, but an answer to an event taken back
        stays while a delivery of it is still being tried (three days at
        most): deleting the row would delete the Leave or Undo with it.
        """
        constraints = models.Q()
        for state in cls.state_graph.deletion_states:
            constraints |= models.Q(
                state=state,
                state_changed__lte=(
                    timezone.now() - datetime.timedelta(seconds=state.delete_after)
                ),
            )
        sending = FanOut.objects.filter(
            subject_post_interaction=models.OuterRef("pk"), state="new"
        )
        select_query = (
            cls.objects.filter(
                models.Q(state_next_attempt__isnull=True)
                | models.Q(state_next_attempt__lte=timezone.now()),
                constraints,
            )
            .exclude(models.Q(type=cls.Types.rsvp) & models.Exists(sending))
            .values("pk")[: cls.DELETE_BATCH_SIZE]
        )
        return cls.objects.filter(pk__in=select_query).delete()[0]

    ### Display helpers ###

    @classmethod
    def get_post_interactions(cls, posts, identity):
        """
        Returns a dict of {interaction_type: set(post_ids)} for all the posts
        and the given identity, for use in templates.
        """
        # Bulk-fetch any of our own interactions
        ids_with_interaction_type = cls.objects.filter(
            identity=identity,
            post_id__in=[post.pk for post in posts],
            type__in=[cls.Types.like, cls.Types.boost, cls.Types.pin],
            state__in=[PostInteractionStates.new, PostInteractionStates.fanned_out],
        ).values_list("post_id", "type")
        # Make it into the return dict
        result = {}
        for post_id, interaction_type in ids_with_interaction_type:
            result.setdefault(interaction_type, set()).add(post_id)
        return result

    @classmethod
    def get_event_interactions(cls, events, identity) -> dict[str, set[str]]:
        """
        Returns a dict of {interaction_type: set(post_ids)} for all the posts
        within the events and the given identity, for use in templates.
        """
        return cls.get_post_interactions(
            [e.subject_post for e in events if e.subject_post], identity
        )

    def get_targets(self) -> Iterable[Identity]:
        """
        Returns an iterable with Identities of followers that have unique
        shared_inbox among each other to be used as target.

        When interaction is boost, only boost follows are considered,
        for pins all followers are considered.
        """
        # Start including the post author
        targets = {self.post.author}

        query = self.identity.inbound_follows.active()
        # Include all followers that are following the boosts
        if self.type == self.Types.boost:
            query = query.filter(boosts=True)
        for follow in query.select_related("source"):
            targets.add(follow.source)

        # Fetch the full blocks and remove them as targets
        for block in (
            self.identity.outbound_blocks.active()
            .filter(mute=False)
            .select_related("target")
        ):
            try:
                targets.remove(block.target)
            except KeyError:
                pass

        deduped_targets = set()
        shared_inboxes = set()
        for target in targets:
            if target.local:
                # Local targets always gets the boosts
                # despite its creator locality
                if target != self.identity:
                    deduped_targets.add(target)
            elif self.identity.local:
                # Dedupe the targets based on shared inboxes
                # (we only keep one per shared inbox)
                if not target.shared_inbox_uri:
                    deduped_targets.add(target)
                elif target.shared_inbox_uri not in shared_inboxes:
                    shared_inboxes.add(target.shared_inbox_uri)
                    deduped_targets.add(target)

        return deduped_targets

    ### Create helpers ###

    @classmethod
    def create_votes(cls, post, identity, choices) -> list["PostInteraction"]:
        votes = []
        with transaction.atomic():
            # Lock the post row so concurrent votes on the same poll
            # can't slip past the duplicate checks or clobber tallies
            post = Post.objects.select_for_update().get(pk=post.pk)
            question = post.type_data
            if not isinstance(question, QuestionData):
                raise ValueError("Validation failed: Post is not a poll")
            if post.author_id == identity.pk:
                raise ValueError("Validation failed: You can't vote in your own poll")
            if (
                Block.objects.filter(
                    source=post.author, target=identity, mute=False
                ).exists()
                or Block.objects.filter(
                    source=identity, target=post.author, mute=False
                ).exists()
            ):
                raise ValueError("Validation failed: blocked")

            if question.is_expired:
                raise ValueError("Validation failed: The poll has already ended")

            options = question.options or []
            choices = set(choices)
            if not choices:
                raise ValueError("Validation failed: No poll options chosen")
            if any(choice < 0 or choice >= len(options) for choice in choices):
                raise ValueError(
                    "Validation failed: The chosen vote option does not exist"
                )
            existing_votes = post.interactions.filter(
                identity=identity, type=cls.Types.vote
            )
            if question.mode == "anyOf":
                # Multiple-choice polls accept additional, not-yet-voted options
                voted_values = set(existing_votes.values_list("value", flat=True))
                if any(
                    vote_value(options[choice].name) in voted_values
                    for choice in choices
                ):
                    raise ValueError(
                        "Validation failed: You have already voted on this poll"
                    )
                already_voted = bool(voted_values)
            else:
                if len(choices) > 1 or existing_votes.exists():
                    raise ValueError(
                        "Validation failed: You have already voted on this poll"
                    )
                already_voted = False

            for choice in choices:
                vote = cls.objects.create(
                    identity=identity,
                    post=post,
                    type=PostInteraction.Types.vote,
                    value=vote_value(options[choice].name),
                )
                vote.object_uri = f"{identity.actor_uri}#votes/{vote.id}"
                vote.save()
                votes.append(vote)

                if not post.local:
                    options[choice].votes += 1

            if not post.local and not already_voted:
                question.voter_count += 1

            post.calculate_type_data()

        # Track remote polls so local voters get notified when they end
        if (
            not post.local
            and question.effective_end_time
            and post.state in [PostStates.fanned_out, PostStates.edited_fanned_out]
        ):
            post.transition_perform(PostStates.question_open)

        return votes

    ### RSVP ###

    @property
    def rsvp_metadata(self) -> dict[str, Any]:
        return self.metadata if isinstance(self.metadata, dict) else {}

    @property
    def rsvp_event(self) -> dict[str, Any]:
        """The AS Event of the post answered, as kept in its type_data;
        empty for any other post, as an Article also keeps its object."""
        if self.post.type != Post.Types.event:
            return {}
        data = self.post.type_data
        obj = data.get("object") if isinstance(data, dict) else None
        return obj if isinstance(obj, dict) else {}

    def _rsvp_activity(self, type_: str, seq: int, obj: Any) -> dict[str, Any]:
        # to the organizer only, never public: an answer is between the two
        return {
            "type": type_,
            "id": f"{self.identity.actor_uri}#rsvp/{self.pk}/{seq}",
            "actor": self.identity.actor_uri,
            "object": obj,
            "to": [self.post.author.actor_uri],
            "published": format_ld_date(timezone.now()),
        }

    def sync_rsvp(self, active: bool) -> list[dict[str, Any]]:
        """
        The activities that bring the organizer's server in line with this
        answer of a member here, in order; updates metadata and object_uri
        without saving.

        Join dialect: going sends Join, taking it back sends Leave; maybe
        and declined stay here. Accept dialect: Accept, TentativeAccept or
        Reject, and a change or taking it back first sends Undo of the one
        before. An event that takes no answer gets nothing, and an answer
        sent to it before is taken back.
        """
        meta = dict(self.rsvp_metadata)
        sent = meta.get("sent") if isinstance(meta.get("sent"), dict) else None
        seq = int(meta.get("seq") or 0)
        event = self.rsvp_event
        dialect = rsvp_dialect(event) if active else None
        want = None
        if dialect == RSVP_JOIN and self.value == RSVP_GOING:
            want = "Join"
        elif dialect == RSVP_ACCEPT:
            want = _RSVP_TO_AP.get(self.value or "")
        activities = []
        if sent and sent.get("type") != want:
            seq += 1
            if sent.get("type") == "Join":
                activities.append(
                    self._rsvp_activity("Leave", seq, self.post.object_uri)
                )
            else:
                activities.append(self._rsvp_activity("Undo", seq, sent))
            sent = None
            meta.pop("approval", None)
        if want and not sent:
            seq += 1
            sent = self._rsvp_activity(want, seq, self.post.object_uri)
            activities.append(sent)
            if want == "Join" and needs_approval(event):
                meta["approval"] = RSVP_PENDING
            self.object_uri = sent["id"]
        meta["seq"] = seq
        if sent:
            meta["sent"] = sent
        else:
            meta.pop("sent", None)
        self.metadata = meta
        return activities

    def to_rsvp_accept_ap(self) -> dict[str, Any]:
        """The organizer's Accept of the Join of a peer, the Join embedded
        with its id, as Mobilizon matches it."""
        author = self.post.author
        join = hashlib.sha256((self.object_uri or "").encode()).hexdigest()[:16]
        return {
            "type": "Accept",
            "id": f"{self.post.object_uri}#accept/{self.pk}/{join}",
            "actor": author.actor_uri,
            "object": {
                "type": "Join",
                "id": self.object_uri,
                "actor": self.identity.actor_uri,
                "object": self.post.object_uri,
            },
            "to": [self.identity.actor_uri],
        }

    def notify_organizer(self, active: bool) -> None:
        """Keeps the organizer's notification of this answer in line with it.
        A failure is logged and dropped: raised, it would hold the answer
        back and be tried again without end."""
        try:
            with transaction.atomic():
                TimelineEvent.sync_rsvp(self, active)
        except Exception:
            logger.exception("Unable to notify the organizer of answer %s", self.pk)

    def fan_out_rsvp(self, active: bool) -> None:
        """Queues what this answer owes a peer, and saves it."""
        if (
            self.post.state in _DELETED_POST_STATES
            or self.post.type != Post.Types.event
        ):
            return
        documents: list[dict[str, Any]] = []
        recipient = None
        if self.identity.local and not self.post.local:
            if self.identity.deleted:
                return
            documents = self.sync_rsvp(active)
            recipient = self.post.author
            self.save(update_fields=["metadata", "object_uri"])
        elif (
            active
            and self.post.local
            and not self.identity.local
            and self.value == RSVP_GOING
            and self.rsvp_metadata.get("dialect") == RSVP_JOIN
        ):
            accept = self.to_rsvp_accept_ap()
            waiting = FanOut.objects.filter(
                subject_post_interaction=self, state=FanOutStates.new
            )
            # an Accept not sent yet is sent for the Join that stands now
            if not waiting.update(subject_document=accept):
                documents = [accept]
                recipient = self.identity
        for document in documents:
            FanOut.objects.create(
                type=FanOut.Types.interaction,
                identity=recipient,
                subject_post=self.post,
                subject_post_interaction=self,
                subject_document=document,
            )

    ### ActivityPub (outbound) ###

    def to_ap(self) -> dict:
        """
        Returns the AP JSON for this object
        """
        # Create an object URI if we don't have one
        if self.object_uri is None:
            self.object_uri = self.identity.actor_uri + f"#{self.type}/{self.id}"
        if self.type == self.Types.boost:
            value = {
                "type": "Announce",
                "id": self.object_uri,
                "published": format_ld_date(self.published),
                "actor": self.identity.actor_uri,
                "object": self.post.object_uri,
                "to": "as:Public",
            }
            if self.identity.is_group and self.identity.followers_uri:
                value["cc"] = [self.identity.followers_uri]
        elif self.type == self.Types.like:
            value = {
                "type": "Like",
                "id": self.object_uri,
                "published": format_ld_date(self.published),
                "actor": self.identity.actor_uri,
                "object": self.post.object_uri,
            }
        elif self.type == self.Types.vote:
            value = {
                "type": "Note",
                "id": self.object_uri,
                "to": self.post.author.actor_uri,
                "name": self.value,
                "inReplyTo": self.post.object_uri,
                "attributedTo": self.identity.actor_uri,
            }
        elif self.type == self.Types.rsvp and self.rsvp_metadata.get("sent"):
            value = dict(self.rsvp_metadata["sent"])
        else:
            raise ValueError(f"Cannot turn {self.type} into AP")
        return value

    def to_create_ap(self):
        """
        Returns the AP JSON to create this object
        """
        object = self.to_ap()
        return {
            "to": object.get("to", []),
            "cc": object.get("cc", []),
            "type": "Create",
            "id": self.object_uri,
            "actor": self.identity.actor_uri,
            "object": object,
        }

    def to_undo_ap(self) -> dict:
        """
        Returns the AP JSON to undo this object
        """
        object = self.to_ap()
        return {
            "id": object["id"] + "/undo",
            "type": "Undo",
            "actor": self.identity.actor_uri,
            "object": object,
        }

    def to_add_ap(self):
        """
        Returns the AP JSON to add a pin interaction to the featured collection
        """
        return {
            "id": f"{self.identity.actor_uri}collections/featured/#add/post/{self.post.pk}",
            "type": "Add",
            "actor": self.identity.actor_uri,
            "object": self.post.object_uri,
            "target": self.identity.actor_uri + "collections/featured/",
        }

    def to_remove_ap(self):
        """
        Returns the AP JSON to remove a pin interaction from the featured collection
        """
        return {
            "id": f"{self.identity.actor_uri}collections/featured/#remove/post/{self.post.pk}",
            "type": "Remove",
            "actor": self.identity.actor_uri,
            "object": self.post.object_uri,
            "target": self.identity.actor_uri + "collections/featured/",
        }

    ### ActivityPub (inbound) ###

    @classmethod
    def by_ap(cls, data, create=False) -> "PostInteraction":
        """
        Retrieves a PostInteraction instance by its ActivityPub JSON object.

        Optionally creates one if it's not present.
        Raises KeyError if it's not found and create is False.
        """
        # Do we have one with the right ID?
        try:
            boost = cls.objects.get(object_uri=data["id"])
        except cls.DoesNotExist:
            if create:
                # Resolve the author
                identity = Identity.by_actor_uri(data["actor"], create=True)
                # an interaction id is minted by its actor's server, so a row
                # cannot be registered under another host's id ahead of it
                id_host = urlparse(data["id"]).hostname
                if id_host and id_host != urlparse(data["actor"]).hostname:
                    raise ActivityPubFormatError(
                        f"Interaction {data['id']} is not on the actor's host"
                    )
                # Resolve the post
                object = data["object"]
                target = get_str_or_id(object, "inReplyTo") or get_str_or_id(object)
                post = Post.by_object_uri(target, fetch=True)
                value = None
                # Get the right type
                if data["type"].lower() == "like":
                    type = cls.Types.like
                elif data["type"].lower() == "announce":
                    type = cls.Types.boost
                elif (
                    data["type"].lower() == "create"
                    and object["type"].lower() == "note"
                    and isinstance(post.type_data, QuestionData)
                ):
                    type = cls.Types.vote
                    # Lock the post row so concurrent inbound votes can't
                    # slip past the duplicate checks (we are always inside
                    # a transaction here via handle_ap)
                    post = Post.objects.select_for_update().get(pk=post.pk)
                    question = post.type_data
                    value = object.get("name")
                    option_names = {option.name for option in (question.options or [])}
                    if not isinstance(value, str) or value not in option_names:
                        raise cls.DoesNotExist(
                            f"Invalid vote option {value!r} for question {post.id}"
                        )
                    value = vote_value(value)
                    if question.is_expired:
                        # TODO: Maybe create an expecific expired exception?
                        raise cls.DoesNotExist(
                            f"Cannot create a vote to the expired question {post.id}"
                        )

                    existing_votes = post.interactions.filter(
                        type=cls.Types.vote, identity=identity
                    )
                    if question.mode == "oneOf":
                        already_voted = existing_votes.exists()
                    else:
                        already_voted = existing_votes.filter(value=value).exists()
                    if already_voted:
                        raise cls.DoesNotExist(
                            f"The identity {identity.handle} already voted in question {post.id}"
                        )

                else:
                    raise ActivityPubFormatError(
                        f"Cannot handle AP type {data['type']}"
                    )
                # A boost would fan a private post out to the booster's
                # followers; only its author may boost it.
                if (
                    type == cls.Types.boost
                    and post.visibility
                    not in [Post.Visibilities.public, Post.Visibilities.unlisted]
                    and post.author_id != identity.pk
                ):
                    raise ActorMismatchError(f"Cannot boost non-public post {post.pk}")
                # Likes and boosts of the same post by the same identity are
                # idempotent - groups (e.g. Lemmy communities) announce a
                # new post both as Announce(Create(Page)) and as a bare
                # Announce(Page), each with its own activity id, and a repeated
                # Like must not count or notify again. Lock the post row (we
                # are always inside a transaction here via handle_ap) so
                # concurrent duplicates serialize.
                if type in [cls.Types.boost, cls.Types.like]:
                    post = Post.objects.select_for_update().get(pk=post.pk)
                    existing = cls.objects.filter(
                        identity=identity,
                        post=post,
                        type=type,
                        state__in=PostInteractionStates.group_active(),
                    ).first()
                    if existing:
                        return existing
                # Make the actual interaction
                boost = cls.objects.create(
                    object_uri=data["id"],
                    identity=identity,
                    post=post,
                    published=parse_ld_date(data.get("published", None))
                    or timezone.now(),
                    type=type,
                    value=value,
                )
            else:
                raise cls.DoesNotExist(f"No interaction with ID {data['id']}", data)
        return boost

    @classmethod
    def record_past_boost(
        cls, group: Identity, post: Post, object_uri: str
    ) -> "PostInteraction | None":
        """
        Records a boost a remote group made before anyone here followed it,
        as read back from its outbox.

        A live boost goes to every follower's home timeline; this one only
        lists the post under the group, so it is stored as already fanned
        out and nobody is notified.
        """
        with transaction.atomic():
            post = Post.objects.select_for_update().get(pk=post.pk)
            if Block.maybe_get(
                source=post.author_id, target=group.pk, require_active=True
            ):
                return None
            existing = cls.objects.filter(
                identity=group,
                post=post,
                type=cls.Types.boost,
                state__in=PostInteractionStates.group_active(),
            ).first()
            if existing:
                return existing
            if cls.objects.filter(object_uri=object_uri).exists():
                return None
            boost = cls.objects.create(
                object_uri=object_uri,
                identity=group,
                post=post,
                type=cls.Types.boost,
                published=post.published,
                state=PostInteractionStates.fanned_out,
            )
            TimelineEvent.objects.create(
                identity=group,
                type=TimelineEvent.Types.boost,
                subject_identity=group,
                subject_post=post,
                subject_post_interaction=boost,
            )
            post.calculate_stats()
        return boost

    @classmethod
    def handle_ap(cls, data):
        """
        Handles an incoming announce/like
        """
        with transaction.atomic():
            # Create it
            try:
                interaction = cls.by_ap(data, create=True)
            except cls.DoesNotExist, Post.DoesNotExist:
                # That post is gone, boss
                # TODO: Limited retry state?
                return

            if interaction and interaction.post:
                interaction.post.calculate_stats()
                interaction.post.calculate_type_data()

    @classmethod
    def handle_undo_ap(cls, data):
        """
        Handles an incoming undo for a announce/like
        """
        with transaction.atomic():
            # Find it
            try:
                interaction = cls.by_ap(data["object"])
            except cls.DoesNotExist, Post.DoesNotExist:
                # Well I guess we don't need to undo it do we
                return
            if interaction.type == cls.Types.rsvp:
                # an answer is taken back by Leave or by Undo of the answer
                return
            # Verify the actor matches
            if not interaction.identity.is_actor_uri(data["actor"]):
                raise ActorMismatchError("Actor mismatch on interaction undo")
            # Delete all events that reference it
            interaction.timeline_events.all().delete()
            # Force it into undone_fanned_out as it's not ours
            interaction.transition_perform(PostInteractionStates.undone_fanned_out)
            # Recalculate post stats
            interaction.post.calculate_stats()
            interaction.post.calculate_type_data()

    @classmethod
    def handle_add_ap(cls, data):
        """
        Handles an incoming Add activity which is a pin
        """
        target = data.get("target")
        if not target:
            return

        object = data.get("object")
        if not object:
            return

        with transaction.atomic():
            identity = Identity.by_actor_uri(data["actor"], create=True)
            # it's only a pin if the target is the identity's featured collection URI
            if identity.featured_collection_uri != target:
                return

            object_uri = get_str_or_id(object)
            if not object_uri:
                return
            post = Post.by_object_uri(object_uri, fetch=True)

            i = PostInteraction.objects.get_or_create(
                type=cls.Types.pin,
                identity=identity,
                post=post,
                defaults={"state": PostInteractionStates.new},
            )[0]
            if i.state not in PostInteractionStates.group_active():
                i.state = PostInteractionStates.new
                i.save()
            return i

    @classmethod
    def handle_remove_ap(cls, data):
        """
        Handles an incoming Remove activity which is an unpin
        """
        target = data.get("target")
        if not target:
            return

        object = data.get("object")
        if not object:
            return

        with transaction.atomic():
            identity = Identity.by_actor_uri(data["actor"], create=True)
            # it's only an unpin if the target is the identity's featured collection URI
            if identity.featured_collection_uri != target:
                return

            try:
                object_uri = get_str_or_id(object)
                if not object_uri:
                    return
                post = Post.by_object_uri(object_uri, fetch=False)
                for interaction in cls.objects.filter(
                    type=cls.Types.pin,
                    identity=identity,
                    post=post,
                    state__in=PostInteractionStates.group_active(),
                ):
                    # Force it into undone_fanned_out as it's not ours
                    interaction.transition_perform(
                        PostInteractionStates.undone_fanned_out
                    )
            except cls.DoesNotExist, Post.DoesNotExist:
                return

    ### RSVP (inbound) ###

    @staticmethod
    def rsvp_event_uri(value: Any) -> str | None:
        """The id of the event an answer names: as a string, an object with
        an id, the Event itself, or an Invite to it, as Hubzilla sends."""
        if isinstance(value, list):
            value = value[0] if len(value) == 1 else None
        if (
            isinstance(value, dict)
            and get_first_concrete_type(value.get("type")) == "invite"
        ):
            value = value.get("object")
            if isinstance(value, list):
                value = value[0] if len(value) == 1 else None
        return get_str_or_id(value) or None

    @staticmethod
    def local_event(uri: str | None) -> Post | None:
        """The local Event post at an id, unless deleted; never fetched."""
        if not uri:
            return None
        return (
            Post.objects.filter(object_uri=uri, local=True, type=Post.Types.event)
            .exclude(state__in=_DELETED_POST_STATES)
            .select_related("author")
            .first()
        )

    @classmethod
    def may_answer(cls, post: Post, identity: Identity, value: str) -> bool:
        """Whether a peer may give this answer to a local event."""
        if identity.pk == post.author_id or identity.deleted:
            return False
        if Block.exists_between(post.author, identity):
            return False
        visibility = post.visibility
        if visibility == Post.Visibilities.followers:
            # the event reaches a follower, and one it mentions, as an invitee
            if (
                not Follow.objects.filter(
                    source=identity,
                    target=post.author,
                    state__in=FollowStates.group_accepted(),
                ).exists()
                and not post.mentions.filter(pk=identity.pk).exists()
            ):
                return False
        elif visibility == Post.Visibilities.mentioned:
            if not post.mentions.filter(pk=identity.pk).exists():
                return False
        elif visibility == Post.Visibilities.local_only and not identity.local:
            return False
        event = (
            post.type_data.get("object") if isinstance(post.type_data, dict) else None
        )
        event = event if isinstance(event, dict) else {}
        # the organizer turned answers off: the event tells joinMode external
        if rsvp_dialect(event) is None:
            return False
        if value != RSVP_DECLINED and not takes_attendees(event, timezone.now()):
            return False
        return True

    @classmethod
    def handle_rsvp_ap(cls, data: dict) -> None:
        """
        A peer's answer to a local event: Join, Accept, TentativeAccept,
        Reject or TentativeReject of it. A new answer replaces the one
        before. An answer that is not allowed is dropped; a malformed one
        raises an ActivityPubError, so neither is tried again.
        """
        kind = get_first_concrete_type(data.get("type")) or ""
        value = _RSVP_FROM_AP.get(kind)
        activity_id = data.get("id")
        actor_uri = get_str_or_id(data.get("actor"))
        if value is None or not isinstance(activity_id, str) or not actor_uri:
            raise ActivityPubFormatError(f"Not an answer to an event: {kind}")
        # an answer is minted by its actor's server, as the interactions above
        id_host = urlparse(activity_id).hostname
        if not id_host or id_host != urlparse(actor_uri).hostname:
            raise ActivityPubFormatError(f"Answer {activity_id} is not on its host")
        post = cls.local_event(cls.rsvp_event_uri(data.get("object")))
        if post is None:
            logger.info("Answer %s names no local event", activity_id)
            return
        identity = Identity.by_actor_uri(actor_uri, create=True)
        with transaction.atomic():
            post = (
                Post.objects.select_for_update(no_key=True)
                .select_related("author")
                .filter(pk=post.pk)
                .first()
            )
            if post is None:
                return
            existing = cls.objects.filter(object_uri=activity_id).first()
            if existing is not None:
                if (
                    existing.type != cls.Types.rsvp
                    or existing.identity_id != identity.pk
                    or existing.post_id != post.pk
                ):
                    raise ActivityPubFormatError(
                        f"Answer {activity_id} reuses the id of another activity"
                    )
                # a redelivery, or a late copy of an answer since replaced
                return
            if not cls.may_answer(post, identity, value):
                logger.info("Answer %s to %s refused", activity_id, post.pk)
                return
            row = (
                cls.objects.filter(type=cls.Types.rsvp, identity=identity, post=post)
                .order_by("-pk")
                .first()
            )
            published = _answer_time(data.get("published"))
            told = (
                _kept_time(row.rsvp_metadata, "published", "left")
                if row is not None
                else None
            )
            if published and told and published < told:
                # a late copy of an answer since replaced or taken back
                return
            dialect = RSVP_JOIN if kind == "join" else RSVP_ACCEPT
            meta: dict[str, Any] = {"dialect": dialect}
            if published:
                meta["published"] = format_ld_date(published)
            live = row is not None and row.state in PostInteractionStates.group_active()
            if live and row.value == value and dialect != RSVP_JOIN:
                # the same answer again: keep its id for an Undo of it
                row.object_uri = activity_id
                row.metadata = meta
                row.save(update_fields=["object_uri", "metadata", "updated"])
                return
            if row is None:
                row = cls(type=cls.Types.rsvp, identity=identity, post=post)
            row.value = value
            row.object_uri = activity_id
            row.metadata = meta
            row.published = published or timezone.now()
            row.save()
            # a Join, also a repeated one, is accepted
            row.transition_perform(PostInteractionStates.new)

    @staticmethod
    def known_actor(uri: str | None) -> Identity | None:
        """The identity of an actor, through a second URI too; never made."""
        try:
            return Identity.by_actor_uri(uri)
        except Identity.DoesNotExist:
            return None

    @classmethod
    def withdraw_rsvp(
        cls,
        post: Post,
        identity: Identity,
        object_uri: str | None = None,
        published: datetime.datetime | None = None,
    ) -> None:
        """
        Takes back the answer of a peer to a local event: the one that
        stands, or only the one with this id. A Leave or Undo published
        before the answer or the Leave kept is a late copy and is dropped.
        Its time is kept, also without an answer yet or for an answer not
        kept, so an answer published before it that arrives later is
        dropped too. An Accept of the Join that is still queued is not sent.
        """
        with transaction.atomic():
            post = (
                Post.objects.select_for_update(no_key=True).filter(pk=post.pk).first()
            )
            if post is None:
                return
            row = (
                cls.objects.select_for_update()
                .filter(type=cls.Types.rsvp, identity=identity, post=post)
                .order_by("-pk")
                .first()
            )
            if row is None:
                if published is not None:
                    row = cls.objects.create(
                        type=cls.Types.rsvp,
                        identity=identity,
                        post=post,
                        metadata={"left": format_ld_date(published)},
                    )
                    row.transition_perform(PostInteractionStates.undone_fanned_out)
                return
            other = bool(object_uri) and row.object_uri != object_uri
            if other and published is None:
                return
            meta = dict(row.rsvp_metadata)
            if published is not None:
                kept = _kept_time(meta, "published", "left")
                if kept is not None and published < kept:
                    return
                meta["left"] = format_ld_date(published)
                row.metadata = meta
                row.save(update_fields=["metadata", "updated"])
            if other:
                # an Undo of an answer that has not come, or was replaced
                return
            if row.state in PostInteractionStates.group_active():
                FanOut.transition_perform_queryset(
                    FanOut.objects.filter(
                        subject_post_interaction=row, state=FanOutStates.new
                    ),
                    FanOutStates.skipped,
                )
                row.transition_perform(PostInteractionStates.undone_fanned_out)
                row.notify_organizer(False)

    @classmethod
    def handle_rsvp_leave_ap(cls, data: dict) -> None:
        """A Leave of a local event, which names the event, not the Join."""
        post = cls.local_event(cls.rsvp_event_uri(data.get("object")))
        identity = cls.known_actor(get_str_or_id(data.get("actor")))
        if post is not None and identity is not None:
            cls.withdraw_rsvp(
                post, identity, published=_answer_time(data.get("published"))
            )

    @classmethod
    def handle_rsvp_undo_ap(cls, data: dict) -> None:
        """
        An Undo of an answer. It takes back only the answer that stands: a
        late Undo of one already replaced is dropped. An Undo of a Join
        without an id works as a Leave.
        """
        inner = data.get("object")
        actor_uri = get_str_or_id(data.get("actor"))
        if not isinstance(inner, dict) or not actor_uri:
            return
        inner_actor = get_str_or_id(inner.get("actor"))
        if inner_actor and inner_actor != actor_uri:
            raise ActorMismatchError("Actor mismatch on answer undo")
        identity = cls.known_actor(actor_uri)
        if identity is None:
            return
        published = _answer_time(data.get("published"))
        inner_id = get_str_or_id(inner)
        if inner_id:
            row = (
                cls.objects.filter(
                    type=cls.Types.rsvp, object_uri=inner_id, identity=identity
                )
                .select_related("post")
                .first()
            )
            if row is not None:
                cls.withdraw_rsvp(row.post, identity, inner_id, published)
                return
            # an Undo that came before its answer: its time is kept
            post = cls.local_event(cls.rsvp_event_uri(inner.get("object")))
            if post is not None and published is not None:
                cls.withdraw_rsvp(post, identity, inner_id, published)
            return
        if get_first_concrete_type(inner.get("type")) == "join":
            post = cls.local_event(cls.rsvp_event_uri(inner.get("object")))
            if post is not None:
                cls.withdraw_rsvp(post, identity, published=published)

    def is_organizer(self, actor_uri: str | None) -> bool:
        """Whether an actor answers Joins of the peer's event answered: its
        author, or one the event names in attributedTo or organizer. The
        moderator of a Mobilizon group event, named in neither, is not."""
        if not actor_uri:
            return False
        if self.post.author.is_actor_uri(actor_uri):
            return True
        for key in ("attributedTo", "organizer"):
            named = self.rsvp_event.get(key)
            for value in named if isinstance(named, list) else [named]:
                if get_str_or_id(value) == actor_uri:
                    return True
        return False

    @classmethod
    def handle_rsvp_reply_ap(cls, data: dict, accepted: bool) -> bool:
        """
        The organizer's Accept or Reject of a Join that a member here sent
        to a peer's event, found by the id of the Join, else by who joined
        what. False when it names no such Join.
        """
        inner = data.get("object")
        join_id = get_str_or_id(inner)
        row = None
        if join_id:
            row = (
                cls.objects.filter(
                    type=cls.Types.rsvp, object_uri=join_id, identity__local=True
                )
                .select_related("post__author")
                .first()
            )
        if row is None and isinstance(inner, dict):
            joiner = get_str_or_id(inner.get("actor"))
            event_uri = cls.rsvp_event_uri(inner.get("object"))
            if joiner and join_id and join_id.startswith(joiner + "#rsvp/"):
                # a Join of ours since replaced: the reply is not to this one
                return True
            if joiner and event_uri:
                row = (
                    cls.objects.filter(
                        type=cls.Types.rsvp,
                        identity__actor_uri=joiner,
                        identity__local=True,
                        post__object_uri=event_uri,
                        post__local=False,
                        state__in=PostInteractionStates.group_active(),
                    )
                    .select_related("post__author")
                    .first()
                )
        if row is None or row.post.type != Post.Types.event:
            return False
        if not row.is_organizer(get_str_or_id(data.get("actor"))):
            raise ActorMismatchError("Only the organizer answers a Join")
        with transaction.atomic():
            Post.objects.select_for_update(no_key=True).filter(pk=row.post_id).first()
            row = cls.objects.select_for_update().filter(pk=row.pk).first()
            if row is None:
                return True
            meta = dict(row.rsvp_metadata)
            sent = meta.get("sent")
            # a Join since taken back keeps no approval
            if isinstance(sent, dict) and sent.get("type") == "Join":
                meta["approval"] = RSVP_ACCEPTED if accepted else RSVP_REJECTED
                row.metadata = meta
                row.save(update_fields=["metadata", "updated"])
        return True

    @classmethod
    def handle_rsvp_reference_ap(cls, data: dict) -> bool:
        """
        An Accept or Reject whose object is only an id: of a Join a member
        here sent, or of a local event (Friendica). False for any other id,
        which is left to the Follow handlers.
        """
        ref = get_str_or_id(data.get("object"))
        if not ref:
            return False
        kind = get_first_concrete_type(data.get("type"))
        if cls.objects.filter(
            type=cls.Types.rsvp, object_uri=ref, identity__local=True
        ).exists():
            return cls.handle_rsvp_reply_ap(data, accepted=kind == "accept")
        if cls.local_event(ref) is not None:
            cls.handle_rsvp_ap(data)
            return True
        return False

    ### Mastodon API ###

    def to_mastodon_status_json(self, interactions=None, identity=None):
        """
        This wraps Posts in a fake Status for boost interactions.
        """
        if self.type != self.Types.boost:
            raise ValueError(
                f"Cannot make status JSON for interaction of type {self.type}"
            )
        # Make a fake post for this boost (because mastodon treats boosts as posts)
        post_json = self.post.to_mastodon_json(
            interactions=interactions, identity=identity
        )
        return {
            "id": f"{self.pk}",
            "uri": post_json["uri"],
            "created_at": format_ld_date(self.published),
            "account": self.identity.to_mastodon_json(),
            "content": "",
            "visibility": post_json["visibility"],
            "sensitive": post_json["sensitive"],
            "spoiler_text": post_json["spoiler_text"],
            "media_attachments": [],
            "mentions": [],
            "tags": [],
            "emojis": [],
            "reblogs_count": 0,
            "favourites_count": 0,
            "replies_count": 0,
            "url": post_json["url"],
            "in_reply_to_id": None,
            "in_reply_to_account_id": None,
            "poll": post_json["poll"],
            "card": None,
            "language": None,
            "text": "",
            "edited_at": None,
            "reblog": post_json,
        }
