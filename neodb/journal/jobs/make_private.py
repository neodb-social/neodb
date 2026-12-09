import logging
from datetime import datetime, timedelta
from typing import Self

import django_rq
from auditlog.context import set_actor
from django.db.models import Max
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from rq.job import Job

from journal.models import (
    Article,
    Checkin,
    Collection,
    Comment,
    Event,
    Note,
    Piece,
    Rating,
    Review,
    ShelfMember,
    VisibilityType,
    reindex_loose_posts,
)
from journal.search import JournalIndex
from takahe.models import FanOut, Post
from takahe.utils import Takahe
from users.middlewares import activate_language_for_user
from users.models import Task, User
from users.models.webhook import dispatch_webhook, has_active_webhook

logger = logging.getLogger(__name__)

_GONE = ["deleted", "deleted_fanned_out"]


class MakePostsPrivate(Task):
    """Make a member's posts older than a cutoff private, in small steps, so
    the retractions do not flood the stator or the servers that receive them.

    A piece whose posts are all older than the cutoff goes private with them.
    A piece with a newer post stays public and keeps that post: an edit never
    widens a narrowed post, so its newest post decides its visibility."""

    class Meta:
        app_label = "journal"  # workaround bug in TypedModel

    TaskQueue = "import"
    DefaultMetadata = {
        "scope": "1y",
        "cutoff": None,
        "phase": "pieces",
        "model": 0,
        "cursor": 0,
        "step": 0,
        "total": 0,
        "processed": 0,
        "pieces": 0,
        "posts": 0,
        "skipped": 0,
        "waiting_on": [],
        "unindexed_pieces": [],
        "unindexed_posts": [],
        "index_tries": 0,
    }
    SCOPES = {"3m": timedelta(days=90), "1y": timedelta(days=365), "all": None}
    # a running task keeps its place as an index here, so add only at the end
    ROOT_MODELS = (
        ShelfMember,
        Review,
        Collection,
        Note,
        Article,
        Comment,
        Rating,
        Checkin,
        Event,
    )
    PIECES_PER_STEP = 25
    # comments and ratings of marks are fetched, then left to their mark
    ROWS_PER_STEP = 500
    POSTS_PER_STEP = 50
    STEP_DELAY = timedelta(seconds=10)
    # records sync sends one PDS delete per collection of each piece, which
    # must stay under the hourly write limit of the PDS
    BLUESKY_STEP_DELAY = timedelta(minutes=1)
    WAIT_DELAY = timedelta(seconds=30)
    # deliveries of the last step not tried yet; a failed one waits for its
    # retry with state_next_attempt set, so dead servers do not hold us
    DELIVERY_BACKLOG = 100
    # local posts site-wide still waiting for the stator to retract them
    RETRACTING_LIMIT = 200
    STALE_AFTER = timedelta(hours=1)
    INDEX_TRIES = 10
    INDEX_RETRY_BATCH = 200
    ACTIVE = [Task.States.pending, Task.States.started]

    @property
    def is_running(self) -> bool:
        return (
            self.state in self.ACTIVE
            and self.edited_time > timezone.now() - self.STALE_AFTER
        )

    @classmethod
    def running(cls, user: User) -> Self | None:
        # start() fails every other active task, so only the latest can run
        task = cls.latest_task(user)
        return task if task and task.is_running else None

    @classmethod
    def start(cls, user: User, scope: str) -> Self:
        delta = cls.SCOPES[scope]
        cutoff = timezone.now() - delta if delta else timezone.now()
        # a stale task whose job comes back stops at its next step
        cls.objects.filter(user=user, state__in=cls.ACTIVE).update(
            state=cls.States.failed
        )
        task = cls.create(user, scope=scope, cutoff=cutoff.isoformat())
        task.message = _("Starting.")
        task.save(update_fields=["message"])
        try:
            task.enqueue()
        except Exception:
            # else the page shows it running until it goes stale
            task.state = cls.States.failed
            task.message = _("Failed. Try again later.")
            task.save(update_fields=["state", "message"])
            raise
        return task

    def stop(self) -> None:
        type(self).objects.filter(pk=self.pk, state__in=self.ACTIVE).update(
            state=self.States.failed, message=_("Cancelled.")
        )

    def enqueue(self) -> Job:
        return self._schedule()

    def _schedule(self, delay: timedelta | None = None) -> Job:
        queue = django_rq.get_queue(self.TaskQueue)
        # never the id of the job still running this step
        job_id = f"{self.job_id}-{self.metadata['step']}"
        if delay:
            return queue.enqueue_in(delay, type(self)._step, self.pk, job_id=job_id)
        return queue.enqueue(type(self)._step, self.pk, job_id=job_id)

    @classmethod
    def _step(cls, task_id: int) -> None:
        task = cls.objects.filter(pk=task_id).first()
        if not task or task.state not in cls.ACTIVE:
            return
        task.state = cls.States.started
        activate_language_for_user(task.user)
        with set_actor(task.user):
            try:
                delay = task.step()
            except Exception as e:
                logger.exception(
                    f"error running {cls}", extra={"exception": e, "task": task_id}
                )
                task.state = cls.States.failed
                task.message = _("Failed. Try again later.")
                delay = None
        if delay is None and task.state == cls.States.started:
            task.state = cls.States.complete
        task.metadata["step"] += 1
        if task._save_progress() and delay is not None:
            try:
                task._schedule(delay)
            except Exception:
                # else the page shows it running until it goes stale
                cls.objects.filter(pk=task.pk, state__in=cls.ACTIVE).update(
                    state=cls.States.failed, message=_("Failed. Try again later.")
                )
                raise

    def _save_progress(self) -> bool:
        """Returns False when the task was stopped meanwhile."""
        return bool(
            type(self)
            .objects.filter(pk=self.pk, state__in=self.ACTIVE)
            .update(
                state=self.state,
                metadata=self.metadata,
                message=self.message,
                edited_time=timezone.now(),
            )
        )

    @property
    def cutoff(self) -> datetime:
        cutoff = parse_datetime(self.metadata["cutoff"])
        if not cutoff:
            raise ValueError(f"{self} has no cutoff")
        return cutoff

    def step(self) -> timedelta | None:
        """Run one step; returns when to run the next one, or None when done."""
        if self._busy():
            self.message = _("Waiting for other servers to receive earlier changes.")
            return self.WAIT_DELAY
        self.metadata["waiting_on"] = []
        meta = self.metadata
        delay = self.STEP_DELAY
        self._retry_index()
        if meta["phase"] == "pieces":
            if meta["model"] == 0 and meta["cursor"] == 0:
                meta["total"] = sum(
                    self._roots(model).count() for model in self.ROOT_MODELS
                )
            if self._pieces_step() and self.user.bluesky:
                delay = self.BLUESKY_STEP_DELAY
            if meta["model"] >= len(self.ROOT_MODELS):
                meta.update(phase="posts", cursor=0, processed=0)
                meta["total"] = self._candidates().count()
        elif meta["phase"] == "posts":
            if not self._posts_step():
                meta["phase"] = "done"
        if meta["phase"] == "done":
            if meta["unindexed_pieces"] or meta["unindexed_posts"]:
                if meta["index_tries"] < self.INDEX_TRIES:
                    meta["index_tries"] += 1
                    return self.WAIT_DELAY
                logger.error(
                    f"{self} left search docs stale",
                    extra={"pieces": meta["unindexed_pieces"]},
                )
            self.message = _(
                "Done. Posts made private: {posts}. Marks, reviews, collections and notes made private: {pieces}."
            ).format(**meta)
            if meta["skipped"]:
                self.message += " " + _(
                    "Posts still being sent at that time and left as they are: {skipped}. Try again later."
                ).format(skipped=meta["skipped"])
            return None
        if meta["phase"] == "pieces":
            self.message = _(
                "Checked {processed} of {total} marks, reviews, collections and notes. Posts made private: {posts}."
            ).format(**meta)
        else:
            self.message = _(
                "Checked {processed} of {total} posts. Posts made private: {posts}."
            ).format(**meta)
        return delay

    def _busy(self) -> bool:
        waiting = self.metadata["waiting_on"]
        if Post.objects.filter(pk__in=waiting, state="made_private").exists():
            return True
        retracting = Post.objects.filter(local=True, state="made_private")
        if retracting[: self.RETRACTING_LIMIT].count() >= self.RETRACTING_LIMIT:
            return True
        untried = FanOut.objects.filter(
            subject_post_id__in=waiting, state="new", state_next_attempt__isnull=True
        )
        return untried[: self.DELIVERY_BACKLOG].count() >= self.DELIVERY_BACKLOG

    def _roots(self, model: type[Piece]):
        return (
            model.objects.filter(owner_id=self.user.identity.pk, local=True)
            .exclude(visibility=VisibilityType.Private)
            .order_by("pk")
        )

    def _pieces_step(self) -> bool:
        """Returns whether any piece went private."""
        meta = self.metadata
        roots: list[Piece] = []
        scanned = 0
        while (
            len(roots) < self.PIECES_PER_STEP
            and scanned < self.ROWS_PER_STEP
            and meta["model"] < len(self.ROOT_MODELS)
        ):
            model = self.ROOT_MODELS[meta["model"]]
            batch = list(
                self._roots(model).filter(pk__gt=meta["cursor"])[
                    : self.PIECES_PER_STEP - len(roots)
                ]
            )
            if not batch:
                meta.update(model=meta["model"] + 1, cursor=0)
                continue
            meta["cursor"] = batch[-1].pk
            meta["processed"] += len(batch)
            scanned += len(batch)
            # a comment or rating of a mark follows the mark
            roots += [p for p in batch if p.private_root() is p]
        changed: list[Piece] = []
        for root in roots:
            post_ids = root.private_post_ids()
            newest = (
                Post.objects.filter(pk__in=post_ids)
                .exclude(state__in=_GONE)
                .aggregate(Max("published"))["published__max"]
            )
            # the posts phase narrows its older posts
            if (newest or root.created_time) >= self.cutoff:
                continue
            went_private, narrowed = root.make_private(batch=True)
            if went_private:
                changed.append(root)
            else:
                # the piece stays public, so the posts phase keeps its
                # latest post and does not count it
                meta["skipped"] += 1
            # any other post skipped here is older than the cutoff, so the
            # posts phase tries it again and counts it then
            self._count(set(), narrowed)
        if changed:
            meta["pieces"] += len(changed)
            self._sync_changed(changed)
        return bool(changed)

    def _candidates(self):
        return (
            Post.objects.filter(
                author_id=self.user.identity.pk, local=True, published__lt=self.cutoff
            )
            .exclude(visibility=Takahe.Visibilities.mentioned)
            .exclude(state__in=_GONE)
        )

    def _posts_step(self) -> bool:
        """Narrow the posts left, except the latest post of a public piece.
        Returns False when none are left."""
        meta = self.metadata
        batch = list(
            self._candidates()
            .filter(pk__gt=meta["cursor"])
            .order_by("pk")
            .values_list("pk", flat=True)[: self.POSTS_PER_STEP]
        )
        if not batch:
            return False
        meta["cursor"] = batch[-1]
        meta["processed"] += len(batch)
        # a comment or rating keeps its link to an older post of its mark
        roots = {p.private_root() for p in Piece.objects.filter(posts__in=batch)}
        kept = {
            r.latest_post_id for r in roots if r.visibility != VisibilityType.Private
        }
        attempt = {pk for pk in batch if pk not in kept}
        narrowed = Takahe.make_posts_private(attempt, self.user.identity.pk)
        self._count(attempt, narrowed)
        return True

    def _count(self, attempt: set[int], narrowed: list[int]) -> None:
        meta = self.metadata
        meta["posts"] += len(narrowed)
        meta["skipped"] += len(attempt - set(narrowed))
        meta["waiting_on"] = [*meta["waiting_on"], *narrowed]
        if narrowed and not reindex_loose_posts(narrowed):
            meta["unindexed_posts"] = [*meta["unindexed_posts"], *narrowed]

    def _retry_index(self) -> None:
        """Retry a part of the docs left out, so a busy index does not get
        more each step. Progress gives the done phase its tries again."""
        meta = self.metadata
        size = self.INDEX_RETRY_BATCH
        posts = meta["unindexed_posts"][:size]
        if posts:
            rest = meta["unindexed_posts"][size:]
            if reindex_loose_posts(posts):
                meta["unindexed_posts"] = rest
                meta["index_tries"] = 0
            else:
                # behind the ids not tried yet, as for pieces
                meta["unindexed_posts"] = [*rest, *posts]
        pieces = meta["unindexed_pieces"][:size]
        if pieces:
            meta["unindexed_pieces"] = meta["unindexed_pieces"][size:]
            if self._index(list(Piece.objects.filter(pk__in=pieces))):
                meta["index_tries"] = 0

    def _index(self, pieces: list[Piece]) -> bool:
        """Returns whether the index took every doc."""
        index = JournalIndex.instance()
        docs = {p.pk: doc for p in pieces if (doc := index.piece_to_doc(p))}
        if not docs:
            return True
        try:
            index.delete_by_piece(list(docs))
            # a refused write is logged and left out of the count, not raised
            written = index.replace_docs(list(docs.values()))
        except Exception as e:
            logger.error(f"{self} indexing error {e}")
            written = 0
        if written < len(docs):
            meta = self.metadata
            meta["unindexed_pieces"] = [*meta["unindexed_pieces"], *docs]
            return False
        return True

    def _sync_changed(self, pieces: list[Piece]) -> None:
        self._index(pieces)
        user_id = self.user.pk
        if has_active_webhook(user_id):
            changes = [p.to_webhook_change("update") for p in pieces if p.webhook_event]
            if changes:
                dispatch_webhook(user_id, self.user.identity.handle, changes)
