import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis as redis_errors

from app import settings
from app.services import movebank_schedule
from app.services.movebank_schedule import (
    ERROR, FETCHED, NO_SLOT, NOT_PULLABLE, NOTHING_NEW, RATE_LIMITED, REREAD, TIME_BUDGET,
    BirdSchedule, ScheduleSnapshot,
    clear_forced, clear_waiting, force_due, is_due, mark_waiting, next_due, overdue,
    read_bird, read_reread, read_schedule, record_outcome, swap_reread,
)

INTEGRATION = "int-1"


@pytest.fixture
def mock_redis(mocker):
    movebank_schedule._shared_client = None
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=[{}, {}, set()])
    client = MagicMock()
    client.pipeline.return_value = pipe
    client.pipe = pipe
    client.eval = AsyncMock(return_value=1)
    client.hget = AsyncMock(return_value=None)
    redis_module = MagicMock()
    redis_module.Redis.return_value = client
    redis_module.RedisError = redis_errors.RedisError
    mocker.patch("app.services.movebank_schedule.redis", redis_module)
    yield client
    movebank_schedule._shared_client = None


def _entry(**kw):
    return BirdSchedule(**kw)


def _stored(entry: BirdSchedule) -> bytes:
    return json.dumps(entry.__dict__).encode()


def _written_entry(client) -> BirdSchedule:
    """The entry of the last recorded outcome, as handed to the script (which
    adds the rev itself)."""
    return BirdSchedule(**json.loads(client.eval.await_args.args[6]))


def _conditionally_written(client):
    """(entry, expected rev, clear-waiting flag) of the last outcome written
    through the only-if-unchanged script."""
    # script, 2, key, waiting key, id, rev read, entry, ttl, clear flag, only-if-unchanged flag
    args = client.eval.await_args.args
    assert args[9] == "1"
    return BirdSchedule(**json.loads(args[6])), args[5], args[8]


def test_is_due_without_entry():
    assert is_due(None, now=1, number_of_events=None, forced=False, schedule_enabled=True)


def test_is_due_when_time_passed():
    e = _entry(due_at=100)
    assert is_due(e, now=100, number_of_events=None, forced=False, schedule_enabled=True)
    assert not is_due(e, now=99, number_of_events=None, forced=False, schedule_enabled=True)


def test_is_due_when_event_count_changed():
    e = _entry(due_at=100, events_seen=10)
    assert is_due(e, now=50, number_of_events=11, forced=False, schedule_enabled=True)


def test_is_due_when_event_count_dropped():
    e = _entry(due_at=100, events_seen=10)
    assert is_due(e, now=50, number_of_events=7, forced=False, schedule_enabled=True)


def test_not_due_when_count_unknown():
    e = _entry(due_at=100, events_seen=10)
    assert not is_due(e, now=50, number_of_events=None, forced=False, schedule_enabled=True)


def test_switch_off_ignores_event_count():
    e = _entry(due_at=100, events_seen=10)
    assert not is_due(e, now=50, number_of_events=11, forced=False, schedule_enabled=False)


def test_forced_bird_is_due():
    e = _entry(due_at=100, events_seen=10)
    assert is_due(e, now=50, number_of_events=10, forced=True, schedule_enabled=True)


def test_next_due_values():
    no_jitter = lambda: 0.0
    assert next_due(FETCHED, now=1000, schedule_enabled=True, rng=no_jitter) == 4600
    assert next_due(FETCHED, now=1000, schedule_enabled=True, rng=lambda: 1.0) == 1000 + 3600 * 0.8
    assert next_due(FETCHED, now=1000, schedule_enabled=False) == 1000
    for streak, wait in ((1, 7200), (2, 14400), (3, 21600), (9, 21600)):
        assert next_due(NOTHING_NEW, now=1000, schedule_enabled=True, empty_streak=streak, rng=no_jitter) == 1000 + wait
    assert next_due(NOTHING_NEW, now=1000, schedule_enabled=True, empty_streak=3, rng=lambda: 1.0) == 1000 + 21600 * 0.8
    assert next_due(NOTHING_NEW, now=1000, schedule_enabled=False, empty_streak=3) == 4600
    assert next_due(NOT_PULLABLE, now=1000, schedule_enabled=True) == 4600
    for o in (NO_SLOT, RATE_LIMITED, TIME_BUDGET, ERROR, REREAD):
        assert next_due(o, now=1000, schedule_enabled=True) == 1000


def test_flat_interval_when_recheck_equals_safety(mocker):
    mocker.patch.object(settings, "PULL_RECHECK_INTERVAL_SECONDS", 3600)
    mocker.patch.object(settings, "PULL_SAFETY_INTERVAL_SECONDS", 3600)
    for streak in range(1, 6):
        assert next_due(NOTHING_NEW, now=1000, schedule_enabled=True, empty_streak=streak, rng=lambda: 0.0) == 4600


@pytest.mark.asyncio
async def test_record_outcome_tracks_empty_streak(mock_redis):
    pipe = mock_redis.pipe
    kw = dict(now=1000, events_seen=5, clear_waiting=False, schedule_enabled=True)
    await record_outcome(INTEGRATION, "b1", previous=None, outcome=NOTHING_NEW, **kw)
    first = _written_entry(mock_redis)
    assert first.empty_streak == 1
    await record_outcome(INTEGRATION, "b1", previous=first, outcome=NOTHING_NEW, **kw)
    second = _written_entry(mock_redis)
    assert second.empty_streak == 2
    await record_outcome(INTEGRATION, "b1", previous=second, outcome=FETCHED, **kw)
    third = _written_entry(mock_redis)
    assert third.empty_streak == 0
    await record_outcome(INTEGRATION, "b1", previous=second, outcome=NO_SLOT, **kw)
    assert _conditionally_written(mock_redis)[0].empty_streak == 2


@pytest.mark.asyncio
async def test_record_outcome_success_stores_count_and_clears_waiting(mock_redis):
    pipe = mock_redis.pipe
    await record_outcome(INTEGRATION, "b1", previous=None, outcome=FETCHED, now=1000,
                         events_seen=42, clear_waiting=True, schedule_enabled=True)
    written = _written_entry(mock_redis)
    assert written.events_seen == 42
    assert written.last_success_at == 1000
    assert written.last_outcome == FETCHED
    assert 1000 + 3600 * 0.8 <= written.due_at <= 4600
    args = mock_redis.eval.await_args.args
    assert args[2:5] == (movebank_schedule.schedule_key(INTEGRATION),
                         movebank_schedule.waiting_key(INTEGRATION), "b1")
    assert args[7:] == (movebank_schedule.SCHEDULE_TTL_SECONDS, "1", "0")  # TTL, clear waiting, unconditional


@pytest.mark.asyncio
async def test_record_outcome_miss_keeps_last_success_and_count(mock_redis):
    pipe = mock_redis.pipe
    prev = _entry(last_success_at=5, events_seen=10)
    await record_outcome(INTEGRATION, "b1", previous=prev, outcome=NO_SLOT, now=1000,
                         events_seen=99, clear_waiting=False, schedule_enabled=True)
    written, expected_rev, clear_flag = _conditionally_written(mock_redis)
    assert written.last_success_at == 5
    assert written.events_seen == 10
    assert written.last_outcome == NO_SLOT
    assert written.due_at == 1000
    assert (expected_rev, clear_flag) == (0, "0")
    pipe.hset.assert_not_called()


@pytest.mark.asyncio
async def test_changed_count_is_not_due_again_after_a_successful_pull(mock_redis):
    pipe = mock_redis.pipe
    await record_outcome(INTEGRATION, "b1", previous=_entry(due_at=0, events_seen=5),
                         outcome=NOTHING_NEW, now=1000, events_seen=7,
                         clear_waiting=True, schedule_enabled=True)
    written = _written_entry(mock_redis)
    assert not is_due(written, now=1001, number_of_events=7, forced=False, schedule_enabled=True)


@pytest.mark.asyncio
async def test_mark_waiting_does_not_overwrite_earlier_time(mock_redis):
    pipe = mock_redis.pipe
    await mark_waiting(INTEGRATION, ["b1", "b2"], 500.0)
    assert pipe.hsetnx.call_count == 2
    pipe.hsetnx.assert_any_call(movebank_schedule.waiting_key(INTEGRATION), "b1", 500.0)
    pipe.hset.assert_not_called()


@pytest.mark.asyncio
async def test_read_schedule_skips_malformed_entries(mock_redis):
    good = _entry(due_at=10, events_seen=3, empty_streak=2)
    mock_redis.pipe.execute = AsyncMock(return_value=[
        {b"good": _stored(good), b"bad": b"not json", b"wrong": b'{"nope": 1}'},
        {b"w1": b"123.5"},
        {b"f1"},
    ])
    snap = await read_schedule(INTEGRATION)
    assert snap.entries == {"good": good}
    assert snap.waiting == {"w1": 123.5}
    assert snap.forced == {"f1"}


@pytest.mark.asyncio
async def test_read_bird_returns_entry_and_forced(mock_redis):
    good = _entry(due_at=10)
    mock_redis.pipe.execute = AsyncMock(return_value=[_stored(good), {b"b1"}.__contains__(b"b1")])
    entry, forced = await read_bird(INTEGRATION, "b1")
    assert entry == good
    assert forced is True


@pytest.mark.asyncio
async def test_read_schedule_returns_empty_on_redis_error(mock_redis, caplog):
    mock_redis.pipe.execute = AsyncMock(side_effect=redis_errors.RedisError("down"))
    with caplog.at_level(logging.WARNING):
        snap = await read_schedule(INTEGRATION)
        bird = await read_bird(INTEGRATION, "b1")
    assert snap == ScheduleSnapshot(entries={}, waiting={}, forced=set())
    assert bird == (None, False)
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


@pytest.mark.asyncio
async def test_writes_swallow_redis_errors(mock_redis, caplog):
    mock_redis.pipe.execute = AsyncMock(side_effect=redis_errors.RedisError("down"))
    mock_redis.eval = AsyncMock(side_effect=redis_errors.RedisError("down"))
    with caplog.at_level(logging.WARNING):
        await record_outcome(INTEGRATION, "b1", previous=None, outcome=FETCHED, now=1,
                             events_seen=1, clear_waiting=True, schedule_enabled=True)
        await mark_waiting(INTEGRATION, ["b1"], 1.0)
        await force_due(INTEGRATION, ["b1"])
        await clear_forced(INTEGRATION, "b1")
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 4


def test_overdue_only_lists_birds_in_listing_and_over_threshold():
    now = 100 * 3600.0
    snap = ScheduleSnapshot(
        entries={"a": _entry(last_outcome=NO_SLOT)},
        waiting={"a": now - 5 * 3600, "b": now - 4 * 3600, "c": now - 3 * 3600,
                 "d": now - 2 * 3600, "gone": now - 50 * 3600},
        forced=set(),
    )
    result = overdue(snap, listed_ids=["a", "b", "c", "d"], now=now, threshold_hours=3)
    assert result == [("a", 5.0, NO_SLOT), ("b", 4.0, None), ("c", 3.0, None)]


# ------------------------------------------------- final-review fixes (A4, B1, B2, C3)

@pytest.mark.asyncio
async def test_not_pullable_stores_the_listing_count_so_it_is_not_due_every_tick(mock_redis):
    pipe = mock_redis.pipe
    await record_outcome(INTEGRATION, "b1", previous=None, outcome=NOT_PULLABLE, now=1000,
                         events_seen=12, clear_waiting=True, schedule_enabled=True)
    written = _written_entry(mock_redis)
    assert written.events_seen == 12
    assert written.due_at == 1000 + 3600
    assert not is_due(written, now=1000 + 60, number_of_events=12, forced=False, schedule_enabled=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [
    ("due_at", "soon"), ("last_success_at", "yesterday"), ("events_seen", "many"),
    ("empty_streak", "x"), ("due_at", None), ("empty_streak", None), ("events_seen", [1]),
])
async def test_entry_with_a_non_numeric_field_reads_as_no_entry(mock_redis, field, value):
    raw = {"due_at": 10.0, "last_success_at": 5.0, "events_seen": 3, "last_outcome": FETCHED, "empty_streak": 0}
    raw[field] = value
    stored = json.dumps(raw).encode()
    mock_redis.pipe.execute = AsyncMock(return_value=[stored, False])
    entry, forced = await read_bird(INTEGRATION, "b1")
    assert entry is None
    assert is_due(entry, now=1, number_of_events=3, forced=forced, schedule_enabled=True)
    mock_redis.pipe.execute = AsyncMock(return_value=[{b"b1": stored}, {}, set()])
    snap = await read_schedule(INTEGRATION)
    assert snap.entries == {}


@pytest.mark.asyncio
async def test_entry_with_numeric_strings_is_coerced(mock_redis):
    stored = json.dumps({"due_at": "10", "last_success_at": None, "events_seen": "3",
                         "last_outcome": FETCHED, "empty_streak": "2"}).encode()
    mock_redis.pipe.execute = AsyncMock(return_value=[stored, False])
    entry, _ = await read_bird(INTEGRATION, "b1")
    assert entry == _entry(due_at=10.0, events_seen=3, last_outcome=FETCHED, empty_streak=2)


@pytest.mark.asyncio
async def test_record_outcome_never_raises(mock_redis, caplog):
    mock_redis.eval = AsyncMock(side_effect=RuntimeError("not a redis error"))
    with caplog.at_level(logging.WARNING):
        await record_outcome(INTEGRATION, "b1", previous=None, outcome=FETCHED, now=1,
                             events_seen=1, clear_waiting=True, schedule_enabled=True)
    assert any(r.levelno == logging.WARNING and "b1" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_record_outcome_never_raises_on_a_bad_previous_entry(mock_redis, caplog):
    bad_previous = _entry(empty_streak="oops")
    with caplog.at_level(logging.WARNING):
        await record_outcome(INTEGRATION, "b1", previous=bad_previous, outcome=NOTHING_NEW, now=1,
                             events_seen=1, clear_waiting=True, schedule_enabled=True)
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_fetched_recheck_is_clamped_to_the_safety_interval(mocker):
    mocker.patch.object(settings, "PULL_RECHECK_INTERVAL_SECONDS", 7200)
    mocker.patch.object(settings, "PULL_SAFETY_INTERVAL_SECONDS", 3600)
    assert next_due(FETCHED, now=1000, schedule_enabled=True, rng=lambda: 0.0) == 4600
    assert next_due(NOTHING_NEW, now=1000, schedule_enabled=True, empty_streak=1, rng=lambda: 0.0) == 4600


@pytest.mark.asyncio
async def test_clear_waiting_removes_the_mark_and_swallows_redis_errors(mock_redis, caplog):
    mock_redis.hdel = AsyncMock(return_value=1)
    await clear_waiting(INTEGRATION, "b1")
    mock_redis.hdel.assert_awaited_once_with(movebank_schedule.waiting_key(INTEGRATION), "b1")
    mock_redis.hdel = AsyncMock(side_effect=redis_errors.RedisError("down"))
    with caplog.at_level(logging.WARNING):
        await clear_waiting(INTEGRATION, "b1")
    assert any(r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [NO_SLOT, RATE_LIMITED, TIME_BUDGET, ERROR, REREAD])
async def test_an_unsuccessful_outcome_is_stored_only_if_the_entry_is_unchanged(mock_redis, outcome):
    # Two deliveries overlap: this one read rev 3 at its start and then failed.
    # The write goes through the script that checks the stored rev is still 3,
    # so it cannot replace a success the other delivery has recorded meanwhile.
    prev = _entry(last_success_at=5, events_seen=10, rev=3)
    await record_outcome(INTEGRATION, "b1", previous=prev, outcome=outcome, now=1000,
                         events_seen=None, clear_waiting=True, schedule_enabled=True)
    written, expected_rev, clear_flag = _conditionally_written(mock_redis)
    assert (expected_rev, clear_flag) == (3, "1")
    assert "rev" not in json.loads(mock_redis.eval.await_args.args[6])  # the script sets it
    assert mock_redis.eval.await_args.args[0] == movebank_schedule._RECORD_OUTCOME
    mock_redis.pipe.hset.assert_not_called()


@pytest.mark.asyncio
async def test_an_unsuccessful_outcome_that_lost_the_race_is_dropped_quietly(mock_redis, caplog):
    mock_redis.eval = AsyncMock(return_value=0)
    with caplog.at_level(logging.INFO):
        await record_outcome(INTEGRATION, "b1", previous=_entry(rev=3), outcome=ERROR, now=1000,
                             events_seen=None, clear_waiting=False, schedule_enabled=True)
    assert "another run recorded its outcome first" in caplog.text
    mock_redis.pipe.hset.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [FETCHED, NOTHING_NEW, NOT_PULLABLE])
async def test_a_successful_outcome_is_always_stored(mock_redis, outcome):
    await record_outcome(INTEGRATION, "b1", previous=_entry(rev=3), outcome=outcome, now=1000,
                         events_seen=7, clear_waiting=True, schedule_enabled=True)
    args = mock_redis.eval.await_args.args
    assert args[0] == movebank_schedule._RECORD_OUTCOME
    assert args[9] == "0"  # stored whatever the entry is now
    assert "rev" not in json.loads(args[6])  # the script sets it: stored rev plus one


@pytest.mark.asyncio
async def test_an_entry_stored_before_rev_existed_reads_as_rev_zero(mock_redis):
    stored = json.dumps({"due_at": 5.0, "last_success_at": None, "events_seen": 1,
                         "last_outcome": FETCHED, "empty_streak": 0}).encode()
    mock_redis.pipe.execute = AsyncMock(return_value=[stored, False])
    entry, _ = await read_bird(INTEGRATION, "b1")
    assert entry.rev == 0 and entry.due_at == 5.0


@pytest.mark.asyncio
async def test_read_reread_returns_the_stored_text_or_none(mock_redis):
    assert await read_reread(INTEGRATION, "b1") is None
    mock_redis.hget = AsyncMock(return_value=b'{"from": "2026-12-01T00:00:00+00:00"}')
    assert await read_reread(INTEGRATION, "b1") == '{"from": "2026-12-01T00:00:00+00:00"}'
    mock_redis.hget.assert_awaited_once_with(movebank_schedule.reread_key(INTEGRATION), "b1")


@pytest.mark.asyncio
async def test_swap_reread_is_one_script_over_the_request_and_the_forced_flag(mock_redis):
    assert await swap_reread(INTEGRATION, "b1", expected=None, new='{"from": "x"}') is True
    args = mock_redis.eval.await_args.args
    assert args[:4] == (movebank_schedule._SWAP_REREAD, 2,
                        movebank_schedule.reread_key(INTEGRATION), movebank_schedule.forced_key(INTEGRATION))
    assert args[4:7] == ("b1", "", '{"from": "x"}')

    mock_redis.eval = AsyncMock(return_value=0)
    assert await swap_reread(INTEGRATION, "b1", expected='{"from": "x"}', new=None) is False
    assert mock_redis.eval.await_args.args[4:7] == ("b1", '{"from": "x"}', "")


@pytest.mark.asyncio
async def test_reread_storage_and_a_strict_force_raise_on_redis_errors(mock_redis):
    mock_redis.hget = AsyncMock(side_effect=redis_errors.RedisError("down"))
    mock_redis.eval = AsyncMock(side_effect=redis_errors.RedisError("down"))
    mock_redis.pipe.execute = AsyncMock(side_effect=redis_errors.RedisError("down"))
    with pytest.raises(redis_errors.RedisError):
        await read_reread(INTEGRATION, "b1")
    with pytest.raises(redis_errors.RedisError):
        await swap_reread(INTEGRATION, "b1", expected=None, new="{}")
    with pytest.raises(redis_errors.RedisError):
        await force_due(INTEGRATION, ["b1"], raise_errors=True)


def test_a_changed_count_does_not_cut_short_the_recheck_after_an_empty_pull(mocker):
    # The count moved (say, for a sensor type this integration does not read) but
    # the last pull, 10 minutes ago, found nothing: wait out the recheck interval.
    mocker.patch.object(settings, "PULL_RECHECK_INTERVAL_SECONDS", 3600)
    e = _entry(due_at=1000 + 4 * 3600, last_success_at=1000, events_seen=10,
               last_outcome=NOTHING_NEW, empty_streak=2)
    kw = dict(number_of_events=11, forced=False, schedule_enabled=True)
    assert not is_due(e, now=1000 + 600, **kw)
    assert not is_due(e, now=1000 + 3599, **kw)
    # After one recheck interval the changed count does shorten the longer back-off.
    assert is_due(e, now=1000 + 3600, **kw)


def test_a_changed_count_is_due_at_once_after_a_pull_that_fetched():
    e = _entry(due_at=5000, last_success_at=1000, events_seen=10, last_outcome=FETCHED)
    assert is_due(e, now=1001, number_of_events=11, forced=False, schedule_enabled=True)


def test_one_empty_pull_after_a_fetch_does_not_hold_back_a_changed_count(mocker):
    # A pull that fetched data stores the count listed before it ran, so the next
    # listing can show a change for records already fetched. The empty pull that
    # follows must not make an active bird wait out the recheck interval.
    mocker.patch.object(settings, "PULL_RECHECK_INTERVAL_SECONDS", 3600)
    kw = dict(number_of_events=11, forced=False, schedule_enabled=True)
    first_empty = _entry(due_at=1000 + 3600, last_success_at=1000, events_seen=10,
                         last_outcome=NOTHING_NEW, empty_streak=1)
    assert is_due(first_empty, now=1600, **kw)
    second_empty = _entry(due_at=1000 + 7200, last_success_at=1000, events_seen=10,
                          last_outcome=NOTHING_NEW, empty_streak=2)
    assert not is_due(second_empty, now=1600, **kw)


# --- The per-bird "pull in flight" marker ---

@pytest.mark.asyncio
async def test_claim_pull_is_one_script_with_the_runs_token_and_lifetime(mock_redis):
    assert await movebank_schedule.claim_pull(INTEGRATION, "b1", token="t1", ttl_seconds=660) is True
    assert mock_redis.eval.await_args.args == (
        movebank_schedule._CLAIM_PULL, 1, movebank_schedule.pull_marker_key(INTEGRATION, "b1"), "t1", 660)
    mock_redis.eval = AsyncMock(return_value=0)
    assert await movebank_schedule.claim_pull(INTEGRATION, "b1", token="t2", ttl_seconds=660) is False


@pytest.mark.asyncio
async def test_release_pull_is_one_script_with_the_runs_token(mock_redis):
    assert await movebank_schedule.release_pull(INTEGRATION, "b1", token="t1") is True
    assert mock_redis.eval.await_args.args == (
        movebank_schedule._RELEASE_PULL, 1, movebank_schedule.pull_marker_key(INTEGRATION, "b1"), "t1")
    mock_redis.eval = AsyncMock(return_value=0)
    assert await movebank_schedule.release_pull(INTEGRATION, "b1", token="t2") is False


@pytest.mark.asyncio
async def test_pull_marker_calls_raise_on_redis_errors(mock_redis):
    mock_redis.eval = AsyncMock(side_effect=redis_errors.RedisError("down"))
    with pytest.raises(redis_errors.RedisError):
        await movebank_schedule.claim_pull(INTEGRATION, "b1", token="t1", ttl_seconds=660)
    with pytest.raises(redis_errors.RedisError):
        await movebank_schedule.release_pull(INTEGRATION, "b1", token="t1")


def test_pull_marker_key_is_per_integration_and_bird():
    assert movebank_schedule.pull_marker_key("i1", "b1") != movebank_schedule.pull_marker_key("i1", "b2")
    assert movebank_schedule.pull_marker_key("i1", "b1") != movebank_schedule.pull_marker_key("i2", "b1")


@pytest.mark.asyncio
async def test_read_bird_can_raise_on_a_redis_error(mock_redis):
    # A caller that already has a reading must be able to tell "no entry" from
    # "could not read".
    mock_redis.pipe.execute = AsyncMock(side_effect=redis_errors.RedisError("down"))
    assert await read_bird(INTEGRATION, "b1") == (None, False)
    with pytest.raises(redis_errors.RedisError):
        await read_bird(INTEGRATION, "b1", raise_errors=True)
