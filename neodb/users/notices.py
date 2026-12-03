"""Notices a member can close. The closed flag is kept in the cache per member, not in the database, so
a closed notice comes back by itself when its time ends."""

from typing import Any

from django.core.cache import cache

# how long each notice stays closed, in seconds
NOTICES: dict[str, int] = {
    "passkey": 30 * 86400,
    # longer than the year in review reminder (1 December to 31 January), and over before the next one
    "wrapped": 90 * 86400,
}


def _key(user: Any, notice: str) -> str:
    return f"notice-closed:{notice}:{user.pk}"


def notice_closed(user: Any, notice: str) -> bool:
    return bool(cache.get(_key(user, notice)))


def close_notice(user: Any, notice: str) -> None:
    cache.set(_key(user, notice), 1, NOTICES[notice])
