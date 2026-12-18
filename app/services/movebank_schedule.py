"""Per-bird pull schedule, kept in Redis.

One entry per individual says when it is next due; a second hash records since
when a due bird has been waiting for a pull; a set holds birds an operator forced
due. The rules (`is_due`, `next_due`, `overdue`) are pure. Every async function
swallows Redis errors and answers "everything is due", so a Redis outage can
slow nothing down and never fails or skips a pull.
"""
import json
import logging
import random
from dataclasses import asdict, dataclass
from typing import Callable, Dict, Iterable, List, Optional, Set, Tuple

import redis.asyncio as redis

from app import settings

logger = logging.getLogger(__name__)

FETCHED, NOTHING_NEW, NO_SLOT, RATE_LIMITED = "fetched", "nothing_new", "no_slot", "rate_limited"
TIME_BUDGET, NOT_PULLABLE, ERROR, REREAD = "time_budget", "not_pullable", "error", "reread_in_progress"
LEGACY_QUIET_SECONDS = 3600  # "nothing new" interval when the schedule is switched off
NOT_PULLABLE_SECONDS = 3600
SCHEDULE_TTL_SECONDS = 30 * 24 * 3600


@dataclass
class BirdSchedule:
    due_at: float = 0.0
    last_success_at: Optional[float] = None
    events_seen: Optional[int] = None
    last_outcome: Optional[str] = None
    empty_streak: int = 0  # consecutive NOTHING_NEW pulls


@dataclass
class ScheduleSnapshot:
    entries: Dict[str, BirdSchedule]  # individual id -> entry
    waiting: Dict[str, float]  # individual id -> waiting_since (epoch)
    forced: Set[str]  # individual ids an operator forced due


def schedule_key(integration_id: str) -> str:
    return f"movebank:schedule:{integration_id}"


def waiting_key(integration_id: str) -> str:
    return f"movebank:schedule:waiting:{integration_id}"


def forced_key(integration_id: str) -> str:
    return f"movebank:schedule:forced:{integration_id}"


_shared_client = None


def _client() -> redis.Redis:
    global _shared_client
    if _shared_client is None:
        _shared_client = redis.Redis(
            host=settings.REDIS_HOST, port=settings.REDIS_PORT, db=settings.REDIS_STATE_DB
        )
    return _shared_client


def _text(value) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else str(value)


def _parse_entry(raw) -> Optional[BirdSchedule]:
    try:
        return BirdSchedule(**json.loads(_text(raw)))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- pure rules

def is_due(entry: Optional[BirdSchedule], *, now: float, number_of_events: Optional[int],
           forced: bool, schedule_enabled: bool) -> bool:
    if entry is None or forced or now >= entry.due_at:
        return True
    return bool(schedule_enabled and number_of_events is not None
                and number_of_events != entry.events_seen)


def next_due(outcome: str, *, now: float, schedule_enabled: bool, empty_streak: int = 0,
             rng: Callable[[], float] = random.random) -> float:
    """When a bird is next due. `empty_streak` counts the pull just made."""
    jitter = 1 - 0.2 * rng()
    if outcome == FETCHED:
        return now + settings.PULL_RECHECK_INTERVAL_SECONDS * jitter if schedule_enabled else now
    if outcome == NOTHING_NEW:
        if not schedule_enabled:
            return now + LEGACY_QUIET_SECONDS
        wait = min(settings.PULL_RECHECK_INTERVAL_SECONDS * 2 ** empty_streak,
                   settings.PULL_SAFETY_INTERVAL_SECONDS)
        return now + wait * jitter
    if outcome == NOT_PULLABLE:
        return now + NOT_PULLABLE_SECONDS
    return now


def overdue(snapshot: ScheduleSnapshot, *, listed_ids: Iterable[str], now: float,
            threshold_hours: float) -> List[Tuple[str, float, Optional[str]]]:
    """Listed birds that have waited at least `threshold_hours`, longest first."""
    result = []
    for individual_id in listed_ids:
        since = snapshot.waiting.get(individual_id)
        if since is None:
            continue
        hours = (now - since) / 3600
        if hours >= threshold_hours:
            entry = snapshot.entries.get(individual_id)
            result.append((individual_id, hours, entry.last_outcome if entry else None))
    result.sort(key=lambda item: item[1], reverse=True)
    return result


# ------------------------------------------------------------------- storage

async def read_schedule(integration_id: str) -> ScheduleSnapshot:
    try:
        pipe = _client().pipeline(transaction=False)
        pipe.hgetall(schedule_key(integration_id))
        pipe.hgetall(waiting_key(integration_id))
        pipe.smembers(forced_key(integration_id))
        raw_entries, raw_waiting, raw_forced = await pipe.execute()
    except redis.RedisError as exc:
        logger.warning(f"Pull schedule unavailable, treating every bird as due: {exc}")
        return ScheduleSnapshot(entries={}, waiting={}, forced=set())
    entries = {}
    for field, raw in (raw_entries or {}).items():
        entry = _parse_entry(raw)
        if entry is not None:
            entries[_text(field)] = entry
    waiting = {}
    for field, raw in (raw_waiting or {}).items():
        try:
            waiting[_text(field)] = float(_text(raw))
        except ValueError:
            continue
    return ScheduleSnapshot(entries=entries, waiting=waiting,
                            forced={_text(m) for m in (raw_forced or ())})


async def read_bird(integration_id: str, individual_id: str) -> Tuple[Optional[BirdSchedule], bool]:
    try:
        pipe = _client().pipeline(transaction=False)
        pipe.hget(schedule_key(integration_id), individual_id)
        pipe.sismember(forced_key(integration_id), individual_id)
        raw, forced = await pipe.execute()
    except redis.RedisError as exc:
        logger.warning(f"Pull schedule unavailable for individual {individual_id}, treating it as due: {exc}")
        return None, False
    return (_parse_entry(raw) if raw is not None else None), bool(forced)


async def mark_waiting(integration_id: str, individual_ids: Iterable[str], now: float) -> None:
    ids = list(individual_ids)
    if not ids:
        return
    try:
        pipe = _client().pipeline(transaction=False)
        key = waiting_key(integration_id)
        for individual_id in ids:
            pipe.hsetnx(key, individual_id, now)  # never overwrite an earlier time
        pipe.expire(key, SCHEDULE_TTL_SECONDS)
        await pipe.execute()
    except redis.RedisError as exc:
        logger.warning(f"Could not record waiting birds in the pull schedule: {exc}")


async def record_outcome(integration_id: str, individual_id: str, *, previous: Optional[BirdSchedule],
                         outcome: str, now: float, events_seen: Optional[int],
                         clear_waiting: bool, schedule_enabled: bool) -> None:
    previous = previous or BirdSchedule()
    if outcome == NOTHING_NEW:
        empty_streak = previous.empty_streak + 1
    elif outcome == FETCHED:
        empty_streak = 0
    else:
        empty_streak = previous.empty_streak
    succeeded = outcome in (FETCHED, NOTHING_NEW)
    entry = BirdSchedule(
        due_at=next_due(outcome, now=now, schedule_enabled=schedule_enabled, empty_streak=empty_streak),
        last_success_at=now if succeeded else previous.last_success_at,
        events_seen=events_seen if succeeded and events_seen is not None else previous.events_seen,
        last_outcome=outcome,
        empty_streak=empty_streak,
    )
    try:
        pipe = _client().pipeline(transaction=False)
        key = schedule_key(integration_id)
        pipe.hset(key, individual_id, json.dumps(asdict(entry)))
        pipe.expire(key, SCHEDULE_TTL_SECONDS)
        if clear_waiting:
            pipe.hdel(waiting_key(integration_id), individual_id)
        await pipe.execute()
    except redis.RedisError as exc:
        logger.warning(f"Could not record pull outcome for individual {individual_id}: {exc}")


async def force_due(integration_id: str, individual_ids: Iterable[str]) -> None:
    ids = list(individual_ids)
    if not ids:
        return
    try:
        pipe = _client().pipeline(transaction=False)
        key = forced_key(integration_id)
        pipe.sadd(key, *ids)
        pipe.expire(key, SCHEDULE_TTL_SECONDS)
        await pipe.execute()
    except redis.RedisError as exc:
        logger.warning(f"Could not force birds due in the pull schedule: {exc}")


async def clear_forced(integration_id: str, individual_id: str) -> None:
    try:
        pipe = _client().pipeline(transaction=False)
        key = forced_key(integration_id)
        pipe.srem(key, individual_id)
        pipe.expire(key, SCHEDULE_TTL_SECONDS)
        await pipe.execute()
    except redis.RedisError as exc:
        logger.warning(f"Could not clear forced flag for individual {individual_id}: {exc}")
