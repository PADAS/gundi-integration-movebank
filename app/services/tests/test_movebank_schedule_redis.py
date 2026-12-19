"""The pull schedule's Redis scripts, run against a real Redis.

The other schedule tests mock the Redis client, so they cannot show that the
Lua scripts do what the module says. These do. They need a Redis server:
MOVEBANK_TEST_REDIS_URL (default redis://127.0.0.1:6379/15), and are skipped
when none answers there. Each test uses its own random integration id and
deletes its keys afterwards, so nothing else in that Redis is touched.
"""
import os
import uuid
from contextlib import asynccontextmanager

import pytest
import redis.asyncio as redis

from app.services import movebank_schedule
from app.services.movebank_schedule import (
    ERROR, FETCHED, NO_SLOT, NOT_PULLABLE, NOTHING_NEW,
    mark_waiting, read_bird, read_reread, read_schedule, record_outcome, swap_reread,
)

REDIS_URL = os.environ.get("MOVEBANK_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
FAILED = dict(events_seen=None, clear_waiting=False, schedule_enabled=True)


@asynccontextmanager
async def real_schedule():
    """The schedule module wired to a real Redis; yields a fresh integration id."""
    client = redis.Redis.from_url(REDIS_URL, socket_connect_timeout=1, socket_timeout=5)
    try:
        await client.ping()
    except Exception as exc:
        await client.aclose()
        pytest.skip(f"no Redis at {REDIS_URL}: {exc!r}")
    integration_id = f"test-{uuid.uuid4()}"
    saved, movebank_schedule._shared_client = movebank_schedule._shared_client, client
    try:
        yield integration_id
    finally:
        movebank_schedule._shared_client = saved
        await client.delete(
            movebank_schedule.schedule_key(integration_id), movebank_schedule.waiting_key(integration_id),
            movebank_schedule.forced_key(integration_id), movebank_schedule.reread_key(integration_id))
        await client.aclose()


@pytest.mark.asyncio
async def test_a_late_failure_cannot_overwrite_a_success_across_three_overlapping_runs():
    async with real_schedule() as integration_id:
        # Runs A and B both start from no entry (rev 0).
        a_previous, _ = await read_bird(integration_id, "b")
        b_previous = a_previous
        assert a_previous is None
        # B fails first: stored as rev 1.
        await record_outcome(integration_id, "b", previous=b_previous, outcome=ERROR, now=10, **FAILED)
        # Run C starts now and reads rev 1.
        c_previous, _ = await read_bird(integration_id, "b")
        assert c_previous.rev == 1
        # A succeeds. It started from rev 0, but its write takes the stored rev plus one.
        await record_outcome(integration_id, "b", previous=a_previous, outcome=FETCHED, now=20,
                             events_seen=7, clear_waiting=True, schedule_enabled=True)
        after_a, _ = await read_bird(integration_id, "b")
        assert (after_a.rev, after_a.last_outcome, after_a.events_seen, after_a.last_success_at) == (2, FETCHED, 7, 20)
        # C fails. The entry is no longer the one it read, so A's success stays.
        await record_outcome(integration_id, "b", previous=c_previous, outcome=ERROR, now=30, **FAILED)
        final, _ = await read_bird(integration_id, "b")
        assert final == after_a


@pytest.mark.asyncio
async def test_a_failure_that_read_the_current_entry_is_stored_and_keeps_the_success_fields():
    async with real_schedule() as integration_id:
        await record_outcome(integration_id, "b", previous=None, outcome=FETCHED, now=1766100000.125,
                             events_seen=7, clear_waiting=False, schedule_enabled=True)
        current, _ = await read_bird(integration_id, "b")
        await record_outcome(integration_id, "b", previous=current, outcome=NO_SLOT, now=1766100600.5, **FAILED)
        entry, _ = await read_bird(integration_id, "b")
        # Epoch floats come back exactly: the script does not re-encode the entry.
        assert (entry.rev, entry.last_outcome, entry.due_at) == (2, NO_SLOT, 1766100600.5)
        assert (entry.last_success_at, entry.events_seen) == (1766100000.125, 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [FETCHED, NOTHING_NEW, NOT_PULLABLE])
async def test_a_successful_outcome_is_stored_over_a_newer_entry_with_the_next_rev(outcome):
    async with real_schedule() as integration_id:
        stale, _ = await read_bird(integration_id, "b")  # no entry
        await record_outcome(integration_id, "b", previous=None, outcome=ERROR, now=10, **FAILED)
        await record_outcome(integration_id, "b", previous=stale, outcome=outcome, now=20,
                             events_seen=3, clear_waiting=False, schedule_enabled=True)
        entry, _ = await read_bird(integration_id, "b")
        assert (entry.rev, entry.last_outcome, entry.events_seen) == (2, outcome, 3)


@pytest.mark.asyncio
async def test_the_waiting_mark_is_cleared_only_when_asked_and_only_when_the_outcome_is_stored():
    async with real_schedule() as integration_id:
        await mark_waiting(integration_id, ["b"], 1.0)
        await record_outcome(integration_id, "b", previous=None, outcome=NO_SLOT, now=10, **FAILED)
        assert "b" in (await read_schedule(integration_id)).waiting
        # A refused write (stale rev 0, stored rev 1) clears nothing even when asked to.
        await record_outcome(integration_id, "b", previous=None, outcome=ERROR, now=11,
                             events_seen=None, clear_waiting=True, schedule_enabled=True)
        assert "b" in (await read_schedule(integration_id)).waiting
        current, _ = await read_bird(integration_id, "b")
        await record_outcome(integration_id, "b", previous=current, outcome=NOTHING_NEW, now=12,
                             events_seen=1, clear_waiting=True, schedule_enabled=True)
        assert "b" not in (await read_schedule(integration_id)).waiting


@pytest.mark.asyncio
async def test_a_reread_request_is_swapped_only_when_it_is_still_the_expected_one():
    async with real_schedule() as integration_id:
        first, second = '{"from": "2026-12-01T00:00:00+00:00"}', '{"from": "2026-11-01T00:00:00+00:00"}'
        assert await read_reread(integration_id, "b") is None
        # Queue: stored and forced due in one step.
        assert await swap_reread(integration_id, "b", expected=None, new=first)
        assert await read_reread(integration_id, "b") == first
        assert (await read_bird(integration_id, "b"))[1] is True
        # A second writer that still thinks there is no request is refused.
        assert not await swap_reread(integration_id, "b", expected=None, new=second)
        # The operator replaces it; a running re-read that still holds the old
        # text can then neither save progress nor finish.
        assert await swap_reread(integration_id, "b", expected=first, new=second)
        assert not await swap_reread(integration_id, "b", expected=first, new='{"from": "later"}')
        assert not await swap_reread(integration_id, "b", expected=first, new=None)
        assert await read_reread(integration_id, "b") == second
        assert (await read_bird(integration_id, "b"))[1] is True
        # Finishing with the current text removes the request and the forced flag.
        assert await swap_reread(integration_id, "b", expected=second, new=None)
        assert await read_reread(integration_id, "b") is None
        assert (await read_bird(integration_id, "b"))[1] is False


@pytest.mark.asyncio
async def test_unforcing_with_no_request_does_not_touch_a_request_queued_meanwhile():
    async with real_schedule() as integration_id:
        request = '{"from": "2026-12-01T00:00:00+00:00"}'
        # Forced with no request: the un-force goes through.
        await movebank_schedule.force_due(integration_id, ["b"])
        assert await swap_reread(integration_id, "b", expected=None, new=None)
        assert (await read_bird(integration_id, "b"))[1] is False
        # A request is queued; an un-force that expected none leaves it and its flag.
        assert await swap_reread(integration_id, "b", expected=None, new=request)
        assert not await swap_reread(integration_id, "b", expected=None, new=None)
        assert await read_reread(integration_id, "b") == request
        assert (await read_bird(integration_id, "b"))[1] is True


@pytest.mark.asyncio
async def test_pull_marker_belongs_to_the_run_that_claimed_it():
    async with real_schedule() as integration_id:
        client = movebank_schedule._shared_client
        key = movebank_schedule.pull_marker_key(integration_id, "b")
        try:
            assert await movebank_schedule.claim_pull(integration_id, "b", token="run-a", ttl_seconds=660) is True
            assert 0 < await client.ttl(key) <= 660
            # Another run is refused; the holder asking again (a retried claim) is not.
            assert await movebank_schedule.claim_pull(integration_id, "b", token="run-b", ttl_seconds=660) is False
            assert await movebank_schedule.claim_pull(integration_id, "b", token="run-a", ttl_seconds=660) is True
            # Only the holder can remove it.
            assert await movebank_schedule.release_pull(integration_id, "b", token="run-b") is False
            assert await client.exists(key) == 1
            assert await movebank_schedule.release_pull(integration_id, "b", token="run-a") is True
            assert await client.exists(key) == 0
            # Removing a marker that is not there does nothing.
            assert await movebank_schedule.release_pull(integration_id, "b", token="run-a") is False
            assert await movebank_schedule.claim_pull(integration_id, "b", token="run-b", ttl_seconds=660) is True
        finally:
            await client.delete(key)
