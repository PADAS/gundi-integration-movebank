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


# How long a cancelled caller waits for a Redis command it has already sent,
# and how long any caller waits for a clean-up command.
CANCEL_GRACE_SECONDS = 5.0


async def within_grace(awaitable):
    """Await `awaitable` for at most CANCEL_GRACE_SECONDS, then cancel it and
    raise asyncio.TimeoutError. For clean-up commands (giving back a slot,
    removing a marker): the Redis client has no timeout of its own, and a
    Redis that stopped answering must not hold a finished or cancelled run
    open. What was not cleaned up expires on its own. A caller cancelled
    meanwhile still gets its clean-up: the command is given the same limit to
    finish before the cancellation goes on.

    Not asyncio.wait_for: on Python 3.10 it returns the result, and loses the
    cancellation, when the caller is cancelled in the same loop step in which
    the command completes. The runner cancels a handler only once."""
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
    except asyncio.CancelledError:
        # Cancelled during the clean-up: let the command finish first (within
        # the same limit), or what it was removing would stay until it expires.
        # A second cancellation stops the wait.
        if not task.done():
            try:
                await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
            except asyncio.CancelledError:
                pass
            if not task.done():
                task.cancel()
        if task.done() and not task.cancelled():
            task.exception()  # mark it retrieved; the cancellation is what is raised
        raise
    if not done:
        task.cancel()
        raise asyncio.TimeoutError()
    return task.result()


async def finish_before_cancel(awaitable):
    """Await `awaitable`, and if the caller is cancelled meanwhile, let it
    finish before the cancellation goes on (for at most CANCEL_GRACE_SECONDS,
    after which it is cancelled too).

    For a Redis command whose effect the caller must undo when cancelled, such
    as taking a slot. The undo goes out on another connection, so sent while
    the command is still in flight it could reach Redis first, undo nothing,
    and leave the command's effect behind with no owner."""
    task = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if not task.done():
            try:
                await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
            except asyncio.CancelledError:
                pass  # cancelled again: stop waiting
            if not task.done():
                task.cancel()
        if task.done() and not task.cancelled():
            task.exception()  # mark it retrieved; the cancellation is what is raised
        raise


async def _release(client, key: str, token: str) -> None:
    # Best-effort release: a failed zrem must not turn an otherwise-successful
    # Movebank call into an action failure (spurious retry). The slot is
    # time-bounded and purged on the next acquire, so a missed release
    # self-heals via TTL.
    try:
        await within_grace(client.zrem(key, token))
    except Exception as exc:
        logger.warning(f"Failed to release Movebank connection slot (will expire via TTL): {exc!r}")


async def _try_acquire(client, key: str, token: str, ttl_seconds: int, ceiling: int) -> bool:
    now = time.time()
    try:
        acquired = await finish_before_cancel(
            client.eval(_ACQUIRE_LUA, 1, key, now, now + ttl_seconds, ceiling, token))
    except BaseException:
        # A cancellation or a lost reply can arrive after Redis has added the
        # slot. The caller will never know it holds one, so give it back now
        # instead of leaving it taken until it expires. Removing a slot that
        # was never added does nothing. A cancelled acquire has normally
        # finished by now, so the removal cannot overtake it. Not always: one
        # abandoned after CANCEL_GRACE_SECONDS can still be run by Redis after
        # the removal, and the slot then stays taken until it expires.
        await _release(client, key, token)
        raise
    return bool(acquired)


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


class SlotWaitBudget:
    """How long one run may still wait for connection slots, in total. Several
    acquisitions share one budget: each wait is taken off it, whether or not a
    slot was acquired. Time spent holding a slot is not."""

    def __init__(self, seconds: float):
        self._remaining = max(0.0, float(seconds))
        self._spent = 0.0

    @property
    def remaining(self) -> float:
        return self._remaining

    @property
    def spent(self) -> float:
        """Seconds waited so far. A caller timing its own work takes the
        difference between two readings off the time it measured."""
        return self._spent

    def spend(self, seconds: float) -> None:
        seconds = min(self._remaining, max(0.0, seconds))
        self._remaining -= seconds
        self._spent += seconds


@asynccontextmanager
async def wait_for_movebank_slot(
    username: str, *, wait_seconds: Optional[float] = None, budget: Optional[SlotWaitBudget] = None,
    ttl_seconds: int = 600, ceiling: Optional[int] = None
):
    """Like movebank_slot, but retries with a random 1-3 s pause until the
    allowed wait has elapsed, then raises NoConnectionSlot.

    Give exactly one of `wait_seconds` (this acquisition's own allowance) and
    `budget` (an allowance shared with the caller's other acquisitions: the
    wait lasts at most what is left of it, and is taken off it). A spent
    budget, or a wait of zero, means one attempt and no pause."""
    if (wait_seconds is None) == (budget is None):
        raise ValueError("wait_for_movebank_slot takes exactly one of wait_seconds and budget.")
    # A caller's own ceiling never exceeds the shared budget.
    ceiling = settings.MOVEBANK_MAX_CONNECTIONS if ceiling is None else min(ceiling, settings.MOVEBANK_MAX_CONNECTIONS)
    client = _client()
    key = connection_key(username)
    token = str(uuid.uuid4())
    allowed = budget.remaining if budget is not None else wait_seconds
    started = time.monotonic()
    deadline = started + allowed
    try:
        while not await _try_acquire(client, key, token, ttl_seconds, ceiling):
            now = time.monotonic()
            if now >= deadline:
                raise NoConnectionSlot(
                    f"No Movebank connection slot available after waiting {allowed:g}s (limit {ceiling})."
                )
            # Never pause past the allowance: a budget must not be overrun.
            await asyncio.sleep(min(random.uniform(1, 3), deadline - now))
    finally:
        if budget is not None:
            # Charged on every way out of the wait, a cancelled one included.
            budget.spend(time.monotonic() - started)
    try:
        yield
    finally:
        await _release(client, key, token)
