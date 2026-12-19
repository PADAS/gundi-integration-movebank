"""Per-bird pull schedule, kept in Redis.

One entry per individual says when it is next due; a second hash records since
when a due bird has been waiting for a pull; a set holds birds an operator forced
due; a third hash holds operator re-read requests. The rules (`is_due`,
`next_due`, `overdue`) are pure. The schedule functions swallow Redis errors and
answer "everything is due", so a Redis outage can slow nothing down and never
fails or skips a pull. The re-read request functions (`read_reread`,
`swap_reread`) raise instead: an operator must not be told a request was queued
when it was not.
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
    rev: int = 0  # goes up by one with every recorded outcome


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


def reread_key(integration_id: str) -> str:
    return f"movebank:schedule:reread:{integration_id}"


def pull_marker_key(integration_id: str, individual_id: str) -> str:
    return f"movebank:schedule:pulling:{integration_id}:{individual_id}"


# Store a run's outcome. The stored rev always becomes the rev found in Redis
# plus one, worked out here and not by the caller, so two runs that started from
# the same entry can never write the same rev. With the "only if unchanged"
# flag (a run that did not succeed) nothing is written unless the stored rev is
# still the one the run read at its start.
# KEYS: schedule hash, waiting hash. ARGV: individual id, the rev the run read
# (0 for no entry), the new entry as a JSON object without "rev", TTL, "1" to
# clear the waiting mark, "1" for only-if-unchanged.
_RECORD_OUTCOME = """
local current = redis.call('HGET', KEYS[1], ARGV[1])
local rev = 0
if current then
  local ok, entry = pcall(cjson.decode, current)
  if ok and type(entry) == 'table' and type(entry.rev) == 'number' then rev = entry.rev end
end
if ARGV[6] == '1' and rev ~= tonumber(ARGV[2]) then return 0 end
local entry = string.sub(ARGV[3], 1, -2) .. ', "rev": ' .. string.format('%d', rev + 1) .. '}'
redis.call('HSET', KEYS[1], ARGV[1], entry)
redis.call('EXPIRE', KEYS[1], ARGV[4])
if ARGV[5] == '1' then redis.call('HDEL', KEYS[2], ARGV[1]) end
return 1
"""

# Replace or remove a re-read request only if it is still the expected one.
# KEYS: re-read hash, forced set. ARGV: individual id, the expected stored
# request ("" for none), the new request ("" to remove it), TTL. Writing a
# request also forces the bird due; removing it un-forces the bird.
_SWAP_REREAD = """
local current = redis.call('HGET', KEYS[1], ARGV[1])
if (current or '') ~= ARGV[2] then return 0 end
if ARGV[3] ~= '' then
  redis.call('HSET', KEYS[1], ARGV[1], ARGV[3])
  redis.call('EXPIRE', KEYS[1], ARGV[4])
  redis.call('SADD', KEYS[2], ARGV[1])
  redis.call('EXPIRE', KEYS[2], ARGV[4])
else
  redis.call('HDEL', KEYS[1], ARGV[1])
  redis.call('SREM', KEYS[2], ARGV[1])
end
return 1
"""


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


def _optional(convert, value):
    return None if value is None else convert(value)


def _parse_entry(raw) -> Optional[BirdSchedule]:
    """A stored entry, or None ("no entry", so due) when it is not JSON, has
    unknown keys, or a field does not convert to its numeric type."""
    try:
        data = json.loads(_text(raw))
        entry = BirdSchedule(**data)
        return BirdSchedule(
            due_at=float(entry.due_at),
            last_success_at=_optional(float, entry.last_success_at),
            events_seen=_optional(int, entry.events_seen),
            last_outcome=_optional(str, entry.last_outcome),
            empty_streak=int(entry.empty_streak),
            rev=int(entry.rev),
        )
    except (TypeError, ValueError, OverflowError):
        return None


# ---------------------------------------------------------------- pure rules

def is_due(entry: Optional[BirdSchedule], *, now: float, number_of_events: Optional[int],
           forced: bool, schedule_enabled: bool) -> bool:
    """Due when there is no entry, the bird is forced, its time has come, or
    Movebank's event count for it has changed since the last pull.

    The count change does not cut short the recheck interval once two pulls in
    a row have found nothing. Movebank's count can move for data this
    integration does not read (another sensor type); without this, such a bird
    would be pulled on every tick and find nothing every time. One empty pull
    is not enough: a pull that fetched data stores the count from the listing
    made before it, so the next listing can show a change for records already
    fetched, and the empty pull that follows must not hold an active bird back."""
    if entry is None or forced or now >= entry.due_at:
        return True
    if not (schedule_enabled and number_of_events is not None and number_of_events != entry.events_seen):
        return False
    if entry.last_outcome == NOTHING_NEW and entry.empty_streak >= 2 and entry.last_success_at is not None:
        return now >= entry.last_success_at + settings.PULL_RECHECK_INTERVAL_SECONDS
    return True


def next_due(outcome: str, *, now: float, schedule_enabled: bool, empty_streak: int = 0,
             rng: Callable[[], float] = random.random) -> float:
    """When a bird is next due. `empty_streak` counts the pull just made."""
    jitter = 1 - 0.2 * rng()
    if outcome == FETCHED:
        if not schedule_enabled:
            return now
        return now + min(settings.PULL_RECHECK_INTERVAL_SECONDS, settings.PULL_SAFETY_INTERVAL_SECONDS) * jitter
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


async def read_bird(integration_id: str, individual_id: str, *,
                    raise_errors: bool = False) -> Tuple[Optional[BirdSchedule], bool]:
    """The bird's schedule entry (None for none) and whether it is forced due.
    A Redis error reads as no entry, so the schedule can never skip a pull;
    with `raise_errors` it is raised instead, for a caller that already has a
    reading and must not mistake "could not read" for "no entry"."""
    try:
        pipe = _client().pipeline(transaction=False)
        pipe.hget(schedule_key(integration_id), individual_id)
        pipe.sismember(forced_key(integration_id), individual_id)
        raw, forced = await pipe.execute()
    except redis.RedisError as exc:
        if raise_errors:
            raise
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


async def clear_waiting(integration_id: str, individual_id: str) -> None:
    try:
        await _client().hdel(waiting_key(integration_id), individual_id)
    except redis.RedisError as exc:
        logger.warning(f"Could not clear the waiting mark for individual {individual_id}: {exc}")


async def record_outcome(integration_id: str, individual_id: str, *, previous: Optional[BirdSchedule],
                         outcome: str, now: float, events_seen: Optional[int],
                         clear_waiting: bool, schedule_enabled: bool) -> None:
    """Store this run's outcome. Never raises: a failure here must not fail a
    completed pull nor mask the error a failed pull is propagating.

    Two deliveries of the same pull can overlap. A run that fetched (or found
    nothing new) always stores its outcome. A run that did not succeed stores
    it only when the entry is still the one it read at its start (`previous`):
    otherwise another run has recorded since, and writing would replace that
    run's success time and event count with stale values and make the bird due
    again at once. Every stored outcome raises the entry's rev by one from the
    value in Redis at that moment, so no two writes share a rev."""
    try:
        previous = previous or BirdSchedule()
        if outcome == NOTHING_NEW:
            empty_streak = previous.empty_streak + 1
        elif outcome == FETCHED:
            empty_streak = 0
        else:
            empty_streak = previous.empty_streak
        succeeded = outcome in (FETCHED, NOTHING_NEW)
        # NOT_PULLABLE also keeps the listing count, so an unchanged count does
        # not read as "changed" (and due) on every tick.
        store_count = (succeeded or outcome == NOT_PULLABLE) and events_seen is not None
        entry = BirdSchedule(
            due_at=next_due(outcome, now=now, schedule_enabled=schedule_enabled, empty_streak=empty_streak),
            last_success_at=now if succeeded else previous.last_success_at,
            events_seen=events_seen if store_count else previous.events_seen,
            last_outcome=outcome,
            empty_streak=empty_streak,
        )
        fields = asdict(entry)
        del fields["rev"]  # set by the script: the stored rev plus one
        only_if_unchanged = not succeeded and outcome != NOT_PULLABLE
        stored = await _client().eval(
            _RECORD_OUTCOME, 2, schedule_key(integration_id), waiting_key(integration_id),
            individual_id, previous.rev, json.dumps(fields), SCHEDULE_TTL_SECONDS,
            "1" if clear_waiting else "0", "1" if only_if_unchanged else "0")
        if not stored:
            logger.info(
                f"Pull outcome {outcome} for individual {individual_id} not recorded: "
                "another run recorded its outcome first.")
    except Exception as exc:
        logger.warning(f"Could not record pull outcome for individual {individual_id}: {exc!r}")


async def force_due(integration_id: str, individual_ids: Iterable[str], *, raise_errors: bool = False) -> None:
    """Force birds due. With `raise_errors`, a Redis failure is raised instead of
    logged, for a caller that must not report success without it."""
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
        if raise_errors:
            raise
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


async def read_reread(integration_id: str, individual_id: str) -> Optional[str]:
    """The stored re-read request for one bird, exactly as stored, or None.
    Raises on a Redis error."""
    raw = await _client().hget(reread_key(integration_id), individual_id)
    return None if raw is None else _text(raw)


async def swap_reread(integration_id: str, individual_id: str, *, expected: Optional[str],
                      new: Optional[str]) -> bool:
    """Replace the bird's re-read request with `new` (None removes it), but only
    if the stored request is still `expected` (None for no request). One atomic
    step, so a pull saving its progress and an operator queuing a new start can
    never overwrite each other. Writing a request also forces the bird due;
    removing it un-forces the bird. False when the stored request had changed.
    Raises on a Redis error."""
    swapped = await _client().eval(
        _SWAP_REREAD, 2, reread_key(integration_id), forced_key(integration_id),
        individual_id, expected or "", new or "", SCHEDULE_TTL_SECONDS)
    return bool(swapped)


# The "pull in flight" marker: one key per bird, holding the token of the run
# that claimed it. KEYS[1]=marker key. ARGV: token, lifetime in seconds.
# Returns 1 when this token holds the marker afterwards. A claim repeated with
# the holder's own token succeeds, so a claim whose reply was lost can be asked
# again without the run mistaking its own marker for another run's.
_CLAIM_PULL = """
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'EX', ARGV[2]) then
    return 1
end
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return 1
end
return 0
"""

# Remove the marker only while it still holds this token, so a run that
# outlived its marker cannot remove the marker of a later run.
_RELEASE_PULL = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


async def claim_pull(integration_id: str, individual_id: str, *, token: str, ttl_seconds: int) -> bool:
    """Claim the bird for the run identified by `token`, for at most
    `ttl_seconds`. False when another run holds it. Raises on a Redis error."""
    claimed = await _client().eval(
        _CLAIM_PULL, 1, pull_marker_key(integration_id, individual_id), token, ttl_seconds)
    return bool(claimed)


async def release_pull(integration_id: str, individual_id: str, *, token: str) -> bool:
    """Remove the bird's marker if the run identified by `token` still holds
    it. False when it held none. Raises on a Redis error."""
    removed = await _client().eval(_RELEASE_PULL, 1, pull_marker_key(integration_id, individual_id), token)
    return bool(removed)
