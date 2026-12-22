"""Count failed sign-ins: per (address, account) and, more loosely, per address.

With Redis the counts are shared by every API replica; without it (or when Redis is down) each
process keeps its own.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import time
from collections import deque

from redis import Redis, RedisError

MAX_FAILURES = 5  # for one account from one address
MAX_FAILURES_PER_CLIENT = 20  # for one address, whatever accounts it tries
WINDOW_SECONDS = 60.0
KEY_PREFIX = "datadigest:login:"

log = logging.getLogger(__name__)
_failures: dict[str, deque[float]] = {}


def _keys(client: str, account: str) -> tuple[str, str]:
    digest = hashlib.sha256(account.strip().lower().encode()).hexdigest()[:24]
    return f"{client}|{digest}", client


def _local(key: str) -> int:
    recent = _failures.get(key)
    if recent is None:
        return 0
    while recent and time.monotonic() - recent[0] > WINDOW_SECONDS:
        recent.popleft()
    if not recent:
        del _failures[key]
    return len(recent)


def _count(redis: Redis | None, key: str) -> int:
    if redis is not None:
        try:
            return int(redis.get(KEY_PREFIX + key) or 0)
        except RedisError:
            log.warning("Redis is unreachable; counting sign-in failures in this process only")
    return _local(key)


def blocked(redis: Redis | None, client: str, account: str) -> bool:
    pair, address = _keys(client, account)
    return _count(redis, pair) >= MAX_FAILURES or _count(redis, address) >= MAX_FAILURES_PER_CLIENT


def record_failure(redis: Redis | None, client: str, account: str) -> None:
    for key in _keys(client, account):
        _failures.setdefault(key, deque()).append(time.monotonic())
        if redis is not None:
            try:
                if redis.incr(KEY_PREFIX + key) == 1:
                    redis.expire(KEY_PREFIX + key, int(WINDOW_SECONDS))
            except RedisError:
                pass  # the local count above still applies


def record_success(redis: Redis | None, client: str, account: str) -> None:
    """Only this account's count is forgotten: signing in to your own must not reset the rest."""
    pair, _ = _keys(client, account)
    _failures.pop(pair, None)
    if redis is not None:
        with contextlib.suppress(RedisError):  # the key expires by itself
            redis.delete(KEY_PREFIX + pair)


def reset() -> None:
    _failures.clear()
