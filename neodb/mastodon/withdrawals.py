"""Retry Misskey withdrawals independently of the journal piece's lifetime."""

import json
import logging
from functools import partial
from time import time
from typing import cast

import django_rq
from django.conf import settings
from django.core.exceptions import PermissionDenied, RequestAborted
from django.db import transaction

logger = logging.getLogger(__name__)
PENDING_KEY = f"neodb:{settings.SITE_DOMAIN}:misskey:withdrawals"


def publisher(metadata):
    value = metadata.get("mastodon_publisher")
    if (
        isinstance(value, list)
        and len(value) == 2
        and all(isinstance(part, str) and part for part in value)
    ):
        return value
    return None


def _member(account_key, note_id, piece_id):
    return json.dumps([account_key, note_id, piece_id], separators=(",", ":"))


def schedule(account_key, note_id, piece_id=None, *, narrowed_at=None):
    """Journal callers hold the piece lock until its metadata change commits."""
    member = (
        json.dumps([account_key, note_id, piece_id, narrowed_at], separators=(",", ":"))
        if narrowed_at
        else _member(account_key, note_id, piece_id)
    )
    redis = django_rq.get_connection("mastodon")
    redis.zadd(PENDING_KEY, {member: time()})
    if narrowed_at:
        transaction.on_commit(
            lambda: django_rq.get_queue("mastodon").enqueue(attempt, member),
            robust=True,
        )
    else:
        transaction.on_commit(partial(attempt, member), robust=True)
    return member


def retain(account_key, note_id, piece_id):
    # A new journal entry can intentionally keep a previous remote note.
    django_rq.get_connection("mastodon").zrem(
        PENDING_KEY, _member(account_key, note_id, piece_id)
    )


@transaction.atomic
def attempt(member):
    from journal.models import Piece
    from mastodon.models import MastodonAccount

    redis = django_rq.get_connection("mastodon")
    account_key, note_id, piece_id, *narrowing = json.loads(member)
    stale_piece = None
    # Older queued withdrawals identify the original local account row by PK.
    if isinstance(account_key, int):
        account = MastodonAccount.objects.filter(pk=account_key).first()
        origin = [account.domain, account.uid] if account else None
    else:
        user_id, domain, uid = account_key
        account = MastodonAccount.objects.filter(
            user_id=user_id, domain=domain, uid=uid
        ).first()
        origin = [domain, uid]
    if piece_id is not None:
        # A cron worker may see the Redis intent before the editing/deleting
        # transaction ends. Lock the same piece before deciding which ID won.
        piece = Piece.objects.select_for_update().filter(pk=piece_id).first()
        if piece is not None:
            metadata = piece.metadata
            tracked = (
                metadata.get("mastodon_id")
                or (metadata.get("shared_link") or "").rsplit("/", 1)[-1]
            )
            if tracked == note_id:
                tracked_origin = publisher(metadata)
                if tracked_origin is None and piece.owner.user_id:
                    linked = piece.owner.user.mastodon
                    url = metadata.get("mastodon_url") or metadata.get("shared_link")
                    if (
                        linked
                        and linked.is_misskey
                        and (not url or url == linked._misskey.note_url(note_id))
                    ):
                        tracked_origin = [linked.domain, linked.uid]
                if tracked_origin is not None and tracked_origin == origin:
                    # A rollback may restore the old ID after a narrower
                    # audience has already committed. Ordinary replacement
                    # and delete intents still protect the committed copy.
                    if narrowing and (
                        piece.visibility > metadata.get("mastodon_visibility", 0)
                        or (
                            piece.edited_time.isoformat() == narrowing[0]
                            and piece._misskey_audience_may_have_narrowed()
                        )
                    ):
                        stale_piece = piece
                    else:
                        redis.zrem(PENDING_KEY, member)
                        return
    if redis.zscore(PENDING_KEY, member) is None:
        return
    if account is None and isinstance(account_key, int):
        # PR preview builds stored only a local PK. Once that row is gone,
        # keep the ID for manual cleanup without retrying an impossible lookup.
        logger.error(
            "Misskey note %s needs manual deletion: former account row %s is gone",
            note_id,
            account_key,
        )
        redis.zadd(PENDING_KEY, {member: float("inf")}, xx=True)
        return
    if account is None:
        # Re-linking the original identity can restore its credentials.
        redis.zadd(PENDING_KEY, {member: time() + 15 * 60}, xx=True)
        return
    try:
        account._misskey.delete_note(note_id)
    except (PermissionDenied, RequestAborted) as exc:
        logger.warning(
            "Misskey withdrawal of %s on %s pending: %s", note_id, account.domain, exc
        )
        redis.zadd(PENDING_KEY, {member: time() + 15 * 60}, xx=True)
        return
    if stale_piece is not None:
        stale_piece._forget_fediverse_copy()
        type(stale_piece)._base_manager.filter(pk=stale_piece.pk).update(
            metadata=stale_piece.metadata
        )
        transaction.on_commit(partial(redis.zrem, PENDING_KEY, member), robust=True)
    else:
        redis.zrem(PENDING_KEY, member)


def retry_due():
    redis = django_rq.get_connection("mastodon")
    due = redis.zrangebyscore(PENDING_KEY, "-inf", time(), start=0, num=100)
    for member in cast(list[bytes], due):
        attempt(member)
