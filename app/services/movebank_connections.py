import asyncio
import hashlib
import logging
import random
import time
import uuid
from contextlib import asynccontextmanager
from typing import Optional

import redis.asyncio as redis

from app import settings

logger = logging.getLogger(__name__)


class NoConnectionSlot(Exception):
    """Raised when the Movebank connection budget for a username is exhausted."""


# Atomic acquire: purge expired slots, then add a new slot only if under the
# ceiling. KEYS[1]=zset key. ARGV: now, expiry, ceiling, token.
# Returns 1 if acquired, 0 if at capacity.
_ACQUIRE_LUA = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[3]) then
    redis.call('ZADD', KEYS[1], ARGV[2], ARGV[4])
    return 1
end
return 0
"""


def connection_key(username: str) -> str:
    digest = hashlib.sha256(username.encode("utf-8")).hexdigest()[:16]
    return f"movebank:connections:{digest}"


_shared_client = None


def _client() -> redis.Redis:
    global _shared_client
    if _shared_client is None:
        _shared_client = redis.Redis(
            host=settings.REDIS_HOST, port=settings.REDIS_PORT, db=settings.REDIS_STATE_DB
        )
    return _shared_client


async def _try_acquire(client, key: str, token: str, ttl_seconds: int, ceiling: int) -> bool:
    now = time.time()
    acquired = await client.eval(_ACQUIRE_LUA, 1, key, now, now + ttl_seconds, ceiling, token)
    return bool(acquired)


async def _release(client, key: str, token: str) -> None:
    # Best-effort release: a failed zrem must not turn an otherwise-successful
    # Movebank call into an action failure (spurious retry). The slot is
    # time-bounded and purged on the next acquire, so a missed release
    # self-heals via TTL.
    try:
        await client.zrem(key, token)
    except Exception as exc:
        logger.warning(f"Failed to release Movebank connection slot (will expire via TTL): {exc}")


@asynccontextmanager
async def movebank_slot(username: str, *, ttl_seconds: int = 600, ceiling: Optional[int] = None):
    """Acquire one Movebank connection slot for `username`, shared across every
    integration on the same Redis. Raises NoConnectionSlot if at capacity.

    `ceiling` caps how many slots may be held when this one is taken; None means
    settings.MOVEBANK_MAX_CONNECTIONS, and a larger value is cut down to it. A
    lower ceiling for one kind of caller leaves headroom for callers that use
    the full budget.

    Slots are members of a per-username sorted set scored by expiry time, so a
    crashed holder's slot self-expires (purged on the next acquire) rather than
    leaking the budget permanently.
    """
    # A caller's own ceiling never exceeds the shared budget.
    ceiling = settings.MOVEBANK_MAX_CONNECTIONS if ceiling is None else min(ceiling, settings.MOVEBANK_MAX_CONNECTIONS)
    client = _client()
    key = connection_key(username)
    token = str(uuid.uuid4())
    if not await _try_acquire(client, key, token, ttl_seconds, ceiling):
        raise NoConnectionSlot(f"No Movebank connection slot available (limit {ceiling}).")
    try:
        yield
    finally:
        await _release(client, key, token)


@asynccontextmanager
async def wait_for_movebank_slot(
    username: str, *, wait_seconds: float, ttl_seconds: int = 600, ceiling: Optional[int] = None
):
    """Like movebank_slot, but retries with a random 1-3 s pause until
    `wait_seconds` has elapsed, then raises NoConnectionSlot."""
    # A caller's own ceiling never exceeds the shared budget.
    ceiling = settings.MOVEBANK_MAX_CONNECTIONS if ceiling is None else min(ceiling, settings.MOVEBANK_MAX_CONNECTIONS)
    client = _client()
    key = connection_key(username)
    token = str(uuid.uuid4())
    deadline = time.monotonic() + wait_seconds
    while not await _try_acquire(client, key, token, ttl_seconds, ceiling):
        if time.monotonic() >= deadline:
            raise NoConnectionSlot(
                f"No Movebank connection slot available after waiting {wait_seconds}s (limit {ceiling})."
            )
        await asyncio.sleep(random.uniform(1, 3))
    try:
        yield
    finally:
        await _release(client, key, token)
