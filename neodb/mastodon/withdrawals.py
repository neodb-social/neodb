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


def schedule(account_key, note_id, piece_id=None):
    """Journal callers hold the piece lock until its metadata change commits."""
    member = _member(account_key, note_id, piece_id)
    redis = django_rq.get_connection("mastodon")
    redis.zadd(PENDING_KEY, {member: time()})
    transaction.on_commit(partial(attempt, member), robust=True)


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
    account_key, note_id, piece_id = json.loads(member)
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
            if tracked == note_id and (publisher(metadata) or origin) == origin:
                redis.zrem(PENDING_KEY, member)
                return
    if redis.zscore(PENDING_KEY, member) is None:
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
    redis.zrem(PENDING_KEY, member)


def retry_due():
    redis = django_rq.get_connection("mastodon")
    due = redis.zrangebyscore(PENDING_KEY, "-inf", time(), start=0, num=100)
    for member in cast(list[bytes], due):
        attempt(member)
