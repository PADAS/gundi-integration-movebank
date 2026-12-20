"""Shut this instance down when it cannot reach Movebank while others can.

Some Cloud Run instances cannot open a connection to Movebank for as long as
they live, while they still reach Gundi and Redis; every instance seen so far
either always connects or never does. Such an instance fails every pull it is
given. Retiring it lets Cloud Run start another, which usually can connect.

Two things keep a healthy instance from retiring: one that has ever had an
answer from Movebank never does, and nobody does unless some instance had an
answer since this instance began failing (the fleet key), so a real Movebank
outage retires no one.
"""
import asyncio
import ipaddress
import logging
import os
import signal
import time

import httpx
import redis.asyncio as redis

from app import settings
from app.services.movebank_connections import within_grace

logger = logging.getLogger(__name__)

FLEET_KEY = "movebank:reachable"
FLEET_KEY_TTL_SECONDS = 120
FLEET_WRITE_INTERVAL_SECONDS = 10
MIN_FAILED_CALLS = 5
MIN_FAILING_SECONDS = 30
ADDRESS_LOOKUP_TIMEOUT_SECONDS = 3.0

_shared_client = None

# Per process; the container runs a single server process.
_ever_answered = False
_failed_calls = 0
_first_failure_at = None
_last_fleet_write_at = None
_retiring = False
# Kept so the one-off address log is not garbage-collected mid-flight.
_address_task = None


def _client() -> redis.Redis:
    global _shared_client
    if _shared_client is None:
        _shared_client = redis.Redis(
            host=settings.REDIS_HOST, port=settings.REDIS_PORT, db=settings.REDIS_STATE_DB
        )
    return _shared_client


def reset() -> None:
    """Forget what this process has seen. For tests."""
    global _ever_answered, _failed_calls, _first_failure_at, _last_fleet_write_at, _retiring
    global _address_task
    _address_task = None
    _ever_answered = False
    _failed_calls = 0
    _first_failure_at = None
    _last_fleet_write_at = None
    _retiring = False


async def _outbound_address() -> str:
    """The address this instance's outbound traffic comes from, as an outside
    lookup service sees it, or "unknown". An instance cannot see this itself.
    It is logged when an instance retires, to learn whether the instances that
    cannot reach Movebank share address ranges. The request carries nothing."""
    url = settings.OUTBOUND_ADDRESS_LOOKUP_URL
    if not url:
        return "unknown"
    try:
        async with httpx.AsyncClient(timeout=ADDRESS_LOOKUP_TIMEOUT_SECONDS) as lookup:
            response = await lookup.get(url)
            response.raise_for_status()
            return str(ipaddress.ip_address(response.text.strip()))
    except Exception:
        return "unknown"


async def _log_reachable_address() -> None:
    """Log the outbound address of an instance that reaches Movebank, to set
    beside the addresses of the instances that retire because they cannot."""
    try:
        address = await _outbound_address()
        logger.info(f"This instance reaches Movebank. Its outbound address {address}.")
    except Exception as exc:
        logger.info(f"This instance reaches Movebank. Its outbound address was not logged: {exc}")


async def record_answer() -> None:
    """Movebank answered a call from this instance, with any HTTP status."""
    global _ever_answered, _failed_calls, _first_failure_at, _last_fleet_write_at, _address_task
    if not _ever_answered:
        # Once per instance, and not awaited: the Movebank call that got the
        # answer must not wait on the lookup.
        _address_task = asyncio.ensure_future(_log_reachable_address())
    _ever_answered = True
    _failed_calls = 0
    _first_failure_at = None
    now = time.monotonic()
    if _last_fleet_write_at is not None and now - _last_fleet_write_at < FLEET_WRITE_INTERVAL_SECONDS:
        return
    try:
        await within_grace(_client().set(FLEET_KEY, "1", ex=FLEET_KEY_TTL_SECONDS))
    except Exception as exc:
        # Not marked as written, so the next answer tries again.
        logger.warning(f"Could not record that Movebank is reachable: {type(exc).__name__}: {exc}")
        return
    _last_fleet_write_at = now


async def record_connect_failure() -> bool:
    """A call from this instance could not open a connection to Movebank.

    Returns True when this call made the instance shut itself down."""
    global _failed_calls, _first_failure_at, _retiring
    if not settings.MOVEBANK_RETIRE_UNREACHABLE_INSTANCES or _ever_answered or _retiring:
        return False
    now = time.monotonic()
    _failed_calls += 1
    if _first_failure_at is None:
        _first_failure_at = now
    failing_for = now - _first_failure_at
    if _failed_calls < MIN_FAILED_CALLS or failing_for < MIN_FAILING_SECONDS:
        return False
    try:
        # Seconds left on the fleet key (negative when it is gone). It counts
        # only if it was written after this instance began failing: the key
        # outlives the last answer by two minutes, so in the first minutes of
        # a real outage it is still there, left over from before.
        seconds_left = await within_grace(_client().ttl(FLEET_KEY))
        others_reach_movebank = seconds_left > max(0, FLEET_KEY_TTL_SECONDS - failing_for)
    except Exception as exc:
        logger.warning(f"Could not check whether Movebank is reachable elsewhere: {type(exc).__name__}: {exc}")
        return False
    # Several calls fail at once; only the first to get here signals.
    if not others_reach_movebank or _retiring or _ever_answered:
        return False
    _retiring = True
    try:
        address = await _outbound_address()
    except BaseException:
        # Cancelled with the pull that was failing: nothing was signalled, so
        # a later failure must be able to retire the instance.
        _retiring = False
        raise
    # The lookup took time. No await from here to the signal.
    if _ever_answered:
        _retiring = False
        return False
    logger.warning(
        f"This instance cannot reach Movebank ({_failed_calls} calls could not connect over "
        f"{failing_for:.0f}s, none answered) while other instances can; shutting it down so "
        f"it is replaced. Its outbound address {address}."
    )
    os.kill(os.getpid(), signal.SIGTERM)
    return True
