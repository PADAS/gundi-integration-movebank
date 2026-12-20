import logging
import json
import time
import asyncio
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import ANY, AsyncMock, MagicMock

import httpx
import pytest

from app.actions.client import IndividualState
from app.actions.configurations import (
    BackfillConfig,
    BackfillEventsForIndividualConfig,
    PullEventsForIndividualConfig,
    PullObservationsConfig,
)
from app.actions.handlers import (
    action_auth,
    action_backfill,
    action_backfill_events_for_individual,
    action_pull_events_for_individual,
    action_pull_observations,
    _query_start_for_sensor,
    _resolve_start,
)
from app.actions.backfill_queue import BackfillJob as _BackfillJob
from app.actions.tests.conftest import INDIVIDUAL_ROW, make_events_generator

# Captured at import, before the autouse fixture stubs them for each test.
_REAL_BACKFILL_JOB_METHODS = {
    name: getattr(_BackfillJob, name)
    for name in ("claim_step", "renew_step_lease", "finish_step", "release_step", "reset_steps")
}
from app.actions.configurations import AuthenticateConfig


@pytest.mark.asyncio
async def test_pull_observations_triggers_subaction_per_individual(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    second_row = {**INDIVIDUAL_ROW, "id": "222", "nick_name": "Bubo"}
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW, second_row])
    mock_trigger = mocker.patch("app.actions.handlers.trigger_actions", AsyncMock())

    result = await action_pull_observations(
        integration=integration,
        action_config=PullObservationsConfig(study_id="12345", maximum_lookback_hours=48),
    )

    assert result == {"individuals_found": 2, "due": 2, "sub_actions_triggered": 2, "not_due": 0}
    assert mock_trigger.await_count == 1
    kwargs = mock_trigger.await_args.kwargs
    assert kwargs["integration_id"] == str(integration.id)
    assert kwargs["action_id"] == "pull_events_for_individual"
    configs = kwargs["configs"]
    assert len(configs) == 2
    assert configs[0].study_id == "12345"
    assert configs[0].individual.id == "111"
    assert configs[0].maximum_lookback_hours == 48


@pytest.mark.asyncio
async def test_pull_observations_skips_unparseable_individuals(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    bad_row = {**INDIVIDUAL_ROW, "id": "333", "number_of_events": "not-a-number"}
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW, bad_row])
    mock_trigger = mocker.patch("app.actions.handlers.trigger_actions", AsyncMock())

    result = await action_pull_observations(
        integration=integration,
        action_config=PullObservationsConfig(study_id="12345"),
    )

    assert result == {"individuals_found": 1, "due": 1, "sub_actions_triggered": 1, "not_due": 0}
    assert len(mock_trigger.await_args.kwargs["configs"]) == 1


def _study_birds(mock_movebank_client, counts=(10, 20, 30)):
    rows = [{**INDIVIDUAL_ROW, "id": i, "number_of_events": str(n)} for i, n in zip("ABC", counts)]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)


def _snapshot(entries=None, forced=()):
    from app.services.movebank_schedule import ScheduleSnapshot
    return ScheduleSnapshot(entries=entries or {}, waiting={}, forced=set(forced))


async def _run_study_pull():
    return await action_pull_observations(
        integration=_study_integration[0], action_config=PullObservationsConfig(study_id="12345"),
    )


_study_integration = [None]


@pytest.fixture
def study_pull(mocker, integration, mock_auth_config, mock_movebank_client, mock_schedule):
    _study_integration[0] = integration
    _study_birds(mock_movebank_client)
    mock_trigger = mocker.patch("app.actions.handlers.trigger_actions", AsyncMock())
    return mock_trigger


@pytest.mark.asyncio
async def test_study_pull_triggers_only_due_birds(study_pull, mock_schedule):
    from app.services.movebank_schedule import BirdSchedule
    now = time.time()
    mock_schedule.read_schedule.return_value = _snapshot({
        "A": BirdSchedule(due_at=now - 10, events_seen=10),
        "B": BirdSchedule(due_at=now + 3600, events_seen=20),
        "C": BirdSchedule(due_at=now + 3600, events_seen=29),
    })

    result = await _run_study_pull()

    assert result == {"individuals_found": 3, "due": 2, "sub_actions_triggered": 2, "not_due": 1}
    configs = study_pull.await_args.kwargs["configs"]
    assert [c.individual.id for c in configs] == ["A", "C"]
    assert configs[1].number_of_events_at_trigger == 30
    assert mock_schedule.mark_waiting.await_args.args[1] == ["A", "C"]


def _waiting_snapshot(waiting):
    from app.services.movebank_schedule import ScheduleSnapshot
    return ScheduleSnapshot(entries={}, waiting=waiting, forced=set())


@pytest.fixture
def warn_mocks(mocker, study_pull, mock_schedule):
    from types import SimpleNamespace
    return SimpleNamespace(
        log=mocker.patch("app.actions.handlers.log_action_activity", AsyncMock()),
        once=mocker.patch("app.actions.handlers.state_manager.set_if_absent", AsyncMock(return_value=True)),
        schedule=mock_schedule,
    )


@pytest.mark.asyncio
async def test_overdue_birds_are_reported_once_per_hour(warn_mocks):
    from app.services.activity_logger import LogLevel
    now = time.time()
    warn_mocks.schedule.read_schedule.return_value = _waiting_snapshot({"A": now - 4 * 3600, "B": now - 3600})

    await _run_study_pull()

    call = warn_mocks.log.await_args.kwargs
    assert call["level"] == LogLevel.WARNING
    assert call["action_id"] == "pull_observations"
    assert call["title"] == "1 individual has had no completed Movebank pull for over 3 hours"
    assert [i["id"] for i in call["data"]["individuals"]] == ["A"]
    assert call["data"]["study_id"] == "12345"
    assert call["data"]["total"] == 1
    assert call["data"]["individuals"][0]["hours_waiting"] == pytest.approx(4.0, abs=0.1)
    assert warn_mocks.once.await_args.args[1] == "pull_overdue_warning"
    assert warn_mocks.once.await_args.kwargs["ttl_seconds"] == 3600


@pytest.mark.asyncio
async def test_overdue_warning_is_throttled(warn_mocks):
    warn_mocks.once.return_value = False
    warn_mocks.schedule.read_schedule.return_value = _waiting_snapshot({"A": time.time() - 4 * 3600})

    await _run_study_pull()

    assert not warn_mocks.log.called


@pytest.mark.asyncio
async def test_overdue_warning_ignores_birds_not_in_listing(warn_mocks):
    warn_mocks.schedule.read_schedule.return_value = _waiting_snapshot({"GONE": time.time() - 9 * 3600})

    await _run_study_pull()

    assert not warn_mocks.log.called


@pytest.mark.asyncio
async def test_overdue_warning_lists_at_most_20_and_reports_total(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_schedule, warn_mocks):
    ids = [f"B{n:02d}" for n in range(25)]
    rows = [{**INDIVIDUAL_ROW, "id": i} for i in ids]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    now = time.time()
    mock_schedule.read_schedule.return_value = _waiting_snapshot(
        {i: now - (10 + n) * 3600 for n, i in enumerate(ids)})

    await _run_study_pull()

    call = warn_mocks.log.await_args.kwargs
    assert call["title"].startswith("25 individuals have had no completed Movebank pull for over 3 hours")
    assert call["data"]["total"] == 25
    assert len(call["data"]["individuals"]) == 20
    assert call["data"]["individuals"][0]["id"] == "B24"


@pytest.mark.asyncio
async def test_listing_skip_is_reported(mocker, integration, mock_auth_config, mock_movebank_client, warn_mocks):
    from app.services.movebank_connections import NoConnectionSlot
    from app.services.activity_logger import LogLevel
    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)

    result = await _run_study_pull()

    assert result == {"skipped": "no_connection_slot"}
    call = warn_mocks.log.await_args.kwargs
    assert call["level"] == LogLevel.WARNING
    assert "could not be listed" in call["title"]
    assert "45 s" in call["title"]
    assert warn_mocks.once.await_args.args[1] == "pull_listing_skipped_warning"


@pytest.mark.asyncio
async def test_warning_failure_does_not_fail_the_pull(warn_mocks, study_pull):
    warn_mocks.log.side_effect = RuntimeError("portal down")
    warn_mocks.schedule.read_schedule.return_value = _waiting_snapshot({"A": time.time() - 4 * 3600})

    result = await _run_study_pull()

    assert result["sub_actions_triggered"] == 3


@pytest.mark.asyncio
async def test_throttle_failure_does_not_fail_the_pull(warn_mocks):
    warn_mocks.once.side_effect = RuntimeError("redis down")
    warn_mocks.schedule.read_schedule.return_value = _waiting_snapshot({"A": time.time() - 4 * 3600})

    result = await _run_study_pull()

    assert result["sub_actions_triggered"] == 3


@pytest.mark.asyncio
async def test_study_pull_triggers_bird_without_entry(study_pull, mock_schedule):
    from app.services.movebank_schedule import BirdSchedule
    now = time.time()
    mock_schedule.read_schedule.return_value = _snapshot({
        "A": BirdSchedule(due_at=now + 3600, events_seen=10),
        "B": BirdSchedule(due_at=now + 3600, events_seen=20),
    })

    result = await _run_study_pull()

    assert result["sub_actions_triggered"] == 1
    assert [c.individual.id for c in study_pull.await_args.kwargs["configs"]] == ["C"]


@pytest.mark.asyncio
async def test_study_pull_triggers_forced_bird(study_pull, mock_schedule):
    from app.services.movebank_schedule import BirdSchedule
    now = time.time()
    mock_schedule.read_schedule.return_value = _snapshot(
        {i: BirdSchedule(due_at=now + 3600, events_seen=n) for i, n in (("A", 10), ("B", 20), ("C", 30))},
        forced={"B"},
    )

    result = await _run_study_pull()

    assert result["sub_actions_triggered"] == 1
    assert [c.individual.id for c in study_pull.await_args.kwargs["configs"]] == ["B"]


@pytest.mark.asyncio
async def test_study_pull_triggers_everything_when_schedule_is_empty(study_pull, mock_schedule):
    # read_schedule's answer on a Redis error: an empty snapshot
    result = await _run_study_pull()

    assert result == {"individuals_found": 3, "due": 3, "sub_actions_triggered": 3, "not_due": 0}
    assert [c.individual.id for c in study_pull.await_args.kwargs["configs"]] == ["A", "B", "C"]


@pytest.mark.asyncio
async def test_study_pull_triggers_everything_when_switch_is_off(study_pull, mock_schedule, mocker):
    from app.services.movebank_schedule import BirdSchedule
    mocker.patch("app.actions.handlers.settings.PULL_SCHEDULE_ENABLED", False)
    now = time.time()
    # A is overdue; B and C are in the future with unchanged counts (the switch ignores count changes)
    mock_schedule.read_schedule.return_value = _snapshot({
        "A": BirdSchedule(due_at=now - 10, events_seen=10),
        "B": BirdSchedule(due_at=now + 3600, events_seen=20),
        "C": BirdSchedule(due_at=now + 3600, events_seen=29),
    })

    result = await _run_study_pull()

    assert result == {"individuals_found": 3, "due": 1, "sub_actions_triggered": 3, "not_due": 2}
    assert [c.individual.id for c in study_pull.await_args.kwargs["configs"]] == ["A", "B", "C"]
    assert mock_schedule.mark_waiting.await_args.args[1] == ["A"]


@pytest.mark.asyncio
async def test_study_pull_publishes_nothing_when_no_bird_is_due(study_pull, mock_schedule):
    from app.services.movebank_schedule import BirdSchedule
    now = time.time()
    mock_schedule.read_schedule.return_value = _snapshot(
        {i: BirdSchedule(due_at=now + 3600, events_seen=n) for i, n in (("A", 10), ("B", 20), ("C", 30))}
    )

    result = await _run_study_pull()

    assert result == {"individuals_found": 3, "due": 0, "sub_actions_triggered": 0, "not_due": 3}
    assert not study_pull.called


@pytest.mark.asyncio
async def test_study_pull_waits_for_a_listing_slot(study_pull, mock_connection_slot, mocker):
    from contextlib import asynccontextmanager
    calls = []

    @asynccontextmanager
    async def _slot(username, **kwargs):
        calls.append((username, kwargs))
        yield
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _slot)

    await _run_study_pull()

    assert len(calls) == 1
    assert calls[0][1] == {"wait_seconds": 45}


def _sub_action_config(**overrides):
    individual = {**INDIVIDUAL_ROW, **overrides.pop("individual_overrides", {})}
    return PullEventsForIndividualConfig(study_id="12345", individual=individual, **overrides)


def _gps_event(event_id, ts):
    return {
        "event_id": str(event_id),
        "timestamp": ts,
        "location_lat": "1.5",
        "location_long": "2.5",
        "individual_id": "111",
        "sensor_type_id": "653",
    }


def _make_individual(**overrides):
    from app.actions.client import Individual
    return Individual.parse_obj({**INDIVIDUAL_ROW, **overrides})


@pytest.fixture(autouse=True)
def job_not_cancelled(mocker, request):
    """The per-individual step checks the job's cancelled flag in Redis at
    entry; stub it False by default so handler tests don't need a live Redis.
    Cancellation tests re-patch it explicitly, and tests that request
    fake_backfill_redis drive the real BackfillJob against the in-memory fake."""
    if "fake_backfill_redis" in request.fixturenames:
        return
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_cancelled", AsyncMock(return_value=False))


@pytest.fixture
def mock_state_store(mocker, mock_schedule):
    """In-memory stand-in for the module-level state_manager in handlers. Re-read
    requests (kept in the pull schedule's Redis, not the state manager) live in
    the same dict under (integration id, "reread_request", individual id)."""
    store = {}
    mock_schedule.reread_store = store

    async def get_state(integration_id, action_id, source_id="no-source"):
        return store.get((str(integration_id), action_id, source_id), {})

    async def set_state(integration_id, action_id, state, source_id="no-source", expire=None):
        store[(str(integration_id), action_id, source_id)] = state

    async def delete_state(integration_id, action_id, source_id="no-source"):
        store.pop((str(integration_id), action_id, source_id), None)

    manager = mocker.patch("app.actions.handlers.state_manager")
    manager.get_state = AsyncMock(side_effect=get_state)
    manager.set_state = AsyncMock(side_effect=set_state)
    manager.delete_state = AsyncMock(side_effect=delete_state)

    return store


@pytest.mark.asyncio
async def test_pull_events_sends_observations_and_updates_cursor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    events = [_gps_event(100, "2026-01-01 10:00:00.000"), _gps_event(101, "2026-01-01 11:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert result["observations_sent"] == 2
    assert mock_send.await_count >= 1
    sent = [obs for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert len(sent) == 2
    assert sent[0]["source"] == "111"
    # Cursor state persisted: GPS sensor advanced to the newest event.
    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    state = IndividualState.parse_obj(saved)
    assert state.get_sensor_state(653).highest_event_id == 101
    assert state.get_sensor_state(653).latest_timestamp == datetime(2026, 1, 1, 11, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_pull_events_chunks_sends_by_configured_batch_size(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    mocker.patch("app.actions.handlers.settings.OBSERVATIONS_BATCH_SIZE", 2)
    events = [_gps_event(100 + i, f"2026-01-01 1{i}:00:00.000") for i in range(5)]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert result["observations_sent"] == 5
    assert [len(call.kwargs["observations"]) for call in mock_send.await_args_list] == [2, 2, 1]


def _recorded(mock_schedule):
    """(outcome, clear_waiting, events_seen) of the single record_outcome call."""
    mock_schedule.record_outcome.assert_awaited_once()
    kw = mock_schedule.record_outcome.await_args.kwargs
    return kw["outcome"], kw["clear_waiting"], kw["events_seen"]


@pytest.mark.asyncio
async def test_pull_records_fetched_with_event_count(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120)
    )

    assert result == {"observations_sent": 1}
    assert _recorded(mock_schedule) == ("fetched", True, 120)
    kw = mock_schedule.record_outcome.await_args.kwargs
    assert kw["previous"] is None
    assert kw["schedule_enabled"] is True
    assert mock_schedule.record_outcome.await_args.args == (str(integration.id), "111")


@pytest.mark.asyncio
async def test_pull_records_nothing_new_when_window_is_empty(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock())

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120)
    )

    assert result["observations_sent"] == 0
    assert _recorded(mock_schedule) == ("nothing_new", True, 120)
    # The old one-hour quiet flag is gone: the schedule decides when to look again.
    assert not any(key[1] == "pull_events_for_individual_quiet" for key in mock_state_store)


@pytest.mark.asyncio
async def test_pull_records_no_slot_and_keeps_waiting(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, caplog
):
    import logging
    from app.services.movebank_connections import NoConnectionSlot

    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    with caplog.at_level(logging.WARNING, logger="app.actions.handlers"):
        result = await action_pull_events_for_individual(
            integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120)
        )

    assert result["skipped"] == "no_connection_slot"
    assert _recorded(mock_schedule) == ("no_slot", False, None)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Pull skipped for" in m and "individual:111" in m and "no Movebank connection slot" in m
               for m in warnings)


@pytest.mark.asyncio
async def test_pull_rate_limited_is_a_recorded_skip(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, caplog
):
    import logging
    from movebank_client.errors import MBRateLimitError

    async def _gen(**kwargs):
        yield _gps_event(100, "2026-01-01 10:00:00.000")
        raise MBRateLimitError("Rate limit retries exhausted")
    mock_movebank_client.get_individual_events_by_time = _gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    with caplog.at_level(logging.WARNING, logger="app.actions.handlers"):
        result = await action_pull_events_for_individual(
            integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120)
        )

    assert result == {"skipped": "rate_limited", "observations_sent": 0}
    assert mock_send.await_count == 0  # the partial window is discarded, not sent
    assert _recorded(mock_schedule) == ("rate_limited", False, None)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Pull skipped for" in m and "individual:111" in m and "rate limited by Movebank" in m
               for m in warnings)


@pytest.mark.asyncio
async def test_pull_rate_limited_keeps_empty_stretch_progress(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # Like the no-slot skip, a rate limit after an empty window saves how far
    # the empty stretch was scanned.
    from movebank_client.errors import MBRateLimitError
    key = (str(integration.id), "pull_events_for_individual", "111")
    cursor_ts = datetime.now(tz=timezone.utc) - timedelta(days=15)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 500)
    mock_state_store[key] = state.dict()
    calls = {"count": 0}

    async def _gen(**kwargs):
        calls["count"] += 1
        if calls["count"] > 1:
            raise MBRateLimitError("Rate limit retries exhausted")
        return
        yield
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["skipped"] == "rate_limited"
    assert IndividualState.parse_obj(mock_state_store[key]).scan_from == cursor_ts + timedelta(days=5)


@pytest.mark.asyncio
async def test_pull_records_error_and_reraises(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(side_effect=RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        await action_pull_events_for_individual(
            integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120)
        )

    assert _recorded(mock_schedule) == ("error", False, None)


@pytest.mark.asyncio
async def test_pull_cancellation_records_nothing(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi",
                 AsyncMock(side_effect=asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert not mock_schedule.record_outcome.called


@pytest.mark.asyncio
@pytest.mark.parametrize("first_window_size, clear_waiting", [(0, False), (5, True)])
async def test_pull_time_budget_clears_waiting_only_if_a_window_was_sent(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule,
        first_window_size, clear_waiting
):
    gen, calls = make_sized_events_generator([first_window_size, 0])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    # Time for one 5-day window of a 15-day scan only.
    clock = iter([0, 0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))

    await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(maximum_lookback_hours=360, number_of_events_at_trigger=120),
    )

    assert calls["count"] == 1
    assert _recorded(mock_schedule) == ("time_budget", clear_waiting, None)


@pytest.mark.asyncio
async def test_pull_time_budget_when_window_is_interrupted(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    # Deadline and loop check pass; the first per-sensor check is already out of time.
    clock = iter([0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert _recorded(mock_schedule) == ("time_budget", False, None)


@pytest.mark.asyncio
async def test_pull_record_cap_before_now_is_time_budget(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mocker.patch("app.actions.handlers.MAXIMUM_RECORDS_PER_INDIVIDUAL", 1)
    gen, calls = make_sized_events_generator([1])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(maximum_lookback_hours=360, number_of_events_at_trigger=120),
    )

    assert calls["count"] == 1
    assert _recorded(mock_schedule) == ("time_budget", True, None)


@pytest.mark.asyncio
async def test_pull_not_pullable_without_timestamp_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"timestamp_start": ""},
                                         number_of_events_at_trigger=120),
    )

    assert result == {"skipped": "no_timestamp_start"}
    # The listing count is kept, so an unchanged count does not make it due every tick.
    assert _recorded(mock_schedule) == ("not_pullable", True, 120)


@pytest.mark.asyncio
async def test_pull_not_pullable_without_supported_sensors(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"sensor_type_ids": "no-such-sensor"}),
    )

    assert result == {"skipped": "no_supported_sensors"}
    assert _recorded(mock_schedule) == ("not_pullable", True, None)


@pytest.mark.asyncio
async def test_pull_skips_when_not_due(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_schedule import BirdSchedule
    mock_movebank_client.get_individual_events_by_time = mocker.MagicMock()
    mock_schedule.read_bird.return_value = (BirdSchedule(due_at=time.time() + 3600, events_seen=120), False)

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120)
    )

    assert result == {"skipped": "not_due"}
    assert not mock_movebank_client.get_individual_events_by_time.called
    assert not mock_schedule.record_outcome.called
    mock_schedule.read_bird.assert_awaited_once_with(str(integration.id), "111")


@pytest.mark.asyncio
async def test_pull_runs_when_event_count_changed_before_due_time(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_schedule import BirdSchedule
    entry = BirdSchedule(due_at=time.time() + 3600, events_seen=120)
    mock_schedule.read_bird.return_value = (entry, False)
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=121)
    )

    assert result == {"observations_sent": 1}
    assert _recorded(mock_schedule) == ("fetched", True, 121)
    assert mock_schedule.record_outcome.await_args.kwargs["previous"] is entry


@pytest.mark.asyncio
async def test_pull_uses_pull_ceiling_for_slots(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_connection_slot
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    from app.actions import handlers
    waiting_slot = handlers.wait_for_movebank_slot  # the autouse stub from conftest

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert waiting_slot.call_args_list
    for call in waiting_slot.call_args_list:
        assert call.args == ("user",)
        assert call.kwargs == {"budget": ANY, "ceiling": 20}
    assert not mock_connection_slot.called  # never the helper that does not wait


@pytest.mark.asyncio
async def test_pull_events_skips_individual_without_timestamp_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"timestamp_start": ""}),
    )
    assert result == {"skipped": "no_timestamp_start"}


@pytest.mark.asyncio
async def test_pull_events_skips_when_caught_up_to_present(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # "no new data" is gated on NOW, not the individual's timestamp_end: only a
    # cursor that has reached the present skips. (A cursor merely at a stale
    # timestamp_end must NOT skip — see test_pull_events_fetches_beyond_stale_...)
    # Cursor is relative to now (an hour ahead) so the test is time-independent.
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, datetime.now(timezone.utc) + timedelta(hours=1), 999)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )
    assert result == {"skipped": "no_new_data"}


@pytest.mark.asyncio
async def test_pull_events_fetches_beyond_stale_timestamp_end(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Regression: Movebank's per-individual timestamp_end metadata lags the live
    # feed. A cursor caught up to a stale timestamp_end (INDIVIDUAL_ROW's is
    # 2026-07-01, before `now`) must NOT freeze the pull — events after it and
    # before now must still be fetched.
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, datetime(2026, 7, 1, tzinfo=timezone.utc), 999)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()
    events = [_gps_event(1000, "2026-07-10 00:00:00.000"), _gps_event(1001, "2026-07-11 00:00:00.000")]

    def gen(**kwargs):
        # Mirror the real client's event-id filter so an advanced cursor doesn't
        # re-yield already-sent events on later windows.
        min_id = kwargs.get("minimum_event_id", 0)
        async def _agen():
            for e in events:
                if int(e["event_id"]) >= min_id:
                    yield e
        return _agen()
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert result.get("observations_sent") == 2
    assert mock_send.await_count >= 1
    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    assert IndividualState.parse_obj(saved).get_sensor_state(653).highest_event_id == 1001


@pytest.mark.asyncio
async def test_pull_events_fetch_window_extends_past_timestamp_end(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Isolates the highest_date=now fix (independent of the no-new-data gate):
    # cursor is BEFORE the stale timestamp_end, so the gate never fires either
    # way; events dated AFTER timestamp_end are only reachable if the fetch
    # window extends to `now`. Uses a range-respecting generator (like Movebank's
    # time-bounded API), so a `min(now, timestamp_end)` cap would never see them.
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, datetime(2026, 6, 25, tzinfo=timezone.utc), 500)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()
    # timestamp_end = 2026-07-01 (INDIVIDUAL_ROW default); events are after it.
    events = [_gps_event(1000, "2026-07-10 00:00:00.000"), _gps_event(1001, "2026-07-12 00:00:00.000")]

    def gen(**kwargs):
        q_start, q_end = kwargs["timestamp_start"], kwargs["timestamp_end"]
        min_id = kwargs.get("minimum_event_id", 0)
        async def _agen():
            for e in events:
                ts = datetime.strptime(e["timestamp"], "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
                if int(e["event_id"]) >= min_id and q_start <= ts < q_end:
                    yield e
        return _agen()
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    # Reachable only because the window now extends to `now`, not timestamp_end.
    assert result.get("observations_sent") == 2


def make_counting_events_generator(events_per_call):
    calls = {"count": 0}

    async def _gen(**kwargs):
        base = calls["count"] * 10000
        calls["count"] += 1
        for i in range(events_per_call):
            yield {
                "event_id": str(base + i + 1),  # real Movebank ids start at 1
                "timestamp": "2026-06-17 00:00:00.000",
                "location_lat": "1.5",
                "location_long": "2.5",
                "individual_id": "111",
                "sensor_type_id": "653",
            }
    return _gen, calls


def make_windowed_events_generator(per_window, sensor_type_id="653"):
    """Async-generator stand-in that yields `per_window` events with timestamps
    spread INSIDE each requested [timestamp_start, timestamp_end) window, so the
    reverse sub-action's timestamp-range keep-filter retains them. Records each
    call's (timestamp_start, timestamp_end) in `calls['windows']`."""
    calls = {"count": 0, "windows": []}

    async def _gen(**kwargs):
        start = kwargs["timestamp_start"]
        end = kwargs["timestamp_end"]
        calls["windows"].append((start, end))
        base = calls["count"] * 100000
        calls["count"] += 1
        span = (end - start).total_seconds()
        for i in range(per_window):
            # Evenly place events strictly inside [start, end).
            offset = span * (i + 1) / (per_window + 1)
            ts = start + timedelta(seconds=offset)
            yield {
                "event_id": str(base + i),
                "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.000"),
                "location_lat": "1.5", "location_long": "2.5",
                "individual_id": "111", "sensor_type_id": sensor_type_id,
            }
    return _gen, calls


def make_reverse_windowed_events_generator(events_per_window, sensor_type_id, overall_start):
    """Stand-in for get_individual_events_by_time whose events' event_id is
    derived from each event's own TIMESTAMP (seconds since `overall_start`), so
    a LATER timestamp always gets a HIGHER event_id — matching Movebank reality
    (ids increase with time).

    This is deliberately different from make_windowed_events_generator above,
    which assigns higher ids to LATER CALLS. In a reverse (recent-first)
    descent, later calls are OLDER windows — the opposite of reality, and not
    useful for proving which window's id should win the finalize merge. Here,
    event_id tracks wall-clock time directly, so whichever window is actually
    more recent has the higher ids, regardless of call order.
    """
    calls = {"count": 0, "windows": [], "window_events": []}

    async def _gen(**kwargs):
        start = kwargs["timestamp_start"]
        end = kwargs["timestamp_end"]
        calls["windows"].append((start, end))
        calls["count"] += 1
        span = (end - start).total_seconds()
        window_events = []
        for i in range(events_per_window):
            # Evenly place events strictly inside [start, end).
            offset = span * (i + 1) / (events_per_window + 1)
            ts = start + timedelta(seconds=offset)
            event_id = int((ts - overall_start).total_seconds())
            event = {
                "event_id": str(event_id),
                "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S.000"),
                "individual_id": "111",
                "sensor_type_id": str(sensor_type_id),
            }
            window_events.append(event)
            yield event
        calls["window_events"].append(window_events)
    return _gen, calls


@pytest.mark.asyncio
async def test_pull_events_respects_max_records_cap(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # 15-day lookback with the default 5-day window => 3 windows would run,
    # but 1200 events per window crosses the 2000 cap after window 2.
    gen, calls = make_counting_events_generator(1200)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(maximum_lookback_hours=360),
    )
    assert result["observations_sent"] == 2400
    # Window 1, then window 2 twice (once from the cursor, then again from the
    # settling margin because it returned records); the third window never ran.
    assert calls["count"] == 3


def make_sized_events_generator(sizes):
    """Yields sizes[n] GPS events on the n-th call (the last size repeats) and
    records each call's (timestamp_start, timestamp_end)."""
    calls = {"count": 0, "windows": []}

    async def _gen(**kwargs):
        calls["windows"].append((kwargs["timestamp_start"], kwargs["timestamp_end"]))
        size = sizes[min(calls["count"], len(sizes) - 1)]
        base = calls["count"] * 100000
        calls["count"] += 1
        for i in range(size):
            # Ids start at 1: a real Movebank event id is never 0, and the pull's
            # dedup keeps an event at or before the cursor only if its id is >= 1.
            yield _gps_event(base + i + 1, "2026-06-17 00:00:00.000")
    return _gen, calls


@pytest.mark.asyncio
async def test_pull_events_shrinks_and_refetches_an_overfull_window(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # First window is too dense to send; it is dropped, shrunk, and re-fetched.
    gen, calls = make_sized_events_generator([3000, 100])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(maximum_lookback_hours=360)
    )

    first_start, first_end = calls["windows"][0]
    retry_start, retry_end = calls["windows"][1]
    assert retry_start == first_start  # cursor did not move
    assert (retry_end - retry_start) < (first_end - first_start)
    sent = [obs for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert len(sent) == result["observations_sent"]
    assert 0 < result["observations_sent"] < 3000  # the overfull window was never sent
    saved = IndividualState.parse_obj(mock_state_store[(str(integration.id), "pull_events_for_individual", "111")])
    assert saved.window_seconds == pytest.approx((retry_end - retry_start).total_seconds())


@pytest.mark.asyncio
async def test_pull_events_reuses_saved_smaller_window(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    state = IndividualState(individual_id="111", study_id="12345", window_seconds=3600)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()
    gen, calls = make_sized_events_generator([10])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    start, end = calls["windows"][0]
    assert end - start == timedelta(hours=1)


@pytest.mark.asyncio
async def test_pull_events_sends_overfull_window_at_floor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    state = IndividualState(individual_id="111", study_id="12345", window_seconds=1)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()
    gen, calls = make_sized_events_generator([3000])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert calls["count"] == 1
    assert result["observations_sent"] == 3000


@pytest.mark.asyncio
async def test_pull_events_stops_taking_windows_after_time_budget(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Clock reads: deadline, first loop check, first sensor check -> 0; then past the budget.
    clock = iter([0, 0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))
    gen, calls = make_sized_events_generator([100])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(maximum_lookback_hours=360),
    )

    assert calls["count"] == 1  # the remaining windows wait for the next run
    assert result["observations_sent"] == 100
    assert (str(integration.id), "pull_events_for_individual", "111") in mock_state_store


@pytest.mark.asyncio
async def test_pull_events_drops_partial_window_when_budget_runs_out_between_sensors(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Deadline, loop check and the first sensor check fit; the second sensor check does not.
    clock = iter([0, 0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))
    gen, calls = make_sized_events_generator([100])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(
            individual_overrides={"sensor_type_ids": "gps,accessory-measurements"}
        ),
    )

    assert calls["count"] == 1
    assert mock_send.await_count == 0
    assert result["observations_sent"] == 0
    # Only the smaller retry window is saved; the event cursor does not move.
    saved = IndividualState.parse_obj(mock_state_store[(str(integration.id), "pull_events_for_individual", "111")])
    assert saved.get_sensor_state(653).latest_timestamp == calls["windows"][0][0]
    assert saved.get_sensor_state(653).highest_event_id == 0


def test_compute_batch_window_falls_back_on_nonpositive_span():
    from app.actions.handlers import _compute_batch_window, DEFAULT_BATCH_WINDOW
    # A non-positive span (e.g. timestamp_start >= now) would give a
    # non-positive, never-advancing window for a high-frequency individual — the
    # guard must fall back to the default.
    assert _compute_batch_window(6000, 0) == DEFAULT_BATCH_WINDOW
    assert _compute_batch_window(6000, -100) == DEFAULT_BATCH_WINDOW
    # A positive span for a high-frequency individual yields a smaller window.
    assert _compute_batch_window(10000, 5 * 86400) < DEFAULT_BATCH_WINDOW
    # Low-frequency individuals always get the default window.
    assert _compute_batch_window(100, 5 * 86400) == DEFAULT_BATCH_WINDOW


@pytest.mark.asyncio
async def test_pull_events_high_frequency_individual_no_events_terminates(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A high-frequency individual (density-sized window) with no new events must
    # terminate cleanly rather than spin. (The zero-span window guard itself is
    # covered by test_compute_batch_window_falls_back_on_nonpositive_span.)
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"number_of_events": "6000"}),
    )
    assert result["observations_sent"] == 0


@pytest.mark.asyncio
async def test_pull_events_does_not_advance_cursor_when_send_fails(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    events = [_gps_event(100, "2026-01-01 10:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(side_effect=Exception("gundi down")))

    with pytest.raises(Exception):
        await action_pull_events_for_individual(
            integration=integration, action_config=_sub_action_config()
        )
    assert (str(integration.id), "pull_events_for_individual", "111") not in mock_state_store


@pytest.mark.asyncio
async def test_pull_events_density_window_applies_without_timestamp_end(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # 60k events over ~30 days => ~2.5-day density window. With a 10-day lookback
    # that means 4 fetch windows; the old 5-day fallback would only run 2.
    start = (datetime.now(tz=timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S.000")
    gen, calls = make_counting_events_generator(0)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(
            maximum_lookback_hours=240,
            individual_overrides={
                "timestamp_start": start,
                "timestamp_end": "",
                "number_of_events": "60000",
            },
        ),
    )

    assert result["observations_sent"] == 0
    assert calls["count"] == 4


@pytest.mark.asyncio
async def test_pull_events_advances_cursor_when_all_events_are_unusable(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Valid timestamps but no individual_id: the transform drops every record.
    events = [{**_gps_event(100, "2026-01-01 10:00:00.000"), "individual_id": ""}]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert result["observations_sent"] == 0
    assert mock_send.await_count == 0
    # Cursors advanced past the unusable events so they aren't refetched forever...
    saved = mock_state_store.get((str(integration.id), "pull_events_for_individual", "111"))
    assert saved is not None
    assert IndividualState.parse_obj(saved).get_sensor_state(653).highest_event_id == 100


@pytest.mark.asyncio
async def test_pull_events_tolerates_whitespace_in_sensor_type_labels(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # "gps, accessory-measurements" (space after comma) must yield BOTH sensors:
    # one fetch call each in the single catch-up window.
    gen, calls = make_counting_events_generator(0)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(
            individual_overrides={"sensor_type_ids": "gps, accessory-measurements"},
        ),
    )

    assert calls["count"] == 2


@pytest.mark.asyncio
async def test_pull_events_advances_event_id_cursor_when_timestamps_unparseable(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Garbage timestamp, valid event_id: the transform drops the record and the
    # timestamp cursor can't move, but the event-id cursor must still advance so
    # the same junk isn't refetched every run.
    events = [{**_gps_event(100, "garbage-timestamp")}]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert result["observations_sent"] == 0
    saved = mock_state_store.get((str(integration.id), "pull_events_for_individual", "111"))
    assert saved is not None
    assert IndividualState.parse_obj(saved).get_sensor_state(653).highest_event_id == 100


@pytest.mark.asyncio
async def test_pull_accessory_query_applies_settling_margin(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # An accessory-only individual with a saved cursor: the query start must be
    # pushed back by ACCESSORY_SETTLING_HOURS so multi-hour-late records are caught.
    from app.actions.client import IndividualState
    from datetime import datetime, timezone
    cursor_ts = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(7842954, cursor_ts, 500)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()

    captured = {}

    async def _gen(**kwargs):
        captured.update(kwargs)
        if False:
            yield {}
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"sensor_type_ids": "accessory-measurements"}),
    )

    # First fetch for the accessory sensor starts >= 12h before the cursor.
    assert captured["sensor_type_ids"] == [7842954]
    assert captured["timestamp_start"] <= cursor_ts - timedelta(hours=12)


GPS = 653
ACC = 7842954
_T = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)


def test_gps_query_rereads_settling_margin():
    assert _query_start_for_sensor(GPS, _T, minimum_event_id=10) == _T - timedelta(hours=72)


def test_gps_query_not_widened_without_prior_events():
    assert _query_start_for_sensor(GPS, _T, minimum_event_id=1) == _T


def test_gps_margin_shrinks_for_dense_tags():
    # 3600 events/hour (1 Hz): 5000 events fit in 5000/3600 hours
    start = _query_start_for_sensor(GPS, _T, minimum_event_id=10, events_per_hour=3600.0)
    assert start == _T - timedelta(hours=5000 / 3600)


def test_gps_margin_full_for_sparse_tags():
    assert _query_start_for_sensor(GPS, _T, 10, events_per_hour=2.0) == _T - timedelta(hours=72)


def test_accessory_margin_unchanged_by_density():
    assert _query_start_for_sensor(ACC, _T, 10, events_per_hour=3600.0) == _T - timedelta(hours=12)


@pytest.mark.asyncio
async def test_pull_gps_late_fix_is_fetched_and_sent(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    cursor_ts = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 100)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()

    captured = {}
    events = [_gps_event(101, "2026-12-08 07:00:00.000")]
    inner = make_events_generator(events)

    async def _gen(**kwargs):
        if captured:  # later windows have nothing new
            return
        captured.update(kwargs)  # the first fetch is the settling re-read
        async for e in inner(**kwargs):
            yield e
    mock_movebank_client.get_individual_events_by_time = _gen
    send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert captured["timestamp_start"] == cursor_ts - timedelta(hours=72)
    # The handler applies the event-id filter itself (_keep_pulled_event); the client's is off.
    assert captured["minimum_event_id"] == 0
    assert result["observations_sent"] == 1
    assert send.called
    saved = mock_state_store.get((str(integration.id), "pull_events_for_individual", "111"))
    gps_state = IndividualState.parse_obj(saved).get_sensor_state(653)
    assert gps_state.latest_timestamp == cursor_ts
    assert gps_state.highest_event_id == 101


@pytest.mark.asyncio
async def test_pull_gps_margin_is_read_once_per_run(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    cursor_ts = datetime.now(tz=timezone.utc) - timedelta(days=15)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 500)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()
    gen, calls = make_sized_events_generator([0])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    starts = [w[0] for w in calls["windows"]]
    assert len(starts) >= 2
    assert starts[0] == cursor_ts - timedelta(hours=72)
    assert all(t >= cursor_ts for t in starts[1:])


@pytest.mark.asyncio
async def test_pull_acquires_connection_slot(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    events = [_gps_event(100, "2026-01-01 10:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    slot = mocker.patch("app.actions.handlers.wait_for_movebank_slot")

    await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    # The pull opened at least one connection under the shared semaphore,
    # keyed by the integration's Movebank username, under the pull's ceiling.
    assert slot.called
    slot.assert_called_with("user", budget=ANY, ceiling=20)


@pytest.mark.asyncio
async def test_backfill_seeds_queue_and_dispatches_up_to_k(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    from app.actions.configurations import BackfillConfig
    rows = [{**INDIVIDUAL_ROW, "id": str(i)} for i in range(5)]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    seen = {}
    configs = {}

    async def fake_seed(self, individual_ids, *, total, range_repr):
        seen["seeded"] = list(individual_ids); seen["total"] = total
    async def fake_next(self):
        return seen["seeded"].pop(0) if seen.get("seeded") else None
    async def fake_incr(self, n=1):
        return n
    async def fake_put_config(self, individual_id, config_json):
        configs[individual_id] = config_json
    async def fake_get_config(self, individual_id):
        return configs.get(individual_id)
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", fake_seed)
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", fake_next)
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", fake_incr)
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", fake_put_config)
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config", fake_get_config)
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 5, "completed": 0, "observations_sent": 0, "in_flight": 0,
                                          "pending_remaining": 0, "range": "r"}))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.settings.BACKFILL_MAX_CONCURRENCY", 3)

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["individuals"] == 5
    assert result["dispatched"] == 3            # K, not all 5
    assert mock_trigger.await_count == 3
    _, kwargs = mock_trigger.await_args_list[0]
    assert kwargs["action_id"] == "backfill_events_for_individual"
    assert kwargs["config"].job_id == result["job_id"]


@pytest.mark.asyncio
async def test_backfill_respects_individual_filter(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    from app.actions.configurations import BackfillConfig
    rows = [{**INDIVIDUAL_ROW, "id": str(i)} for i in range(5)]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    captured = {}
    async def fake_seed(self, individual_ids, *, total, range_repr):
        captured["ids"] = list(individual_ids)
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", fake_seed)
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=1))
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", individual_ids=["2", "4"]),
    )
    assert set(captured["ids"]) == {"2", "4"}


@pytest.mark.asyncio
async def test_backfill_acquires_connection_slot(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    from app.actions.configurations import BackfillConfig
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[])
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    slot = mocker.patch("app.actions.handlers.movebank_slot")
    await action_backfill(integration=integration, action_config=BackfillConfig(study_id="12345", start="all"))
    slot.assert_called_with("user")


@pytest.mark.asyncio
async def test_backfill_individual_finalizes_and_dispatches_next(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from app.actions.client import IndividualState
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 3, tzinfo=timezone.utc)
    # One small window of GPS events fully inside [start, end): the step reaches
    # `end` in a single pass and finalizes.
    events = [_gps_event(10, "2024-01-02 00:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 1, "in_flight": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "completed"
    # The steady-state pull cursor was written from the backfill watermark (ts + event id).
    handed = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    st = IndividualState.parse_obj(handed)
    assert st.get_sensor_state(653).highest_event_id == 10
    # Queue empty -> no next dispatch.
    assert not mock_trigger.called
    # The backfill watermark is cleaned up after a successful finalize.
    assert (str(integration.id), "backfill_watermark", "job-1.111") not in mock_state_store


@pytest.mark.asyncio
async def test_backfill_individual_retriggers_self_when_budget_exhausted(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2026, 1, 1, tzinfo=timezone.utc)   # huge range
    events = [_gps_event(i, "2024-01-02 00:00:00.000") for i in range(3)]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    # Force the time budget to zero so the step stops after the first window.
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0)
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "continued"
    # It re-triggered ITSELF (same individual), not the next one.
    assert mock_trigger.await_count == 1
    _, kwargs = mock_trigger.await_args_list[0]
    assert kwargs["action_id"] == "backfill_events_for_individual"
    assert kwargs["config"].individual.id == "111"


@pytest.mark.asyncio
async def test_backfill_individual_sparse_sensor_reaches_start_without_livelock(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A sensor that returns NO events across a multi-window range must still
    # make bounded progress: the descending cursor (`scan_from`) advances every
    # window regardless of whether events came back, so the step reaches
    # `start` and finalizes instead of getting stuck at `end` forever.
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 20, tzinfo=timezone.utc)  # 19 days -> multiple 5-day windows
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0, "in_flight": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    # Real-ish budget (not 0): plenty for a handful of mocked, near-instant windows.

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "completed"
    assert not mock_trigger.called  # no self re-trigger: bounded, not livelocked
    # The watermark is deleted on a successful finalize (see MINOR-4 fix) — its
    # absence here is proof the descending cursor actually reached `start`
    # in-bounds rather than getting stuck mid-range.
    assert (str(integration.id), "backfill_watermark", "job-1.111") not in mock_state_store


@pytest.mark.asyncio
async def test_backfill_seeds_pull_cursor_at_end_and_finalize_merges_forward(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # End-to-end: an individual with no existing pull cursor gets one seeded
    # to `now` (T0) when action_backfill starts, claiming [T0, +inf) so a
    # concurrent steady-state pull can't reach back into backfill's range.
    # After the sub-action finalizes, the pull cursor must carry backfill's
    # highest event-id forward without moving its timestamp backward.
    from app.actions.configurations import BackfillConfig, BackfillEventsForIndividualConfig
    from app.actions.client import IndividualState
    from datetime import datetime, timezone

    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    before = datetime.now(tz=timezone.utc)
    backfill_result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )
    after = datetime.now(tz=timezone.utc)
    job_id = backfill_result["job_id"]

    seeded = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    seeded_state = IndividualState.parse_obj(seeded)
    seeded_ss = seeded_state.get_sensor_state(653)
    assert seeded_ss.highest_event_id == 0
    assert before <= seeded_ss.latest_timestamp <= after

    # Now run the sub-action to completion for a small range fully in the past.
    # The event's timestamp must fall INSIDE [start, end) below: the new
    # timestamp-range keep-filter drops anything outside the queried window
    # (this whole 2-day range collapses into a single window).
    events = [_gps_event(42, "2025-01-02 00:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 1, "in_flight": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())

    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 1, 3, tzinfo=timezone.utc)
    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id=job_id, start=start, end=end,
        ),
    )
    assert result["status"] == "completed"

    merged = IndividualState.parse_obj(
        mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    )
    merged_ss = merged.get_sensor_state(653)
    # Backfill's event-id carries forward...
    assert merged_ss.highest_event_id == 42
    # ...but the pull cursor's timestamp never moves backward past what it
    # already claimed at seed time.
    assert merged_ss.latest_timestamp == seeded_ss.latest_timestamp


@pytest.mark.asyncio
async def test_backfill_individual_backs_off_when_no_slot(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from app.services.movebank_connections import NoConnectionSlot
    from datetime import datetime, timezone
    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.movebank_slot", _raise)
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )
    assert result["status"] == "backoff"
    # Re-triggered self to retry later; did not finalize.
    assert mock_trigger.await_count == 1
    assert mock_trigger.await_args_list[0].kwargs["config"].individual.id == "111"


@pytest.mark.asyncio
async def test_backfill_individual_duplicate_delivery_is_acked_without_running(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    from app.actions.backfill_queue import STEP_STALE
    mocker.patch("app.actions.backfill_queue.BackfillJob.claim_step", AsyncMock(return_value=STEP_STALE))
    mock_finish = mocker.patch("app.actions.backfill_queue.BackfillJob.finish_step", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mock_cancelled = mocker.patch("app.actions.backfill_queue.BackfillJob.is_cancelled", AsyncMock(return_value=False))
    mock_decr = mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=3,
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "duplicate", "step_seq": 3}
    # Nothing ran: no re-trigger (no second chain), no fetch, no in-flight change.
    assert not mock_trigger.called
    assert not mock_movebank_client.get_individual_events_by_time.called
    assert not mock_decr.called
    assert not mock_cancelled.called
    assert not mock_finish.called    # a skipped duplicate never advances the chain


@pytest.mark.asyncio
async def test_backfill_individual_retriggers_carry_the_next_step_number(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_step_claim_and_delay
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from app.services.movebank_connections import NoConnectionSlot
    from datetime import datetime, timezone
    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.movebank_slot", _raise)
    from unittest.mock import ANY
    from app.actions.backfill_queue import STEP_ACQUIRED
    mock_claim = mocker.patch("app.actions.backfill_queue.BackfillJob.claim_step", AsyncMock(return_value=STEP_ACQUIRED))
    mock_finish = mocker.patch("app.actions.backfill_queue.BackfillJob.finish_step", AsyncMock(return_value=True))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.settings.BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS", 15)

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=4,
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result["status"] == "backoff"
    mock_claim.assert_awaited_once_with("111", 4, ANY, ttl_seconds=ANY, run_id="")
    # Handed off with the same lease token it claimed with.
    token = mock_claim.await_args.args[2]
    mock_finish.assert_awaited_once_with("111", 4, token)
    # Waited before re-publishing, and published the NEXT step, not this one again.
    mock_step_claim_and_delay.assert_awaited_once_with(15)
    assert mock_trigger.await_args_list[0].kwargs["config"].step_seq == 5


def _real_step_lease(mocker):
    """Undo the autouse claim stubs so the handler drives the real lease
    scripts against fake_backfill_redis."""
    from app.actions.backfill_queue import BackfillJob
    for name in ("claim_step", "renew_step_lease", "finish_step", "release_step", "reset_steps"):
        mocker.patch.object(BackfillJob, name, _REAL_BACKFILL_JOB_METHODS[name])


@pytest.mark.asyncio
async def test_backfill_step_that_fails_after_claiming_runs_again_on_redelivery(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, fake_backfill_redis,
):
    # Review on PR 38: a step that dies after claiming (here a Redis error on the
    # cancelled check) must not leave a permanent "started" mark that makes its
    # redelivery look like a duplicate. No successor exists in that case, so
    # dropping the redelivery would strand the individual with in_flight held.
    from app.actions.backfill_queue import BackfillJob
    _real_step_lease(mocker)
    mocker.patch("app.actions.backfill_queue._client", return_value=fake_backfill_redis)
    job = BackfillJob(str(integration.id), "job-1")
    await job.seed([], total=1, range_repr="r")
    await job.incr_in_flight()
    mocker.patch.object(BackfillJob, "is_cancelled",
                        AsyncMock(side_effect=[ConnectionError("redis blip"), False]))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    cfg = BackfillEventsForIndividualConfig(
        study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=2,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    with pytest.raises(ConnectionError):
        await action_backfill_events_for_individual(integration=integration, action_config=cfg)
    # The lease went back; the chain did not advance.
    assert fake_backfill_redis.store["strings"] == {}

    redelivered = await action_backfill_events_for_individual(integration=integration, action_config=cfg)

    assert redelivered["status"] != "duplicate"
    assert mock_movebank_client.get_individual_events_by_time.called


@pytest.mark.asyncio
async def test_backfill_step_redelivered_while_holder_is_dead_takes_over_once_the_lease_lapses(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, fake_backfill_redis,
):
    # A worker killed mid-step (OOM, instance loss) never releases its lease.
    # The redelivery waits; the lease lapses inside that wait; the redelivery runs.
    from app.actions.backfill_queue import BackfillJob
    _real_step_lease(mocker)
    mocker.patch("app.actions.backfill_queue._client", return_value=fake_backfill_redis)
    mocker.patch("app.actions.handlers.settings.BACKFILL_STEP_CLAIM_POLL_SECONDS", 0)
    job = BackfillJob(str(integration.id), "job-1")
    await job.seed([], total=1, range_repr="r")
    assert await job.claim_step("111", 2, "dead-worker", ttl_seconds=30) == "acquired"
    lease_key = job._lease("111")
    real_claim = _REAL_BACKFILL_JOB_METHODS["claim_step"]
    calls = []

    async def claim_then_lapse(self, *args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            fake_backfill_redis.store["strings"].pop(lease_key, None)   # the TTL runs out
        return await real_claim(self, *args, **kwargs)

    mocker.patch.object(BackfillJob, "claim_step", claim_then_lapse)
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    cfg = BackfillEventsForIndividualConfig(
        study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=2,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    result = await action_backfill_events_for_individual(integration=integration, action_config=cfg)

    assert result["status"] != "duplicate"
    assert len(calls) == 2
    assert mock_movebank_client.get_individual_events_by_time.called


@pytest.mark.asyncio
async def test_backfill_step_held_by_a_live_worker_is_skipped_after_one_lease_period(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, fake_backfill_redis,
):
    from app.actions.backfill_queue import BackfillJob
    _real_step_lease(mocker)
    mocker.patch("app.actions.backfill_queue._client", return_value=fake_backfill_redis)
    mocker.patch("app.actions.handlers.settings.BACKFILL_STEP_LEASE_SECONDS", 0)
    mocker.patch("app.actions.handlers.settings.BACKFILL_STEP_CLAIM_POLL_SECONDS", 0)
    job = BackfillJob(str(integration.id), "job-1")
    await job.seed([], total=1, range_repr="r")
    assert await job.claim_step("111", 2, "live-worker", ttl_seconds=30) == "acquired"
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    cfg = BackfillEventsForIndividualConfig(
        study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=2,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )

    result = await action_backfill_events_for_individual(integration=integration, action_config=cfg)

    assert result == {"status": "duplicate", "step_seq": 2}
    assert not mock_movebank_client.get_individual_events_by_time.called
    assert not mock_trigger.called
    assert fake_backfill_redis.store["strings"][job._lease("111")] == "live-worker"


@pytest.mark.asyncio
async def test_backfill_individual_movebank_rate_limit_pauses_without_counting_an_attempt(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_step_claim_and_delay
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from movebank_client.errors import MBRateLimitError
    from datetime import datetime, timezone
    mock_movebank_client.get_individual_events_by_time = mocker.MagicMock(
        side_effect=MBRateLimitError("Rate limit retries exhausted after 3 attempts over 31.0s")
    )
    mock_incr = mocker.patch("app.actions.backfill_queue.BackfillJob.incr_attempts", AsyncMock(return_value=1))
    mock_record_completion = mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.settings.BACKFILL_RATE_LIMIT_RETRY_DELAY_SECONDS", 45)

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "rate_limited"}
    assert not mock_incr.called              # a 429 is not a failed attempt
    assert not mock_record_completion.called  # and never finalizes the individual
    mock_step_claim_and_delay.assert_awaited_once_with(45)
    assert mock_trigger.await_count == 1
    assert mock_trigger.await_args_list[0].kwargs["config"].step_seq == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ConnectTimeout("timed out"), httpx.ConnectError("refused")])
async def test_backfill_individual_unreachable_movebank_waits_longer_before_the_next_attempt(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store,
        mock_step_claim_and_delay, error,
):
    """A call that cannot connect now fails in seconds, not a minute. The
    attempt still counts, but the wait before the next one keeps a short outage
    from using up every attempt."""
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    mock_movebank_client.get_individual_events_by_time = mocker.MagicMock(side_effect=error)
    mock_incr = mocker.patch("app.actions.backfill_queue.BackfillJob.incr_attempts", AsyncMock(return_value=1))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.settings.BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS", 15)
    mocker.patch("app.actions.handlers.settings.BACKFILL_UNREACHABLE_RETRY_DELAY_SECONDS", 60)

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "retry", "attempts": 1}
    assert mock_incr.await_count == 1
    mock_step_claim_and_delay.assert_awaited_once_with(60)
    assert mock_trigger.await_count == 1


@pytest.mark.asyncio
async def test_backfill_individual_unreachable_gundi_keeps_the_short_wait(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store,
        mock_step_claim_and_delay,
):
    """The Gundi send raises the same httpx connection errors once its own
    retries run out, and it can fail late in a step. Only a Movebank fetch that
    could not connect gets the longer wait."""
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone

    async def _events(**kwargs):
        yield _gps_event(300, "2026-12-03 10:00:00")
    mock_movebank_client.get_individual_events_by_time = _events
    mocker.patch("app.actions.handlers.send_observations_to_gundi",
                 AsyncMock(side_effect=httpx.ConnectError("gundi unreachable")))
    mock_incr = mocker.patch("app.actions.backfill_queue.BackfillJob.incr_attempts", AsyncMock(return_value=1))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.settings.BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS", 15)
    mocker.patch("app.actions.handlers.settings.BACKFILL_UNREACHABLE_RETRY_DELAY_SECONDS", 60)

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
            start=datetime(2026, 12, 1, tzinfo=timezone.utc), end=datetime(2026, 12, 5, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "retry", "attempts": 1}
    assert mock_incr.await_count == 1
    mock_step_claim_and_delay.assert_awaited_once_with(15)


@pytest.mark.asyncio
async def test_backfill_dispatch_resets_the_chain_and_publishes_step_zero(mocker, integration):
    from app.actions.backfill_queue import BackfillJob
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from app.actions.handlers import _dispatch_backfill_individual
    from datetime import datetime, timezone
    stored = BackfillEventsForIndividualConfig(
        study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=9,
        start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
    ).json()
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 0, "observations_sent": 0, "in_flight": 0, "range": "r", "pending_remaining": 0}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config", AsyncMock(return_value=stored))
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=1))
    mock_reset = mocker.patch("app.actions.backfill_queue.BackfillJob.reset_steps", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    await _dispatch_backfill_individual(str(integration.id), BackfillJob(str(integration.id), "job-1"), "111")

    mock_reset.assert_awaited_once_with("111")
    assert mock_trigger.await_args_list[0].kwargs["config"].step_seq == 0


@pytest.mark.asyncio
async def test_backfill_dispatch_stamps_the_jobs_run_id_on_step_zero(mocker, integration):
    from app.actions.backfill_queue import BackfillJob
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from app.actions.handlers import _dispatch_backfill_individual
    from datetime import datetime, timezone
    stored = BackfillEventsForIndividualConfig(
        study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=9, run_id="run-old",
        start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
    ).json()
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 0, "observations_sent": 0, "in_flight": 0, "range": "r", "pending_remaining": 0}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config", AsyncMock(return_value=stored))
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=1))
    mocker.patch("app.actions.backfill_queue.BackfillJob.run_id", AsyncMock(return_value="run-new"))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    await _dispatch_backfill_individual(str(integration.id), BackfillJob(str(integration.id), "job-1"), "111")

    cfg = mock_trigger.await_args_list[0].kwargs["config"]
    assert (cfg.step_seq, cfg.run_id) == (0, "run-new")


@pytest.mark.asyncio
async def test_backfill_step_from_an_earlier_run_is_dropped(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.backfill_queue import STEP_STALE_RUN
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    mock_claim = mocker.patch("app.actions.backfill_queue.BackfillJob.claim_step", AsyncMock(return_value=STEP_STALE_RUN))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=12, run_id="run-old",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "duplicate", "step_seq": 12}
    assert mock_claim.await_args.kwargs["run_id"] == "run-old"
    assert not mock_trigger.called
    assert not mock_movebank_client.get_individual_events_by_time.called


@pytest.mark.asyncio
async def test_backfill_sync_trigger_hands_off_before_the_successor_runs_inline(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from app.services.movebank_connections import NoConnectionSlot
    from datetime import datetime, timezone
    mocker.patch("app.actions.handlers.settings.TRIGGER_ACTIONS_ALWAYS_SYNC", True)
    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.movebank_slot", _raise)
    order = []
    async def _finish(*a, **k):
        order.append("finish"); return True
    async def _trigger(*a, **k):
        order.append("trigger")
    mock_finish = mocker.patch("app.actions.backfill_queue.BackfillJob.finish_step", AsyncMock(side_effect=_finish))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock(side_effect=_trigger))

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result["status"] == "backoff"
    # The chain advanced before the inline successor ran, and only once.
    assert order == ["finish", "trigger"]
    assert mock_finish.await_count == 1


@pytest.mark.asyncio
async def test_backfill_lease_loss_stops_the_running_step(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    mocker.patch("app.actions.handlers.settings.BACKFILL_STEP_LEASE_SECONDS", 0.3)
    mocker.patch("app.actions.backfill_queue.BackfillJob.renew_step_lease", AsyncMock(return_value=False))
    mock_finish = mocker.patch("app.actions.backfill_queue.BackfillJob.finish_step", AsyncMock(return_value=True))
    mock_release = mocker.patch("app.actions.backfill_queue.BackfillJob.release_step", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    async def _slow(**kwargs):
        await asyncio.sleep(5)   # the fetch outlives the lease
        yield _gps_event(100, "2025-06-01 10:00:00.000")
    mock_movebank_client.get_individual_events_by_time = _slow

    started = time.monotonic()
    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=2,
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "superseded", "step_seq": 2}
    assert time.monotonic() - started < 3          # stopped at the first failed renewal, not after the fetch
    assert not mock_trigger.called                 # no successor: the other holder owns the chain
    assert not mock_finish.called and not mock_release.called


@pytest.mark.asyncio
async def test_backfill_unconfirmed_lease_stops_the_step_and_republishes_it(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_step_claim_and_delay
):
    """Renewals that error (Redis unreachable) keep the worker going only until
    the last confirmed lease expiry. Past that nobody is known to hold the step,
    so it stops, releases, and re-publishes ITSELF (same step, same run) rather
    than acking as superseded and ending the chain."""
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    mocker.patch("app.actions.handlers.settings.BACKFILL_STEP_LEASE_SECONDS", 0.3)
    mocker.patch("app.actions.handlers.settings.BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS", 15)
    mocker.patch("app.actions.backfill_queue.BackfillJob.renew_step_lease", AsyncMock(side_effect=ConnectionError("redis down")))
    mock_finish = mocker.patch("app.actions.backfill_queue.BackfillJob.finish_step", AsyncMock(return_value=True))
    mock_release = mocker.patch("app.actions.backfill_queue.BackfillJob.release_step", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    async def _slow(**kwargs):
        await asyncio.sleep(5)
        yield _gps_event(100, "2025-06-01 10:00:00.000")
    mock_movebank_client.get_individual_events_by_time = _slow

    started = time.monotonic()
    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=2, run_id="run-a",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    elapsed = time.monotonic() - started
    assert result == {"status": "retry", "reason": "lease_unconfirmed", "step_seq": 2}
    assert 0.3 <= elapsed < 2          # ran through the lease, not beyond it (and not for the whole fetch)
    assert mock_release.await_count == 1 and not mock_finish.called
    mock_step_claim_and_delay.assert_awaited_once_with(15)
    republished = mock_trigger.await_args_list[0].kwargs["config"]
    assert (republished.step_seq, republished.run_id) == (2, "run-a")   # the same step, not its successor


@pytest.mark.asyncio
async def test_backfill_hung_lease_renewal_still_stops_the_step_at_expiry(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_step_claim_and_delay
):
    """A renewal call that never returns is bounded by the heartbeat interval,
    so the expiry check still runs and the step is stopped and re-published."""
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    mocker.patch("app.actions.handlers.settings.BACKFILL_STEP_LEASE_SECONDS", 0.3)
    async def _hang(*a, **k):
        await asyncio.sleep(30)
    mocker.patch("app.actions.backfill_queue.BackfillJob.renew_step_lease", AsyncMock(side_effect=_hang))
    mocker.patch("app.actions.backfill_queue.BackfillJob.release_step", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    async def _slow(**kwargs):
        await asyncio.sleep(5)
        yield _gps_event(100, "2025-06-01 10:00:00.000")
    mock_movebank_client.get_individual_events_by_time = _slow

    started = time.monotonic()
    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", step_seq=1,
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "retry", "reason": "lease_unconfirmed", "step_seq": 1}
    assert time.monotonic() - started < 2
    assert mock_trigger.await_args_list[0].kwargs["config"].step_seq == 1


@pytest.mark.asyncio
async def test_backfill_individual_abandoned_after_max_attempts(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    mock_movebank_client.get_individual_events_by_time = mocker.MagicMock(side_effect=RuntimeError("mb down"))
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_attempts", AsyncMock(return_value=6))  # over the max
    mock_record_completion = mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mock_decr_in_flight = mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0, "in_flight": 0, "range": "r"}))
    warn = mocker.patch("app.actions.handlers.logger.warning")

    backfill_end = datetime(2026, 1, 1, tzinfo=timezone.utc)
    # Mirror production: action_backfill's _seed_pull_cursor_at_end always runs
    # before a sub-action can be dispatched, so a pull cursor already exists by
    # the time this abandon path is reached. The abandon merge
    # (_merge_backfill_into_pull_cursor with create_if_missing=False) only writes
    # onto an existing cursor; pre-seed one here so that path is exercised
    # instead of the create-fresh path it must NOT take.
    seeded = IndividualState(individual_id="111", study_id="12345", local_identifier="tag-1")
    seeded.coverage_start = backfill_end
    seeded.update_sensor_state(653, backfill_end, 0)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = seeded.dict()

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=backfill_end,
        ),
    )
    assert result["status"] == "abandoned"
    assert warn.called
    # Finalize ran exactly once on the abandon path — no double-counting.
    assert mock_record_completion.await_count == 1
    assert mock_decr_in_flight.await_count == 1
    # Abandoned with zero progress (cursor never descended past `end`): the
    # reached-floor record still writes, but at the original boundary — a
    # no-op floor, not a data loss.
    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    assert IndividualState.parse_obj(saved).coverage_start == datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_backfill_individual_finalize_error_is_not_misclassified_as_this_individuals_failure(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A clean fetch/send loop reaches `end` and finalizes; if the dispatch-next
    # trigger_action (part of finalize's post-processing) raises, that error must
    # propagate rather than being caught by this individual's except-Exception —
    # otherwise an already-completed individual would be retried/abandoned and
    # _finalize_backfill_individual would run a second time (double
    # record_completion / decr_in_flight).
    from app.actions.configurations import BackfillEventsForIndividualConfig
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 3, tzinfo=timezone.utc)
    events = [_gps_event(10, "2024-01-02 00:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mock_record_completion = mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=False))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 2, "completed": 1, "observations_sent": 1, "in_flight": 1,
                                          "pending_remaining": 1, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    # dispatch-next rolls back + requeues the next individual when trigger fails,
    # then re-raises — mock both so the RuntimeError (not a Redis error) surfaces.
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=2))
    mocker.patch("app.actions.backfill_queue.BackfillJob.requeue", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value="222"))
    # A real stored config for the NEXT individual, so dispatch-next actually
    # reaches trigger_action (rather than short-circuiting on a missing blob).
    next_config = BackfillEventsForIndividualConfig(
        study_id="12345", individual={**INDIVIDUAL_ROW, "id": "222"}, job_id="job-1", start=start, end=end,
    )
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config",
                 AsyncMock(return_value=next_config.json()))
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=2))
    mocker.patch("app.actions.handlers.state_manager.set_if_absent", AsyncMock(return_value=True))
    # The dispatch-next trigger_action (inside finalize, via _dispatch_backfill_individual)
    # raises once the fetch loop has already completed successfully.
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock(side_effect=RuntimeError("pubsub down")))

    with pytest.raises(RuntimeError, match="pubsub down"):
        await action_backfill_events_for_individual(
            integration=integration,
            action_config=BackfillEventsForIndividualConfig(
                study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
            ),
        )

    # This individual's own completion was recorded exactly once — the finalize
    # error was NOT treated as this individual's failure (no retry/abandon).
    assert mock_record_completion.await_count == 1


@pytest.mark.asyncio
async def test_pull_accessory_query_not_widened_without_prior_events(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A freshly-seeded accessory cursor (highest_event_id == 0 — e.g. right
    # after _seed_pull_cursor_at_end at backfill start) must NOT be widened:
    # doing so would re-read [T-settling, T) with minimum_event_id=1 and
    # re-emit duplicates of everything already sent in that span.
    from app.actions.client import IndividualState
    from datetime import datetime, timezone
    cursor_ts = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(7842954, cursor_ts, 0)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()

    captured = {}

    async def _gen(**kwargs):
        captured.update(kwargs)
        if False:
            yield {}
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"sensor_type_ids": "accessory-measurements"}),
    )

    assert captured["sensor_type_ids"] == [7842954]
    # No widening: query starts exactly at the cursor, not settling hours before it.
    assert captured["timestamp_start"] == cursor_ts


@pytest.mark.asyncio
async def test_backfill_individual_density_window_applies(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A high-frequency individual must get a narrower, density-sized window in
    # backfill too (mirroring the pull's _compute_batch_window), not always
    # the 5-day default.
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 31, tzinfo=timezone.utc)  # 30-day range
    gen, calls = make_counting_events_generator(0)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0, "in_flight": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    # This test is about the density-sized window; the generator returns no
    # events, which would otherwise widen the window after each fetch.
    mocker.patch("app.actions.handlers.settings.BACKFILL_EMPTY_WINDOW_GROWTH", 1.0)

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345",
            individual={**INDIVIDUAL_ROW, "number_of_events": "60000"},
            job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "completed"
    # 30-day range at a ~2.5-day density window => 12 windows, not the 6 the
    # 5-day default would take.
    assert calls["count"] == 12


@pytest.mark.asyncio
async def test_backfill_individual_stops_at_per_step_record_backstop(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A dense window can return far more than density sizing expects. The
    # per-step backstop must stop taking more windows once this step's total
    # crosses it, persisting progress and re-triggering rather than risking
    # the invocation running past its execution budget.
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 1, 1, tzinfo=timezone.utc)  # huge range, many windows available
    gen, calls = make_windowed_events_generator(3000)  # 3000 in-range events/window, GPS-only
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "continued"
    # 4 windows * 3000 = 12000 >= the 10000 backstop: stopped rather than
    # continuing to sweep the (still huge) remaining range in one invocation.
    assert calls["count"] == 4
    assert result["observations_sent"] == 12000
    assert mock_trigger.await_count == 1


@pytest.mark.asyncio
async def test_backfill_window_over_cap_is_discarded_then_sent_after_shrink(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A fully-fetched over-cap window is DISCARDED (not sent); the window shrinks
    # and persists, and only a later (floor-sized) window is actually sent. With
    # the windowed generator every fetch returns 3 in-range events (> cap 2), so
    # the window shrinks to the floor in one step, then the floor window is sent
    # anyway. Windows now descend from `end`.
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_BACKFILL_WINDOW", 2)
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 259200)  # 3 days
    mocker.patch("app.actions.handlers.settings.BACKFILL_WINDOW_SHRINK_SAFETY", 0.8)
    gen, calls = make_windowed_events_generator(3)  # 3 in-range events > cap 2 on every fetch
    mock_movebank_client.get_individual_events_by_time = gen
    send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 2, tzinfo=timezone.utc),  # 1-day range
        ),
    )

    # Two fetches (one discarded at 5d, one sent at the 3d floor) but only ONE
    # send — proving the over-cap fetch was discarded, not sent.
    assert calls["count"] == 2
    assert send.call_count == 1
    # The floor-sized window sent here also happens to finish this individual
    # (a 3-day window exceeds the 1-day range), so _finalize_backfill_individual
    # deletes the watermark blob as part of normal completion cleanup — checking
    # mock_state_store post-hoc would just see it gone. Assert against the
    # set_state call the shrink step made instead, which is what actually
    # proves the window was persisted at the floor.
    from app.actions import handlers as handlers_module
    persisted_windows = [
        call.args[2].get("window_seconds")
        for call in handlers_module.state_manager.set_state.call_args_list
        if call.args[1] == "backfill_watermark"
    ]
    assert persisted_windows and all(float(w) == 259200 for w in persisted_windows)


@pytest.mark.asyncio
async def test_backfill_honours_persisted_window_seconds(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A persisted window_seconds from a prior step is used instead of the density
    # estimate: in reverse, the sub-action queries with timestamp_start ==
    # cursor - persisted window. scan_from is one minute past `start` so the
    # descending cursor has room to take a 60s window without clamping to start.
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-01-01T00:01:00+00:00", "window_seconds": 60.0,
    }
    starts, ends = [], []
    def gen(**kwargs):
        starts.append(kwargs.get("timestamp_start"))
        ends.append(kwargs.get("timestamp_end"))
        async def _agen():
            for _ in ():
                yield None
        return _agen()
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 1)

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 0, 2, tzinfo=timezone.utc),  # 2-minute range
        ),
    )

    # First window is [scan_from - 60s, scan_from), not a 5-day-wide window.
    assert starts[0] == datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc)
    assert ends[0] == datetime(2024, 1, 1, 0, 1, tzinfo=timezone.utc)


def test_resolve_start_clamps_operator_date_to_first_record(mocker):
    from app.actions.client import Individual
    mocker.patch("app.actions.handlers.settings.BACKFILL_START_CLAMP_MARGIN_SECONDS", 86400)
    ind = Individual.parse_obj(INDIVIDUAL_ROW)  # timestamp_start 2025-01-01
    floor = datetime(2024, 12, 31, tzinfo=timezone.utc)

    # Earlier than the tag's history: pulled up to first record minus the margin.
    assert _resolve_start("2016-01-01", ind) == floor
    assert _resolve_start(datetime(2016, 1, 1, tzinfo=timezone.utc), ind) == floor
    # A naive programmatic datetime is normalised to UTC before the comparison.
    assert _resolve_start(datetime(2016, 1, 1), ind) == floor
    assert _resolve_start(datetime(2025, 6, 1), ind) == datetime(2025, 6, 1, tzinfo=timezone.utc)
    # Inside the tag's history: untouched.
    assert _resolve_start("2025-06-01", ind) == datetime(2025, 6, 1, tzinfo=timezone.utc)
    # "all" still means the first record itself (no margin: completed "all"
    # runs recorded coverage_start == timestamp_start).
    assert _resolve_start("all", ind) == ind.timestamp_start
    # No first record known: nothing to clamp against.
    bare = Individual.parse_obj({**INDIVIDUAL_ROW, "timestamp_start": None})
    assert _resolve_start("2016-01-01", bare) == datetime(2016, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_backfill_empty_windows_grow_up_to_the_cap(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Every window comes back empty: the window should double after each one
    # (BACKFILL_EMPTY_WINDOW_GROWTH) until MAX_BACKFILL_WINDOW_SECONDS, so a gap
    # is crossed in a few fetches instead of one per floor-sized window.
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-01-01T01:00:00+00:00", "window_seconds": 60.0,
    }
    starts, ends = [], []
    def gen(**kwargs):
        starts.append(kwargs.get("timestamp_start"))
        ends.append(kwargs.get("timestamp_end"))
        async def _agen():
            for _ in ():
                yield None
        return _agen()
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 1)
    mocker.patch("app.actions.handlers.settings.BACKFILL_EMPTY_WINDOW_GROWTH", 2.0)
    mocker.patch("app.actions.handlers.settings.MAX_BACKFILL_WINDOW_SECONDS", 480)

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 1, tzinfo=timezone.utc),  # 1-hour range
        ),
    )

    widths = [int((e - s).total_seconds()) for s, e in zip(starts, ends)]
    # 60 -> 120 -> 240 -> 480 (cap) -> 480 ... until the hour is covered.
    assert widths[:5] == [60, 120, 240, 480, 480]
    assert sum(widths) == 3600
    assert starts[-1] == datetime(2024, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_backfill_empty_window_growth_is_bounded_by_density(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # The absolute cap is huge here; growth must still stop at
    # BACKFILL_EMPTY_WINDOW_MAX_MULTIPLE density-sized windows (60s * 4 = 240s).
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-01-01T01:00:00+00:00", "window_seconds": 60.0,
    }
    starts, ends = [], []
    def gen(**kwargs):
        starts.append(kwargs.get("timestamp_start"))
        ends.append(kwargs.get("timestamp_end"))
        async def _agen():
            for _ in ():
                yield None
        return _agen()
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 1)
    mocker.patch("app.actions.handlers.settings.BACKFILL_EMPTY_WINDOW_GROWTH", 2.0)
    mocker.patch("app.actions.handlers.settings.MAX_BACKFILL_WINDOW_SECONDS", 10 ** 9)
    mocker.patch("app.actions.handlers.settings.BACKFILL_EMPTY_WINDOW_MAX_MULTIPLE", 4.0)
    mocker.patch("app.actions.handlers.DEFAULT_BATCH_WINDOW", timedelta(seconds=60))  # density window

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 1, tzinfo=timezone.utc),
        ),
    )

    widths = [int((e - s).total_seconds()) for s, e in zip(starts, ends)]
    assert widths[:4] == [60, 120, 240, 240]
    assert max(widths) == 240


@pytest.mark.asyncio
async def test_backfill_single_slow_fetch_is_cut_at_the_budget_and_window_halved(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # One sensor only, so there is no between-sensor deadline check: the fetch
    # itself must be bounded by the remaining budget. An overrun discards the
    # window, persists a halved window with the cursor unchanged, and
    # re-triggers, instead of finishing late (and sending) or being
    # hard-cancelled with the window still persisted.
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-01-01T01:00:00+00:00", "window_seconds": 600.0,
    }
    async def _slow(**kwargs):
        # An in-range event is buffered BEFORE the fetch stalls, so the test
        # proves the partial window is discarded rather than merely empty.
        yield _gps_event(1, "2024-01-01 00:55:00.000")
        await asyncio.sleep(0.3)  # far past the (patched) budget
        yield _gps_event(2, "2024-01-01 00:54:00.000")
    mock_movebank_client.get_individual_events_by_time = _slow
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 1)
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0.05)  # 40ms budget

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result["status"] == "continued"
    assert mock_send.await_count == 0          # the partial window was discarded
    assert mock_trigger.await_count == 1       # continuation scheduled
    saved = mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")]
    assert saved["scan_from"] == "2024-01-01T01:00:00+00:00"   # cursor unchanged
    assert saved["window_seconds"] == 300.0                    # halved from 600


def _patch_backfill_job(mocker, **overrides):
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_attempts",
                 AsyncMock(return_value=overrides.get("attempts", 1)))


@pytest.mark.asyncio
async def test_backfill_normal_end_of_step_does_not_shrink_the_window(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # The last window of (almost) every step straddles the deadline. That is
    # not a slow fetch: the window must be left alone, or it would ratchet down
    # to the floor step after step.
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-06-01T00:00:00+00:00", "window_seconds": 60.0,
    }
    async def _quick(**kwargs):
        await asyncio.sleep(0.002)  # fast fetch; the LOOP runs until the deadline
        for _ in ():
            yield None
    mock_movebank_client.get_individual_events_by_time = _quick
    _patch_backfill_job(mocker)
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 1)
    mocker.patch("app.actions.handlers.settings.BACKFILL_EMPTY_WINDOW_GROWTH", 1.0)
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0.1)  # 80ms budget

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),       # far more windows than the budget allows
            end=datetime(2024, 6, 1, tzinfo=timezone.utc),
        ),
    )

    assert result["status"] == "continued"
    saved = mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")]
    assert saved["window_seconds"] == 60.0                       # not halved
    assert saved["scan_from"] < "2024-06-01T00:00:00+00:00"      # and progress was made


@pytest.mark.asyncio
async def test_backfill_slow_fetch_at_the_floor_counts_as_an_attempt(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # At MIN_BACKFILL_WINDOW_SECONDS there is nothing smaller to try, so a fetch
    # that outruns the budget fails the step through the attempt counter
    # instead of re-triggering the identical fetch forever.
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-01-01T01:00:00+00:00", "window_seconds": 600.0,
    }
    async def _slow(**kwargs):
        await asyncio.sleep(0.3)
        for _ in ():
            yield None
    mock_movebank_client.get_individual_events_by_time = _slow
    _patch_backfill_job(mocker, attempts=1)
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 600)  # already at the floor
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0.05)

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "retry", "attempts": 1}
    saved = mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")]
    assert saved["window_seconds"] == 600.0   # unchanged: nothing smaller to try


@pytest.mark.asyncio
async def test_backfill_clipped_empty_window_does_not_grow(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A window shortened by `start` says nothing about density; an empty result
    # there must not widen the persisted window.
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-01-01T00:00:30+00:00", "window_seconds": 60.0,
    }
    async def _empty(**kwargs):
        for _ in ():
            yield None
    mock_movebank_client.get_individual_events_by_time = _empty
    _patch_backfill_job(mocker)
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 1)
    persisted = []
    real_set = mock_state_store.__class__  # noqa: F841 (documenting intent)
    orig = None
    import app.actions.handlers as h
    orig_set_state = h.state_manager.set_state
    async def _capture(*args, **kwargs):
        if kwargs.get("source_id") == "job-x.111" and isinstance(args[2], dict):
            persisted.append(args[2].get("window_seconds"))
        return await orig_set_state(*args, **kwargs)
    mocker.patch.object(h.state_manager, "set_state", side_effect=_capture)

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),   # only 30s left: the window is clipped
            end=datetime(2024, 1, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert persisted and all(w == 60.0 for w in persisted)


@pytest.mark.asyncio
async def test_backfill_provider_timeout_inside_fetch_reaches_the_retry_handler(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A TimeoutError raised BY the fetch (the provider client giving up) is a
    # provider failure, not our budget running out: it must go through the
    # attempt-counted handler (retry -> abandon), not the discard-and-halve
    # path that resets the counter and would retry forever.
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")] = {
        **st.dict(), "scan_from": "2024-01-01T01:00:00+00:00", "window_seconds": 600.0,
    }
    async def _provider_timeout(**kwargs):
        raise asyncio.TimeoutError("provider read timed out")
        yield  # pragma: no cover - makes this an async generator
    mock_movebank_client.get_individual_events_by_time = _provider_timeout
    _patch_backfill_job(mocker, attempts=2)
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 1)
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 540)  # plenty of budget

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 1, 1, 1, tzinfo=timezone.utc),
        ),
    )

    assert result == {"status": "retry", "attempts": 2}
    saved = mock_state_store[(str(integration.id), "backfill_watermark", "job-x.111")]
    assert saved["window_seconds"] == 600.0                    # not halved
    assert saved["scan_from"] == "2024-01-01T01:00:00+00:00"   # cursor unchanged


@pytest.mark.asyncio
async def test_backfill_individual_checks_deadline_between_sensor_fetches(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # The deadline must be checked BETWEEN per-sensor fetches within a window,
    # not only between windows: a dense window's own fetches can exceed the
    # budget, and there is no PubSub redelivery to recover a killed step.
    # Uses a real (tiny) deadline and a real sleep on the first sensor's fetch
    # rather than mocking time.monotonic, which asyncio's own loop internals
    # also call (mocking it globally breaks the event loop itself).
    #
    # The first sensor's fetch DOES return an event before the deadline is hit
    # on the second sensor. The whole window must be discarded (not partially
    # sent) — see test_backfill_individual_resumed_window_does_not_duplicate_
    # sensor_already_fetched below for the duplicate-send regression this
    # atomicity guards against.
    import asyncio
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 3, tzinfo=timezone.utc)
    calls = {"gps": 0, "accessory": 0}

    async def _gen(**kwargs):
        if kwargs["sensor_type_ids"] == [653]:
            calls["gps"] += 1
            await asyncio.sleep(0.1)  # simulate a slow first-sensor request
            yield _gps_event(1, "2024-01-02 12:00:00.000")
        else:
            calls["accessory"] += 1
    mock_movebank_client.get_individual_events_by_time = _gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    # A tiny real budget: comfortably survives until after the GPS fetch is
    # requested, but is exhausted by the time the 0.1s sleep completes.
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0.01)
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345",
            individual={**INDIVIDUAL_ROW, "sensor_type_ids": "gps, accessory-measurements"},
            job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "continued"
    assert calls["gps"] == 1
    assert calls["accessory"] == 0  # deadline hit before this sensor's fetch
    assert mock_trigger.await_count == 1
    # Discard-on-interrupt: the GPS event already fetched must NOT be sent and
    # the cursor must not advance — the whole window, including the sensor
    # already fetched, is redone. But the fetch itself outran the budget, so
    # the retry gets a halved window (persisted, like the pull path does)
    # rather than the identical fetch again.
    assert mock_send.await_count == 0
    saved = mock_state_store.get((str(integration.id), "backfill_watermark", "job-1.111"))
    assert saved["scan_from"] == end.isoformat()                   # cursor unchanged
    assert saved["window_seconds"] == timedelta(days=5).total_seconds() / 2


@pytest.mark.asyncio
async def test_backfill_individual_resumed_window_does_not_duplicate_sensor_already_fetched(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Regression for the reverse-backfill duplicate-send bug: when the
    # deadline hits between a window's per-sensor fetches, the whole window
    # must be discarded (not partially sent). Call 1's GPS fetch succeeds but
    # the accessory fetch is cut off by the deadline; call 2 then resumes the
    # (unmoved) cursor and re-fetches BOTH sensors over the identical window.
    # If the window were partially sent on call 1 (the bug), the GPS event
    # would be sent again on call 2 -> a duplicate observation.
    import asyncio
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 3, tzinfo=timezone.utc)
    call_state = {"slow_first_fetch": True}

    async def _gen(**kwargs):
        stid = kwargs["sensor_type_ids"][0]
        if stid == 653:  # gps
            if call_state["slow_first_fetch"]:
                await asyncio.sleep(0.1)  # call 1 only: blow the deadline mid-window
            yield _gps_event(1, "2024-01-02 12:00:00.000")
        else:  # accessory-measurements
            yield {
                "event_id": "2", "timestamp": "2024-01-02 12:00:00.000",
                "individual_id": "111", "sensor_type_id": str(stid),
                "location_lat": "1.5", "location_long": "2.5",
            }
    mock_movebank_client.get_individual_events_by_time = _gen

    sent_event_ids = []

    async def _send(observations, integration_id):
        sent_event_ids.extend(o["additional"]["event_id"] for o in observations)
        return []
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(side_effect=_send))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 2, "in_flight": 0, "range": "r"}))

    config = BackfillEventsForIndividualConfig(
        study_id="12345",
        individual={**INDIVIDUAL_ROW, "sensor_type_ids": "gps,accessory-measurements"},
        job_id="job-1", start=start, end=end,
    )

    # Call 1: deadline hits between sensors -> window discarded whole, cursor
    # unmoved, nothing sent.
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0.01)
    result1 = await action_backfill_events_for_individual(integration=integration, action_config=config)
    assert result1["status"] == "continued"
    assert sent_event_ids == []

    # Call 2: resumes at the SAME (unmoved) cursor with a generous deadline,
    # so both sensors fetch successfully this time.
    call_state["slow_first_fetch"] = False
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 100)
    await action_backfill_events_for_individual(integration=integration, action_config=config)

    # The gps sensor's event ("1") must be sent exactly once across both
    # calls — not duplicated because call 1 partially sent the window.
    assert sent_event_ids.count("1") == 1
    assert sent_event_ids.count("2") == 1


@pytest.mark.asyncio
async def test_backfill_individual_resets_attempts_after_successful_step(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 3, tzinfo=timezone.utc)
    events = [_gps_event(10, "2024-01-02 00:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 1, "in_flight": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mock_reset = mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "completed"
    mock_reset.assert_awaited_once_with("111")


@pytest.mark.asyncio
async def test_backfill_dry_run_reports_the_plan_without_seeding_or_dispatching(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillConfig
    from app.actions.client import IndividualState
    from datetime import datetime, timezone
    rows = [
        {**INDIVIDUAL_ROW, "id": "fresh", "local_identifier": "never pulled", "timestamp_start": "2025-01-01 00:00:00.000"},
        {**INDIVIDUAL_ROW, "id": "done", "local_identifier": "fully covered", "timestamp_start": "2025-01-01 00:00:00.000"},
        {**INDIVIDUAL_ROW, "id": "part", "local_identifier": "partly covered", "timestamp_start": "2025-01-01 00:00:00.000"},
        {**INDIVIDUAL_ROW, "id": "hist", "local_identifier": "history no floor", "timestamp_start": "2025-01-01 00:00:00.000"},
    ]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    done = IndividualState(individual_id="done", study_id="12345"); done.coverage_start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    part = IndividualState(individual_id="part", study_id="12345"); part.coverage_start = datetime(2025, 3, 2, tzinfo=timezone.utc)
    hist = IndividualState(individual_id="hist", study_id="12345"); hist.update_sensor_state(653, datetime(2026, 1, 1, tzinfo=timezone.utc), 5)
    for st in (done, part, hist):
        mock_state_store[(str(integration.id), "pull_events_for_individual", st.individual_id)] = st.dict()
    mock_exists = mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mock_seed = mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mock_put = mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mock_seed_cursor = mocker.patch("app.actions.handlers._seed_pull_cursor_at_end", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", dry_run=True),
    )

    assert result["dry_run"] is True
    assert (result["individuals"], result["needs_backfill"], result["covered"], result["skipped_existing"]) == (4, 2, 1, 1)
    by = {r["local_identifier"]: r for r in result["report"]}
    assert by["never pulled"]["status"] == "needs_backfill" and by["never pulled"]["coverage_floor"] is None
    assert by["never pulled"]["days_missing"] > 365
    assert by["partly covered"]["status"] == "needs_backfill" and by["partly covered"]["days_missing"] == 60
    assert by["fully covered"]["status"] == "covered" and by["fully covered"]["days_missing"] == 0
    assert by["history no floor"]["status"] == "skipped_existing"
    assert [r["local_identifier"] for r in result["report"]][:2] == ["never pulled", "partly covered"]  # largest gap first
    # Nothing was touched: no job state, no cursors, no dispatch, and an active
    # job for the same parameters does not block the audit.
    assert not mock_seed.called and not mock_put.called and not mock_trigger.called and not mock_seed_cursor.called
    assert not mock_exists.called


def test_backfill_config_dry_run_excludes_cancel_and_restart():
    from app.actions.configurations import BackfillConfig
    import pydantic
    for flag in ("cancel", "restart"):
        with pytest.raises(pydantic.ValidationError):
            BackfillConfig(study_id="12345", dry_run=True, **{flag: True})
    assert BackfillConfig(study_id="12345", dry_run=True).dry_run is True


@pytest.mark.asyncio
async def test_backfill_skips_individuals_with_existing_cursor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillConfig
    from app.actions.client import IndividualState
    from datetime import datetime, timezone
    rows = [{**INDIVIDUAL_ROW, "id": str(i)} for i in range(3)]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    # Individual "1" already has a steady-state pull cursor: backfill is for
    # initial load only, so it must be skipped, not queued.
    existing_state = IndividualState(individual_id="1", study_id="12345")
    existing_state.update_sensor_state(653, datetime(2026, 1, 1, tzinfo=timezone.utc), 5)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "1")] = existing_state.dict()

    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    warn = mocker.patch("app.actions.handlers.logger.warning")

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["individuals"] == 2       # "1" excluded
    assert result["skipped_existing"] == 1
    assert warn.call_count == 1             # exactly one summary warning
    assert "skipped 1 individuals" in warn.call_args[0][0]


@pytest.mark.asyncio
async def test_backfill_skips_reseed_when_job_already_active(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # A redelivered/double-clicked backfill command hashes to the SAME job_id.
    # If that job is already active, action_backfill must not re-seed (which
    # would re-zero counters and re-RPUSH/double-dispatch individuals already
    # in flight).
    from app.actions.configurations import BackfillConfig
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    # Genuinely active: work is in flight, so this must bail (not resume).
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 2, "completed": 0, "observations_sent": 0,
                                          "in_flight": 2, "pending_remaining": 0, "range": "r"}))
    mock_seed = mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mock_put_config = mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mock_next = mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["already_active"] is True
    assert not mock_seed.called
    assert not mock_trigger.called
    assert "job_id" in result
    assert mock_seed.await_count == 0
    assert mock_put_config.await_count == 0
    assert mock_next.await_count == 0
    assert mock_trigger.await_count == 0


@pytest.mark.asyncio
async def test_dispatch_backfill_individual_skips_missing_config_to_next_pending(mocker):
    # If the first individual's stored config is missing (e.g. a lost/evicted
    # Redis entry), the dispatch driver must advance to the next pending
    # individual instead of silently stalling the cascade.
    from app.actions.handlers import _dispatch_backfill_individual
    from app.actions.configurations import BackfillEventsForIndividualConfig
    from datetime import datetime, timezone

    job = mocker.MagicMock()
    job.job_id = "job-1"
    job.snapshot = AsyncMock(return_value={
        "pending_remaining": 1, "total": 2, "completed": 0,
        "observations_sent": 0, "in_flight": 0, "range": "r",
    })
    good_config = BackfillEventsForIndividualConfig(
        study_id="12345", individual={**INDIVIDUAL_ROW, "id": "222"}, job_id="job-1",
        start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=datetime(2024, 1, 3, tzinfo=timezone.utc),
    )
    # "111"'s config is missing; "222" (next in the pending queue) has one.
    job.get_individual_config = AsyncMock(side_effect=[None, good_config.json()])
    job.reset_steps = AsyncMock()
    job.run_id = AsyncMock(return_value="run-x")
    job.next_individual = AsyncMock(return_value="222")
    job.incr_in_flight = AsyncMock(return_value=1)
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    await _dispatch_backfill_individual("int-1", job, "111")

    job.get_individual_config.assert_any_call("111")
    job.get_individual_config.assert_any_call("222")
    assert mock_trigger.await_count == 1
    _, kwargs = mock_trigger.await_args_list[0]
    assert kwargs["config"].individual.id == "222"


@pytest.mark.asyncio
async def test_dispatch_backfill_individual_gives_up_after_exhausting_queue(mocker):
    # Every stored config is missing (e.g. the whole configs hash was lost):
    # the fallback loop must be bounded by the queue's length, not spin forever.
    from app.actions.handlers import _dispatch_backfill_individual

    job = mocker.MagicMock()
    job.job_id = "job-1"
    job.snapshot = AsyncMock(return_value={
        "pending_remaining": 2, "total": 3, "completed": 0,
        "observations_sent": 0, "in_flight": 0, "range": "r",
    })
    job.get_individual_config = AsyncMock(return_value=None)
    job.next_individual = AsyncMock(side_effect=["222", "333", None])
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    await _dispatch_backfill_individual("int-1", job, "111")

    assert mock_trigger.await_count == 0
    # Bounded: pending_remaining(2) + 1 for the passed-in id == 3 attempts max.
    assert job.get_individual_config.await_count <= 3


@pytest.mark.asyncio
async def test_backfill_resumes_stalled_job_when_nothing_in_flight(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # A prior invocation seeded the job but crashed before dispatching: the job
    # exists, has pending work, and nothing is in flight. A re-run must RESUME
    # (dispatch from the queue), not bail out with already_active.
    from app.actions.configurations import BackfillConfig
    rows = [{**INDIVIDUAL_ROW, "id": str(i)} for i in range(3)]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    pending = ["0", "1", "2"]

    async def fake_next(self):
        return pending.pop(0) if pending else None
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 3, "completed": 0, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 3, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", fake_next)
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=1))
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config",
                 AsyncMock(return_value='{"study_id":"12345","individual":' +
                           __import__("json").dumps(INDIVIDUAL_ROW) +
                           ',"job_id":"job-x","start":"2024-01-01T00:00:00+00:00","end":"2024-02-01T00:00:00+00:00"}'))
    mock_seed = mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    mocker.patch("app.actions.handlers.settings.BACKFILL_MAX_CONCURRENCY", 2)

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result.get("resumed") is True
    assert result["dispatched"] == 2            # up to K, from the stalled queue
    assert mock_trigger.await_count == 2
    assert not mock_seed.called                 # did NOT re-seed


@pytest.mark.asyncio
async def test_backfill_bails_when_job_genuinely_active(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # Job exists AND has work in flight: a re-run must NOT dispatch anything.
    from app.actions.configurations import BackfillConfig
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[{**INDIVIDUAL_ROW, "id": "0"}])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 3, "completed": 1, "observations_sent": 10,
                                          "in_flight": 2, "pending_remaining": 1, "range": "r"}))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result.get("already_active") is True
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_pull_observations_skips_on_no_connection_slot(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # A saturated Movebank connection budget must NOT fail the scheduled tick;
    # it skips cleanly and no sub-actions are triggered (next tick retries).
    from app.services.movebank_connections import NoConnectionSlot
    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)
    mock_trigger = mocker.patch("app.actions.handlers.trigger_actions", AsyncMock())

    result = await action_pull_observations(
        integration=integration,
        action_config=PullObservationsConfig(study_id="12345"),
    )

    assert result == {"skipped": "no_connection_slot"}
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_pull_events_skips_on_no_connection_slot(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # NoConnectionSlot during the per-sensor fetch is a clean skip, not a failure.
    from app.services.movebank_connections import NoConnectionSlot
    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    assert result["skipped"] == "no_connection_slot"


@pytest.mark.asyncio
async def test_dispatch_rolls_back_and_requeues_on_trigger_failure(mocker):
    # If trigger_action raises, in_flight must be rolled back and the individual
    # re-queued (not lost) — otherwise in_flight stays inflated and the resume
    # path can never fire.
    from app.actions.backfill_queue import BackfillJob
    from app.actions.handlers import _dispatch_backfill_individual
    calls = {"incr": 0, "decr": 0, "requeued": []}

    async def fake_snapshot(self):
        return {"total": 1, "completed": 0, "observations_sent": 0, "in_flight": 0,
                "pending_remaining": 0, "range": "r"}
    async def fake_get_config(self, iid):
        return ('{"study_id":"12345","individual":' + __import__("json").dumps(INDIVIDUAL_ROW) +
                ',"job_id":"job-x","start":"2024-01-01T00:00:00+00:00","end":"2024-02-01T00:00:00+00:00"}')
    async def fake_incr(self, n=1):
        calls["incr"] += 1; return 1
    async def fake_decr(self):
        calls["decr"] += 1; return 0
    async def fake_requeue(self, iid):
        calls["requeued"].append(iid)
    mocker.patch.object(BackfillJob, "snapshot", fake_snapshot)
    mocker.patch.object(BackfillJob, "get_individual_config", fake_get_config)
    mocker.patch.object(BackfillJob, "incr_in_flight", fake_incr)
    mocker.patch.object(BackfillJob, "decr_in_flight", fake_decr)
    mocker.patch.object(BackfillJob, "requeue", fake_requeue)
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock(side_effect=RuntimeError("pubsub down")))

    job = BackfillJob("int-1", "job-x")
    with pytest.raises(RuntimeError, match="pubsub down"):
        await _dispatch_backfill_individual("int-1", job, "111")

    assert calls["incr"] == 1
    assert calls["decr"] == 1              # rolled back
    assert calls["requeued"] == ["111"]    # not lost


@pytest.mark.asyncio
async def test_pull_first_run_stamps_coverage_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Fresh individual (no saved cursor): coverage_start is stamped at
    # default_start = now - lookback (NOT timestamp_end, which can be stale).
    events = [_gps_event(100, "2026-06-30 10:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    before = datetime.now(timezone.utc)
    await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(maximum_lookback_hours=24),
    )
    after = datetime.now(timezone.utc)

    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    state = IndividualState.parse_obj(saved)
    # Stamped at (a `now` captured during the call) - 24h, so it lands in the window.
    assert before - timedelta(hours=24) <= state.coverage_start <= after - timedelta(hours=24)


@pytest.mark.asyncio
async def test_pull_second_run_preserves_coverage_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A saved cursor with an existing coverage_start must not be overwritten.
    prior = IndividualState(individual_id="111", study_id="12345")
    prior.update_sensor_state(653, datetime(2026, 6, 1, tzinfo=timezone.utc), 50)
    prior.coverage_start = datetime(2020, 1, 1, tzinfo=timezone.utc)  # far-back floor
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = prior.dict()
    events = [_gps_event(100, "2026-06-30 10:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config()
    )

    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    assert IndividualState.parse_obj(saved).coverage_start == datetime(2020, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_seed_pull_cursor_stamps_coverage_start(mocker, integration, mock_state_store):
    from app.actions.handlers import _seed_pull_cursor_at_end
    end = datetime(2026, 7, 1, tzinfo=timezone.utc)
    await _seed_pull_cursor_at_end(str(integration.id), "12345", _make_individual(), end)
    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    assert IndividualState.parse_obj(saved).coverage_start == end


@pytest.mark.asyncio
async def test_finalize_sets_coverage_start_to_backfill_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from app.actions.configurations import BackfillEventsForIndividualConfig
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 3, tzinfo=timezone.utc)
    events = [_gps_event(10, "2024-01-02 00:00:00.000")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator(events)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 1,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    assert IndividualState.parse_obj(saved).coverage_start == start


@pytest.mark.asyncio
async def test_backfill_reverse_finalize_carries_recent_windows_event_id_forward(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    """CRITICAL regression test: reverse backfill descends recent-window-first,
    so across a multi-window run, _finalize_backfill_individual's forward-merge
    into the pull cursor must carry the RECENT window's (highest) per-sensor
    event_id — not the OLDEST window's (lowest), which is the one processed
    LAST and would win under a naive overwrite.

    Uses a real-timestamp-derived event_id (via
    make_reverse_windowed_events_generator) rather than
    make_windowed_events_generator, whose ids increase with CALL order — the
    opposite of reverse-descent reality, where the first call is the most
    recent window.

    Before the _advance_watermarks cumulative-max fix, each window's call to
    state.update_sensor_state OVERWROTE the running per-sensor state, so by
    the time the descent reached the oldest (last-processed) window, `state`
    held THAT window's low event_id — which finalize then merged into the pull
    cursor, handing its accessory-settling re-read a too-low dedup floor and
    letting it re-emit already-sent seam events as duplicates. This test fails
    before the fix and passes after.
    """
    from app.actions.configurations import BackfillEventsForIndividualConfig
    ACCESSORY_SENSOR_ID = 7842954
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 11, tzinfo=timezone.utc)  # 10 days -> exactly two 5-day (default) windows
    gen, calls = make_reverse_windowed_events_generator(3, ACCESSORY_SENSOR_ID, overall_start=start)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 6,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_attempts", AsyncMock())

    individual = {**INDIVIDUAL_ROW, "sensor_type_ids": "accessory-measurements"}
    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=individual, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "completed"
    assert calls["count"] == 2  # exactly two windows: recent [end-5d, end), then older [start, end-5d)

    recent_window_start, _ = calls["windows"][0]
    older_window_start, _ = calls["windows"][1]
    assert recent_window_start > older_window_start  # sanity: window 0 really is the more recent one

    recent_ids = [int(e["event_id"]) for e in calls["window_events"][0]]
    older_ids = [int(e["event_id"]) for e in calls["window_events"][1]]
    assert max(recent_ids) > max(older_ids)  # sanity: the generator really gave recent events higher ids

    merged = IndividualState.parse_obj(
        mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    )
    merged_ss = merged.get_sensor_state(ACCESSORY_SENSOR_ID)
    assert merged_ss.highest_event_id == max(recent_ids)
    assert merged_ss.highest_event_id != max(older_ids)


@pytest.mark.asyncio
async def test_backfill_fills_behind_existing_coverage_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # An individual WITH a real cursor (coverage_start recorded) must be queued,
    # with end == coverage_start (not skipped).
    from app.actions.configurations import BackfillConfig
    cov = datetime(2026, 1, 1, tzinfo=timezone.utc)
    st = IndividualState(individual_id="111", study_id="12345")
    st.update_sensor_state(653, datetime(2026, 6, 1, tzinfo=timezone.utc), 500)
    st.coverage_start = cov
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = st.dict()
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    seeded = {}
    async def fake_seed(self, ids, *, total, range_repr): seeded["ids"] = list(ids)
    async def fake_put(self, iid, blob): seeded.setdefault("configs", {})[iid] = blob
    async def fake_next(self): return (seeded.get("ids") or []).pop(0) if seeded.get("ids") else None
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", fake_seed)
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", fake_put)
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", fake_next)
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=1))
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config",
                 AsyncMock(side_effect=lambda iid: seeded["configs"][iid]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 0, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration, action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["individuals"] == 1          # queued, not skipped
    cfg = BackfillEventsForIndividualConfig.parse_raw(seeded["configs"]["111"])
    assert cfg.end == cov                       # end == coverage_start


@pytest.mark.asyncio
async def test_backfill_legacy_seed_placeholder_full_backfill(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Legacy cursor: all sensors event_id == 0, no coverage_start -> treat its
    # timestamp as the floor (full backfill), do NOT skip.
    seed_ts = datetime(2026, 7, 1, tzinfo=timezone.utc)
    st = IndividualState(individual_id="111", study_id="12345")
    st.update_sensor_state(653, seed_ts, 0)     # event_id 0 => placeholder
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = st.dict()
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    seeded = {}
    async def fake_seed(self, ids, *, total, range_repr): seeded["ids"] = list(ids)
    async def fake_put(self, iid, blob): seeded.setdefault("configs", {})[iid] = blob
    async def fake_next(self): return (seeded.get("ids") or []).pop(0) if seeded.get("ids") else None
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", fake_seed)
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", fake_put)
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", fake_next)
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=1))
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config",
                 AsyncMock(side_effect=lambda iid: seeded["configs"][iid]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 0, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration, action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["individuals"] == 1
    cfg = BackfillEventsForIndividualConfig.parse_raw(seeded["configs"]["111"])
    assert cfg.end == seed_ts


@pytest.mark.asyncio
async def test_backfill_skips_legacy_real_cursor_unknown_floor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Legacy real coverage (event_id > 0) with no coverage_start -> skip with warning.
    st = IndividualState(individual_id="111", study_id="12345")
    st.update_sensor_state(653, datetime(2026, 6, 1, tzinfo=timezone.utc), 500)  # real events, no coverage_start
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = st.dict()
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration, action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["individuals"] == 0
    assert result["skipped_existing"] == 1
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_backfill_skips_individual_with_empty_range(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # An already-covered individual whose coverage_start is at or behind its
    # resolved start produces an empty [start, end) range. It must be neither
    # queued nor counted as skipped_existing (that counter is reserved for the
    # legacy real-cursor-without-floor case).
    resolved_start = datetime(2025, 1, 1, tzinfo=timezone.utc)  # INDIVIDUAL_ROW's timestamp_start
    st = IndividualState(individual_id="111", study_id="12345")
    st.update_sensor_state(653, datetime(2026, 6, 1, tzinfo=timezone.utc), 500)
    st.coverage_start = resolved_start
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = st.dict()
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration, action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["individuals"] == 0
    assert result["skipped_existing"] == 0
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_backfill_settling_warning_gated_by_real_coverage(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, caplog
):
    # The settling-margin warning should only fire when the cursor reflects
    # real prior coverage (highest_event_id > 0 on at least one sensor). A
    # freshly-seeded/legacy-placeholder cursor (all event_id == 0) always has
    # end_dt == latest, which would otherwise trip the warning spuriously.
    from app import settings

    async def run_backfill():
        mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
        mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
        mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
        mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
        mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
        return await action_backfill(
            integration=integration, action_config=BackfillConfig(study_id="12345", start="all"),
        )

    warning_text = "accessory rows near the boundary may duplicate"

    # Real cursor, span below the settling margin -> warning IS logged.
    latest = datetime(2026, 6, 1, tzinfo=timezone.utc)
    real_st = IndividualState(individual_id="111", study_id="12345")
    real_st.update_sensor_state(653, latest, 500)  # real events
    real_st.coverage_start = latest - timedelta(hours=settings.ACCESSORY_SETTLING_HOURS - 1)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = real_st.dict()
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])

    caplog.clear()
    with caplog.at_level("WARNING"):
        await run_backfill()
    assert any(warning_text in rec.message for rec in caplog.records)

    # Zero-span placeholder cursor (all sensors event_id == 0) -> warning is NOT logged.
    placeholder_st = IndividualState(individual_id="111", study_id="12345")
    placeholder_st.update_sensor_state(653, latest, 0)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = placeholder_st.dict()

    caplog.clear()
    with caplog.at_level("WARNING"):
        await run_backfill()
    assert not any(warning_text in rec.message for rec in caplog.records)


def test_display_name_precedence():
    from app.actions.handlers import _display_name
    # local_identifier wins when present
    assert _display_name(_make_individual()) == "tag-1"
    # empty local_identifier falls back to nick_name
    assert _display_name(_make_individual(local_identifier="")) == "Aquila"
    # empty local_identifier and nick_name fall back to ring_id
    assert _display_name(_make_individual(local_identifier="", nick_name="")) == "R1"


@pytest.mark.asyncio
async def test_backfill_cancelled_step_reraises_and_preserves_scan_from(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, caplog
):
    # A hard cancellation mid-send must propagate (CancelledError is BaseException,
    # not caught by the retry/backoff handlers) and must not have advanced the
    # persisted scan_from past what was durably completed. Needs an in-range
    # event (kept by the timestamp keep-filter) so send is actually reached.
    gen, _calls = make_windowed_events_generator(1)  # 1 in-range event/fetch, under the cap
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi",
                 AsyncMock(side_effect=asyncio.CancelledError()))

    with caplog.at_level("WARNING"):
        with pytest.raises(asyncio.CancelledError):
            await action_backfill_events_for_individual(
                integration=integration,
                action_config=BackfillEventsForIndividualConfig(
                    study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-x",
                    start=datetime(2024, 1, 1, tzinfo=timezone.utc),
                    end=datetime(2024, 1, 2, tzinfo=timezone.utc),
                ),
            )

    # The except-CancelledError block's warning fired (the one thing this
    # handler adds on the hard-cancellation path).
    assert any("hard-cancelled" in rec.message for rec in caplog.records)

    # The send was cancelled before the per-window persist, so no watermark blob
    # was written for this individual (scan_from never advanced).
    assert (str(integration.id), "backfill_watermark", "job-x.111") not in mock_state_store


@pytest.mark.asyncio
async def test_backfill_restart_clears_job_and_reseeds(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # With restart=True, an existing (wedged) job is cleared and re-seeded rather
    # than returning already_active.
    from app.actions.configurations import BackfillConfig
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    # Stateful exists/clear: the job exists until restart clears it. If restart
    # did NOT run, exists()==True would short-circuit to already_active.
    jobstate = {"exists": True, "cleared": False}
    async def fake_exists(self): return jobstate["exists"]
    async def fake_clear(self): jobstate["exists"] = False; jobstate["cleared"] = True
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", fake_exists)
    mocker.patch("app.actions.backfill_queue.BackfillJob.clear", fake_clear)
    seeded = {}
    configs = {}
    async def fake_seed(self, ids, *, total, range_repr): seeded["ids"] = list(ids)
    async def fake_next(self): return (seeded.get("ids") or []).pop(0) if seeded.get("ids") else None
    async def fake_put_config(self, individual_id, config_json): configs[individual_id] = config_json
    async def fake_get_config(self, individual_id): return configs.get(individual_id)
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", fake_seed)
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", fake_put_config)
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", fake_next)
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_in_flight", AsyncMock(return_value=1))
    mocker.patch("app.actions.backfill_queue.BackfillJob.get_individual_config", fake_get_config)
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 0, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    delete = mocker.patch("app.actions.handlers.state_manager.delete_state", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", restart=True),
    )

    assert jobstate["cleared"] is True
    assert result.get("already_active") is not True
    # Watermark for the candidate individual was cleared (job_id is deterministic).
    assert any(call.kwargs.get("source_id", "").endswith(".111")
               or (len(call.args) >= 3 and str(call.args[2]).endswith(".111"))
               for call in delete.call_args_list)


@pytest.mark.asyncio
async def test_backfill_default_still_bails_when_job_active(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # restart defaults False: an existing active job still returns already_active.
    from app.actions.configurations import BackfillConfig
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 0, "observations_sent": 0,
                                          "in_flight": 1, "pending_remaining": 0, "range": "r"}))
    clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result.get("already_active") is True
    assert not clear.called


@pytest.mark.asyncio
async def test_backfill_processes_recent_window_first(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Reverse: the FIRST window queried is the most recent one, [end - window, end).
    from app.actions.configurations import BackfillEventsForIndividualConfig
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    gen, calls = make_windowed_events_generator(1)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    for m in ("record_completion", "decr_in_flight", "reset_attempts"):
        mocker.patch(f"app.actions.backfill_queue.BackfillJob.{m}", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual={**INDIVIDUAL_ROW, "number_of_events": "60000"},
            job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "completed"
    first_lower, first_upper = calls["windows"][0]
    assert first_upper == end                      # started at the most recent edge
    assert first_lower > start                     # first window is a recent slice, not the whole range
    # windows strictly descend and tile down to start with no gap/overlap
    lowers = [w[0] for w in calls["windows"]]
    uppers = [w[1] for w in calls["windows"]]
    assert uppers[1:] == lowers[:-1]               # each window's upper == previous window's lower
    assert min(lowers) == start                     # reached start


@pytest.mark.asyncio
async def test_backfill_timestamp_ownership_no_dup_across_boundary(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # An event exactly at a window boundary, and the accessory 60-min pre-roll,
    # must each be emitted by exactly one window (no dup, no gap). We drive real
    # source-id collection through send and assert uniqueness.
    from app.actions.configurations import BackfillEventsForIndividualConfig
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 11, tzinfo=timezone.utc)

    # Generator returns the SAME fixed set every call (like the real client's
    # range-agnostic over-fetch): three events, one on a window boundary.
    boundary = datetime(2024, 1, 6, tzinfo=timezone.utc)
    fixed = [
        {"event_id": "1", "timestamp": "2024-01-03 12:00:00.000", "location_lat": "1.5",
         "location_long": "2.5", "individual_id": "111", "sensor_type_id": "653"},
        {"event_id": "2", "timestamp": boundary.strftime("%Y-%m-%d %H:%M:%S.000"), "location_lat": "1.5",
         "location_long": "2.5", "individual_id": "111", "sensor_type_id": "653"},
        {"event_id": "3", "timestamp": "2024-01-08 12:00:00.000", "location_lat": "1.5",
         "location_long": "2.5", "individual_id": "111", "sensor_type_id": "653"},
    ]
    async def gen(**kwargs):
        for e in fixed:
            yield e
    mock_movebank_client.get_individual_events_by_time = gen
    sent_ids = []
    async def capture(observations, **kwargs):
        sent_ids.extend(o["additional"]["event_id"] for o in observations)
        return []
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(side_effect=capture))
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 60)
    for m in ("record_completion", "decr_in_flight", "reset_attempts"):
        mocker.patch(f"app.actions.backfill_queue.BackfillJob.{m}", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual={**INDIVIDUAL_ROW, "number_of_events": "1000"},
            job_id="job-1", start=start, end=end,
        ),
    )

    # Each of the three in-range events emitted exactly once (boundary event not doubled).
    assert sorted(sent_ids) == ["1", "2", "3"]


@pytest.mark.asyncio
async def test_backfill_resumes_from_persisted_descending_cursor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A persisted scan_from (descending cursor) resumes the descent: the first
    # window queried is [scan_from - window, scan_from), not [end - window, end).
    from app.actions.configurations import BackfillEventsForIndividualConfig
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-1.111")] = {
        **st.dict(), "scan_from": "2024-06-01T00:00:00+00:00", "window_seconds": 86400.0,  # 1-day window
    }
    gen, calls = make_windowed_events_generator(0)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    for m in ("record_completion", "decr_in_flight", "reset_attempts"):
        mocker.patch(f"app.actions.backfill_queue.BackfillJob.{m}", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))

    await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
            start=datetime(2024, 1, 1, tzinfo=timezone.utc),
            end=datetime(2024, 12, 1, tzinfo=timezone.utc),
        ),
    )

    assert calls["windows"][0][1] == datetime(2024, 6, 1, tzinfo=timezone.utc)          # resumed at scan_from
    assert calls["windows"][0][0] == datetime(2024, 5, 31, tzinfo=timezone.utc)         # one 1-day window down


@pytest.mark.asyncio
async def test_backfill_abandon_lowers_coverage_start_to_reached_floor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # One window completes (cursor descends), then fetches fail and the
    # individual is abandoned; coverage_start must be LOWERED to the reached
    # floor (the descended cursor), not left at its original value.
    from app.actions.handlers import BACKFILL_MAX_ATTEMPTS
    from app.actions.configurations import BackfillEventsForIndividualConfig
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 6, 1, tzinfo=timezone.utc)
    # A 30-day window means the first window is [end - 30d, end) = [2024-05-02, 2024-06-01).
    st = IndividualState(individual_id="111", study_id="12345")
    mock_state_store[(str(integration.id), "backfill_watermark", "job-1.111")] = {
        **st.dict(), "window_seconds": 2592000.0,  # 30 days
    }
    # Pre-existing pull cursor with coverage_start at end (the backfill boundary).
    pull = IndividualState(individual_id="111", study_id="12345")
    pull.coverage_start = end
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = pull.dict()

    # Window 1 returns one in-range event (succeeds, cursor descends to 2024-05-02);
    # window 2's fetch raises -> abandon (incr_attempts mocked past the limit).
    fetches = {"n": 0}
    async def gen(**kwargs):
        fetches["n"] += 1
        if fetches["n"] == 1:
            mid = kwargs["timestamp_start"] + (kwargs["timestamp_end"] - kwargs["timestamp_start"]) / 2
            yield {"event_id": "1", "timestamp": mid.strftime("%Y-%m-%d %H:%M:%S.000"),
                   "location_lat": "1.5", "location_long": "2.5",
                   "individual_id": "111", "sensor_type_id": "653"}
        else:
            raise RuntimeError("movebank down")
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.backfill_queue.BackfillJob.incr_attempts",
                 AsyncMock(return_value=BACKFILL_MAX_ATTEMPTS + 1))  # over the limit -> abandon
    mocker.patch("app.actions.backfill_queue.BackfillJob.record_completion", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_done", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 1, "observations_sent": 0,
                                          "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "abandoned"
    saved = mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]
    merged = IndividualState.parse_obj(saved)
    # Lowered from end (2024-06-01) to the reached floor (2024-05-02).
    assert merged.coverage_start == datetime(2024, 5, 2, tzinfo=timezone.utc)
    # The recent window's event-id was merged FORWARD into the pull cursor so the
    # pull's accessory settling re-read dedups the seam (not just coverage_start).
    assert merged.sensor_states["653"].highest_event_id == 1


@pytest.mark.asyncio
async def test_merge_into_pull_cursor_skips_write_when_unchanged(mocker, integration):
    # The merge shares the pull cursor key with the scheduled pull, so it must
    # NOT set_state when nothing actually changes (a needless write is another
    # TOCTOU chance to clobber a concurrent pull advance).
    from app.actions.handlers import _merge_backfill_into_pull_cursor
    from app.actions.configurations import BackfillEventsForIndividualConfig
    end = datetime(2024, 6, 1, tzinfo=timezone.utc)
    existing = IndividualState(individual_id="111", study_id="12345")
    existing.coverage_start = end
    existing.update_sensor_state(653, end, 10)
    mocker.patch("app.actions.handlers.state_manager.get_state", AsyncMock(return_value=existing.dict()))
    set_state = mocker.patch("app.actions.handlers.state_manager.set_state", AsyncMock())

    # Backfill maxima are <= existing and the floor is not below existing coverage_start.
    bf = IndividualState(individual_id="111", study_id="12345")
    bf.update_sensor_state(653, end, 5)
    cfg = BackfillEventsForIndividualConfig(
        study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1",
        start=datetime(2024, 1, 1, tzinfo=timezone.utc), end=end,
    )
    await _merge_backfill_into_pull_cursor(
        str(integration.id), _make_individual(), cfg, bf,
        coverage_start=end, lower_only=True, create_if_missing=False,
    )
    assert not set_state.called  # nothing moved -> no write

    # A real advance (higher event-id) DOES write.
    bf.update_sensor_state(653, end, 99)
    await _merge_backfill_into_pull_cursor(
        str(integration.id), _make_individual(), cfg, bf,
        coverage_start=end, lower_only=True, create_if_missing=False,
    )
    assert set_state.called


@pytest.mark.asyncio
async def test_backfill_cancel_flags_active_job_and_stops_dispatch(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 5, "completed": 1, "observations_sent": 10,
                                         "in_flight": 2, "pending_remaining": 2, "range": "r"}))
    mock_cancel = mocker.patch("app.actions.backfill_queue.BackfillJob.cancel", AsyncMock())
    mock_clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())
    mock_seed = mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", cancel=True),
    )

    assert result["cancelled"] is True
    assert result["in_flight"] == 2
    assert result["pending_cleared"] == 2
    mock_cancel.assert_awaited_once()
    # In-flight steps observe the flag and drain/clear the job themselves.
    assert not mock_clear.called
    assert not mock_seed.called
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_backfill_cancel_idle_job_retires_it_with_a_tombstone(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # Nothing in flight -> no step will ever observe the flag and retire the
    # job, so cancel retires it here. Still a TTL'd tombstone rather than an
    # outright delete: a duplicate delivery of an already-finalized step can
    # arrive after in_flight hit 0 and must not restart the cascade.
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 5, "completed": 2, "observations_sent": 10,
                                         "in_flight": 0, "pending_remaining": 3, "range": "r"}))
    mock_cancel = mocker.patch("app.actions.backfill_queue.BackfillJob.cancel", AsyncMock())
    mock_retire = mocker.patch("app.actions.backfill_queue.BackfillJob.retire_cancelled", AsyncMock())
    mock_clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", cancel=True),
    )

    assert result["cancelled"] is True
    mock_cancel.assert_awaited_once()
    mock_retire.assert_awaited_once()
    assert not mock_clear.called       # the flag must survive, so never a bare delete
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_backfill_cancel_without_active_job_reports_inactive(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mock_cancel = mocker.patch("app.actions.backfill_queue.BackfillJob.cancel", AsyncMock())
    mock_clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())
    mock_seed = mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", cancel=True),
    )

    assert result["cancelled"] is False
    assert not mock_cancel.called
    assert not mock_clear.called
    assert not mock_seed.called
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_backfill_individual_cancelled_job_stops_and_keeps_partial_coverage(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 10, tzinfo=timezone.utc)
    iid = str(integration.id)
    # The reverse descent reached 2024-01-04: [01-04 .. 01-10) already sent.
    mock_state_store[(iid, "backfill_watermark", "job-1.111")] = {
        "individual_id": "111", "study_id": "12345", "local_identifier": "tag-1",
        "sensor_states": {"653": {"latest_timestamp": "2024-01-09T00:00:00+00:00", "highest_event_id": 50}},
        "scan_from": "2024-01-04T00:00:00+00:00",
    }
    # Existing pull cursor: coverage floor still at the job's end boundary.
    mock_state_store[(iid, "pull_events_for_individual", "111")] = {
        "individual_id": "111", "study_id": "12345",
        "sensor_states": {"653": {"latest_timestamp": "2024-01-08T00:00:00+00:00", "highest_event_id": 40}},
        "coverage_start": "2024-01-10T00:00:00+00:00",
    }
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_cancelled", AsyncMock(return_value=True))
    mock_decr = mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=1))
    mock_clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    fetch = AsyncMock()
    mock_movebank_client.get_individual_events_by_time = fetch

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "cancelled"
    mock_decr.assert_awaited_once()
    assert not fetch.called                # no Movebank traffic
    assert not mock_trigger.called         # no re-trigger, no dispatch-next
    assert not mock_clear.called           # not the last in-flight unit
    cursor = IndividualState.parse_obj(mock_state_store[(iid, "pull_events_for_individual", "111")])
    # Coverage floor lowered to the reached descent position, not to `start`.
    assert cursor.coverage_start == datetime(2024, 1, 4, tzinfo=timezone.utc)
    # Sent windows' maxima carried forward so the pull's settling re-read dedups the seam.
    assert cursor.get_sensor_state(653).highest_event_id == 50
    # Watermark kept so a re-run of the same job resumes this individual.
    assert (iid, "backfill_watermark", "job-1.111") in mock_state_store


@pytest.mark.asyncio
async def test_backfill_individual_cancel_retires_job_when_last_in_flight(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 10, tzinfo=timezone.utc)
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_cancelled", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.decr_in_flight", AsyncMock(return_value=0))
    mock_retire = mocker.patch("app.actions.backfill_queue.BackfillJob.retire_cancelled", AsyncMock())
    mock_clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill_events_for_individual(
        integration=integration,
        action_config=BackfillEventsForIndividualConfig(
            study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
        ),
    )

    assert result["status"] == "cancelled"
    # The last in-flight unit drops the working state but KEEPS the cancelled
    # flag, so a late duplicate delivery still short-circuits.
    mock_retire.assert_awaited_once()
    assert not mock_clear.called
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_backfill_cancel_job_id_stable_across_study_membership_drift(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # Seed a whole-study job while the study has 2 individuals.
    rows = [{**INDIVIDUAL_ROW, "id": "1"}, {**INDIVIDUAL_ROW, "id": "2"}]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    started = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    # Study membership changed since the job started. Cancel must hash to the
    # SAME job from the user-supplied parameters alone — it must not depend on
    # a live Movebank fetch (which could also be down mid-incident).
    mock_movebank_client.get_individuals_by_study = AsyncMock(
        side_effect=AssertionError("cancel must not fetch study individuals")
    )
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 2, "completed": 0, "observations_sent": 0,
                                         "in_flight": 1, "pending_remaining": 1, "range": "r"}))
    mock_cancel = mocker.patch("app.actions.backfill_queue.BackfillJob.cancel", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", cancel=True),
    )

    assert result["cancelled"] is True
    assert result["job_id"] == started["job_id"]
    mock_cancel.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_delivery_after_cancelled_job_drains_still_stops(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store,
        fake_backfill_redis,
):
    # PubSub is at-least-once and main.py always acks, so a duplicate delivery
    # of an already-processed step can arrive after the cancelled job drained.
    # It must NOT resume the backfill (the watermark is deliberately kept so an
    # intentional re-run can resume, which is exactly what makes this dangerous).
    from app.actions.backfill_queue import BackfillJob
    mocker.patch("app.actions.backfill_queue._client", return_value=fake_backfill_redis)
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 10, tzinfo=timezone.utc)
    iid = str(integration.id)
    mock_state_store[(iid, "backfill_watermark", "job-1.111")] = {
        "individual_id": "111", "study_id": "12345", "local_identifier": "tag-1",
        "sensor_states": {"653": {"latest_timestamp": "2024-01-09T00:00:00+00:00", "highest_event_id": 50}},
        "scan_from": "2024-01-04T00:00:00+00:00",
    }
    job = BackfillJob(iid, "job-1")
    await job.seed(["111"], total=1, range_repr="r")
    await job.incr_in_flight()
    await job.cancel()

    fetch = AsyncMock()
    mock_movebank_client.get_individual_events_by_time = fetch
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())
    cfg = BackfillEventsForIndividualConfig(
        study_id="12345", individual=INDIVIDUAL_ROW, job_id="job-1", start=start, end=end,
    )

    first = await action_backfill_events_for_individual(integration=integration, action_config=cfg)
    assert first["status"] == "cancelled"

    # Duplicate delivery of the SAME message, after the job has fully drained.
    second = await action_backfill_events_for_individual(integration=integration, action_config=cfg)

    assert second["status"] == "cancelled"
    assert not fetch.called          # no Movebank traffic
    assert not mock_send.called      # no observations resent
    assert not mock_trigger.called   # no cascade restarted


@pytest.mark.asyncio
async def test_backfill_refuses_to_reseed_while_cancelled_job_is_draining(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # Re-running the same backfill while in-flight steps are still unwinding
    # would double-dispatch those individuals. Refuse until they've drained.
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_cancelled", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 2, "completed": 0, "observations_sent": 0,
                                         "in_flight": 2, "pending_remaining": 0, "range": "r"}))
    mock_seed = mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mock_clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())
    mock_trigger = mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    assert result["cancelled_draining"] is True
    assert result["in_flight"] == 2
    assert not mock_seed.called
    assert not mock_clear.called
    assert not mock_trigger.called


@pytest.mark.asyncio
async def test_backfill_reseeds_fresh_after_cancelled_job_fully_drained(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # Tombstone left by a fully-drained cancelled job must not block an
    # intentional re-run: clear it and seed fresh (watermarks make it resume).
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_cancelled", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 0, "completed": 0, "observations_sent": 0,
                                         "in_flight": 0, "pending_remaining": 0, "range": "r"}))
    mock_clear = mocker.patch("app.actions.backfill_queue.BackfillJob.clear", AsyncMock())
    mock_seed = mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    result = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all"),
    )

    mock_clear.assert_awaited_once()          # tombstone dropped
    mock_seed.assert_awaited_once()            # fresh seed, not already_active
    assert result.get("already_active") is None
    assert result["individuals"] == 1


@pytest.mark.asyncio
async def test_backfill_cancel_targets_job_despite_duplicate_individual_ids(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    # A pasted list with a duplicate executes for the same effective individuals,
    # so it must hash to the same job — otherwise a cancel typed without the
    # duplicate reports "no active job" while the job keeps running.
    rows = [{**INDIVIDUAL_ROW, "id": "111"}, {**INDIVIDUAL_ROW, "id": "222"}]
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=rows)
    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=False))
    mocker.patch("app.actions.backfill_queue.BackfillJob.seed", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.put_individual_config", AsyncMock())
    mocker.patch("app.actions.backfill_queue.BackfillJob.next_individual", AsyncMock(return_value=None))
    mocker.patch("app.actions.handlers.trigger_action", AsyncMock())

    started = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", individual_ids=["111", "111"]),
    )

    mocker.patch("app.actions.backfill_queue.BackfillJob.exists", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.is_cancelled", AsyncMock(return_value=False))
    mocker.patch("app.actions.backfill_queue.BackfillJob.snapshot",
                 AsyncMock(return_value={"total": 1, "completed": 0, "observations_sent": 0,
                                         "in_flight": 1, "pending_remaining": 0, "range": "r"}))
    mocker.patch("app.actions.backfill_queue.BackfillJob.cancel", AsyncMock())

    cancelled = await action_backfill(
        integration=integration,
        action_config=BackfillConfig(study_id="12345", start="all", individual_ids=["111"], cancel=True),
    )

    assert cancelled["cancelled"] is True
    assert cancelled["job_id"] == started["job_id"]


@pytest.mark.asyncio
async def test_auth_logs_carry_no_credentials_or_token(mock_movebank_client, caplog):
    """The runner's ephemeral path lets the portal test credentials for an
    integration that was never saved, so anything the handler logs is the only
    place those credentials would ever persist. Neither the password (in the
    action config, and in the integration's configurations) nor the API token
    Movebank returns may reach the logs; identifiers are enough."""
    import logging
    from types import SimpleNamespace
    from uuid import uuid4

    password, token = "s3cret-pw-9f8e7d", "tok-6c5b4a3-SECRET"
    integration = SimpleNamespace(
        id=uuid4(), name="Draft Movebank", base_url="https://www.movebank.org",
        configurations=[{"action": "auth", "data": {"username": "user", "password": password}}],
    )
    mock_movebank_client.get_token = AsyncMock(return_value={"api-token": token})

    with caplog.at_level(logging.DEBUG, logger="app.actions.handlers"):
        result = await action_auth(integration, AuthenticateConfig(username="user", password=password))

    assert result == {"valid_credentials": True}
    assert caplog.text, "the handler still logs the attempt"
    assert password not in caplog.text
    assert token not in caplog.text
    assert str(integration.id) in caplog.text



@pytest.mark.asyncio
async def test_pull_events_resumes_an_empty_stretch_across_runs(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    key = (str(integration.id), "pull_events_for_individual", "111")
    cursor_ts = datetime.now(tz=timezone.utc) - timedelta(days=15)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 500)
    mock_state_store[key] = state.dict()
    gen, calls = make_sized_events_generator([0])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    # Run 1 has time for one empty 5-day window only.
    clock = iter([0, 0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))
    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    saved = IndividualState.parse_obj(mock_state_store[key])
    assert saved.scan_from == cursor_ts + timedelta(days=5)
    assert saved.get_sensor_state(653).latest_timestamp == cursor_ts  # event cursor untouched
    # The present was not reached yet, and no window had events.
    assert mock_schedule.record_outcome.await_args.kwargs["outcome"] == "time_budget"
    assert mock_schedule.record_outcome.await_args.kwargs["clear_waiting"] is False

    # Run 2 has time to spare: it starts after the stretch run 1 scanned and reaches the present.
    mocker.patch("app.actions.handlers.time.monotonic", return_value=0)
    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    # The resumed run's first GPS query re-reads the settling margin behind the
    # cursor; later windows in that run clamp to the resume point.
    assert calls["windows"][1][0] == cursor_ts - timedelta(hours=72)
    assert len(calls["windows"]) > 2
    assert all(w[0] >= cursor_ts + timedelta(days=5) for w in calls["windows"][2:])
    assert IndividualState.parse_obj(mock_state_store[key]).scan_from is None
    assert mock_schedule.record_outcome.await_args.kwargs["outcome"] == "nothing_new"
    assert mock_schedule.record_outcome.await_count == 2


@pytest.mark.asyncio
async def test_pull_events_overflow_on_fresh_individual_keeps_its_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    key = (str(integration.id), "pull_events_for_individual", "111")
    gen, calls = make_sized_events_generator([3000, 0])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    # Run 1: the first window overflows, then time runs out before the retry.
    clock = iter([0, 0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))
    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    first_start = calls["windows"][0][0]
    saved = IndividualState.parse_obj(mock_state_store[key])
    assert saved.coverage_start == first_start
    assert saved.get_sensor_state(653).latest_timestamp == first_start
    assert saved.get_sensor_state(653).highest_event_id == 0

    # Run 2 starts from the same point, not from a later "now - lookback".
    mocker.patch("app.actions.handlers.time.monotonic", return_value=0)
    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
    assert calls["windows"][1][0] == first_start


@pytest.mark.asyncio
async def test_pull_events_resumed_run_still_fetches_late_accessory_records(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    key = (str(integration.id), "pull_events_for_individual", "111")
    accessory = 7842954
    cursor_ts = datetime.now(tz=timezone.utc) - timedelta(days=15)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(accessory, cursor_ts, 500)
    mock_state_store[key] = state.dict()

    def accessory_event(event_id, ts):
        return {**_gps_event(event_id, ts.strftime("%Y-%m-%d %H:%M:%S.000")), "sensor_type_id": str(accessory)}

    records = []  # what Movebank holds; the generator filters like the real API

    async def _gen(**kwargs):
        for e in records:
            ts = datetime.strptime(e["timestamp"], "%Y-%m-%d %H:%M:%S.000").replace(tzinfo=timezone.utc)
            if (kwargs["timestamp_start"] <= ts <= kwargs["timestamp_end"]
                    and int(e["event_id"]) >= kwargs["minimum_event_id"]):
                yield e
    mock_movebank_client.get_individual_events_by_time = _gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    accessory_individual = {"sensor_type_ids": "accessory-measurements"}

    # Run 1 scans one empty window, then runs out of time.
    clock = iter([0, 0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))
    await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(individual_overrides=accessory_individual)
    )
    assert IndividualState.parse_obj(mock_state_store[key]).scan_from == cursor_ts + timedelta(days=5)

    # Before run 2, a late record arrives just below the cursor, plus a newer one past the resume point.
    late = accessory_event(900, cursor_ts - timedelta(hours=1))
    newer = accessory_event(901, cursor_ts + timedelta(days=6))
    records.extend([late, newer])
    mocker.patch("app.actions.handlers.time.monotonic", return_value=0)
    await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(individual_overrides=accessory_individual)
    )

    sent_count = sum(len(call.kwargs["observations"]) for call in mock_send.await_args_list)
    assert sent_count == 2  # the late record was fetched along with the newer one


@pytest.mark.asyncio
async def test_pull_events_keeps_scan_progress_when_slot_runs_out(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from contextlib import asynccontextmanager
    from app.services.movebank_connections import NoConnectionSlot
    key = (str(integration.id), "pull_events_for_individual", "111")
    cursor_ts = datetime.now(tz=timezone.utc) - timedelta(days=15)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 500)
    mock_state_store[key] = state.dict()
    gen, calls = make_sized_events_generator([0])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    slots = {"count": 0}

    @asynccontextmanager
    async def slot_once(username, **kwargs):
        slots["count"] += 1
        if slots["count"] > 1:
            raise NoConnectionSlot("full")
        yield
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", slot_once)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["skipped"] == "no_connection_slot"
    assert IndividualState.parse_obj(mock_state_store[key]).scan_from == cursor_ts + timedelta(days=5)


@pytest.mark.asyncio
async def test_pull_events_shrinks_window_when_time_runs_out_between_sensors(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    key = (str(integration.id), "pull_events_for_individual", "111")
    gen, calls = make_sized_events_generator([100])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    config = _sub_action_config(
        maximum_lookback_hours=360,
        individual_overrides={"sensor_type_ids": "gps,accessory-measurements"},
    )

    # Run 1: the first sensor's fetch uses up the budget, so the window is dropped.
    clock = iter([0, 0, 0])
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: next(clock, 10_000))
    await action_pull_events_for_individual(integration=integration, action_config=config)

    assert mock_send.await_count == 0
    first_start, first_end = calls["windows"][0]
    saved = IndividualState.parse_obj(mock_state_store[key])
    assert saved.window_seconds == timedelta(days=5).total_seconds() / 2

    # Run 2 retries the same start with the smaller window, and makes progress.
    mocker.patch("app.actions.handlers.time.monotonic", return_value=0)
    await action_pull_events_for_individual(integration=integration, action_config=config)

    retry_start, retry_end = calls["windows"][1]
    assert retry_start == first_start
    assert retry_end - retry_start == timedelta(days=2.5)
    assert mock_send.await_count > 0


@pytest.mark.asyncio
@pytest.mark.parametrize("slot_wait, halved", [(30, False), (0, True)])
async def test_pull_does_not_count_the_slot_wait_as_slow_fetching(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, slot_wait, halved
):
    # A window is halved when fetching it took 135 s or more of the 270 s budget.
    # The second window here is interrupted 140 s after it started. When 30 s of
    # that was spent waiting for a connection slot, Movebank was not slow and
    # the window keeps its size.
    from contextlib import asynccontextmanager
    key = (str(integration.id), "pull_events_for_individual", "111")
    gen, _calls = make_sized_events_generator([100])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    now, entries = [0.0], []
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: now[0])

    @asynccontextmanager
    async def _slot(username, *, budget, ceiling):
        entries.append(now[0])
        if now[0] < 130:
            now[0] += 65  # the first window's queries: quick
        elif now[0] < 270:
            budget.spend(slot_wait)
            now[0] += 140  # waiting for the slot, then the query
        yield
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _slot)

    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(
            maximum_lookback_hours=360,
            individual_overrides={"sensor_type_ids": "gps,accessory-measurements"}))

    assert result["observations_sent"] > 0  # the first window went out
    assert now[0] >= 270, entries  # and the second ran into the time budget
    saved = IndividualState.parse_obj(mock_state_store[key])
    if halved:
        assert saved.window_seconds == timedelta(days=5).total_seconds() / 2
    else:
        assert saved.window_seconds is None


@pytest.mark.asyncio
async def test_pull_observations_passes_the_subject_type_to_each_individual(
        mocker, integration, mock_auth_config, mock_movebank_client
):
    mock_movebank_client.get_individuals_by_study = AsyncMock(return_value=[INDIVIDUAL_ROW])
    mock_trigger = mocker.patch("app.actions.handlers.trigger_actions", AsyncMock())

    await action_pull_observations(
        integration=integration,
        action_config=PullObservationsConfig(study_id="12345", subject_type="elephant"),
    )

    assert mock_trigger.await_args.kwargs["configs"][0].subject_type == "elephant"


@pytest.mark.asyncio
async def test_pull_events_sends_the_configured_subject_type(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")]
    )
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(subject_type="elephant")
    )

    sent = [obs for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert [obs["subject_type"] for obs in sent] == ["elephant"]


def test_type_description_defaults_to_the_portal_text():
    from app import settings

    assert settings.INTEGRATION_TYPE_DESCRIPTION == "Two-way exchange of animal tracking data with Movebank studies."


# ---------------------------------------------------------------- re-read

def test_reread_action_is_registered_and_not_owned_elsewhere():
    from app.actions.configurations import RereadIndividualsConfig
    from app.actions.core import discover_actions
    from app.actions.handlers import action_reread_individuals
    actions = discover_actions("app.actions.handlers", "action_")
    assert "reread_individuals" in actions
    assert actions["reread_individuals"][1] is RereadIndividualsConfig
    assert actions["reread_individuals"][0] is action_reread_individuals


def _reread_config(individual_ids=("1",), start="2026-12-01"):
    from app.actions.configurations import RereadIndividualsConfig
    return RereadIndividualsConfig(study_id="12345", individual_ids=list(individual_ids), start=start)


def _pull_observations_configuration(study_id):
    from types import SimpleNamespace
    return SimpleNamespace(action=SimpleNamespace(value="pull_observations"), data={"study_id": study_id})


@pytest.fixture
def reread_listing(mock_movebank_client, integration):
    integration.configurations = [_pull_observations_configuration("12345")]
    mock_movebank_client.get_individuals_by_study = AsyncMock(
        return_value=[{**INDIVIDUAL_ROW, "id": "1"}, {**INDIVIDUAL_ROW, "id": "2"}])
    return mock_movebank_client


def _reread_key(integration, individual_id):
    return (str(integration.id), "reread_request", individual_id)


@pytest.mark.asyncio
async def test_reread_queues_request_and_forces_due(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    result = await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert result == {"queued": ["1"], "unchanged": [], "unknown_individual_ids": []}
    assert mock_state_store[_reread_key(integration, "1")] == {"from": "2026-12-01T00:00:00+00:00", "start": "2026-12-01T00:00:00+00:00"}
    mock_schedule.force_due.assert_awaited_once_with(str(integration.id), ["1"])
    assert not reread_listing.get_individual_events_by_time.called


@pytest.mark.asyncio
async def test_reread_lists_the_study_under_a_listing_slot(
        integration, mock_auth_config, reread_listing, mock_state_store, mocker
):
    from contextlib import asynccontextmanager
    from app.actions.handlers import action_reread_individuals
    calls = []

    @asynccontextmanager
    async def _slot(username, **kwargs):
        calls.append(kwargs)
        yield
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _slot)

    await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert calls == [{"wait_seconds": 45}]
    reread_listing.get_individuals_by_study.assert_awaited_once_with(study_id="12345")


@pytest.mark.asyncio
async def test_reread_ignores_unknown_individual(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    result = await action_reread_individuals(
        integration=integration, action_config=_reread_config(individual_ids=["1", "999"]))

    assert result == {"queued": ["1"], "unchanged": [], "unknown_individual_ids": ["999"]}
    assert _reread_key(integration, "999") not in mock_state_store
    mock_schedule.force_due.assert_awaited_once_with(str(integration.id), ["1"])


@pytest.mark.asyncio
@pytest.mark.parametrize("start", ["2999-01-01", "not-a-date"])
async def test_reread_rejects_future_start(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule, start
):
    from app.actions.handlers import action_reread_individuals
    with pytest.raises(ValueError, match="start"):
        await action_reread_individuals(integration=integration, action_config=_reread_config(start=start))

    assert mock_state_store == {}
    assert not mock_schedule.force_due.called
    assert not reread_listing.get_individuals_by_study.called


@pytest.mark.asyncio
async def test_reread_keeps_earlier_existing_request(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    mock_state_store[_reread_key(integration, "1")] = {"from": "2026-11-15T00:00:00+00:00"}

    result = await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert result == {"queued": [], "unchanged": ["1"], "unknown_individual_ids": []}
    assert mock_state_store[_reread_key(integration, "1")] == {"from": "2026-11-15T00:00:00+00:00"}
    # Forced again, and strictly: if forcing failed when the request was first
    # queued, running the action again repairs it, and a Redis failure is raised.
    mock_schedule.force_due.assert_awaited_once_with(str(integration.id), ["1"], raise_errors=True)


@pytest.mark.asyncio
async def test_reread_replaces_later_existing_request(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    mock_state_store[_reread_key(integration, "1")] = {"from": "2026-12-05T00:00:00+00:00"}

    result = await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert result == {"queued": ["1"], "unchanged": [], "unknown_individual_ids": []}
    assert mock_state_store[_reread_key(integration, "1")] == {"from": "2026-12-01T00:00:00+00:00", "start": "2026-12-01T00:00:00+00:00"}
    mock_schedule.force_due.assert_awaited_once_with(str(integration.id), ["1"])


REREAD_CURSOR_TS = datetime(2026, 12, 14, 15, tzinfo=timezone.utc)


def _seed_reread(mock_state_store, integration, reread_from="2026-12-01T00:00:00+00:00"):
    """A pending re-read for bird 111 and a GPS cursor at REREAD_CURSOR_TS."""
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, REREAD_CURSOR_TS, 500)
    cursor = json.loads(state.json())
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = cursor
    mock_state_store[(str(integration.id), "reread_request", "111")] = {"from": reread_from}
    return cursor


def _ranged_events_generator(events):
    """Yields the given events whose timestamp falls in the requested range,
    and records each call's kwargs."""
    calls = []

    async def _gen(**kwargs):
        calls.append(kwargs)
        for event in events:
            ts = datetime.fromisoformat(event["timestamp"]).replace(tzinfo=timezone.utc)
            if kwargs["timestamp_start"] <= ts < kwargs["timestamp_end"]:
                yield event
    return _gen, calls


@pytest.mark.asyncio
async def test_pull_runs_pending_reread_instead_of_normal_pull(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    cursor = _seed_reread(mock_state_store, integration)
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-03 10:00:00"), _gps_event(301, "2026-12-10 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "done", "observations_sent": 2}
    assert calls[0]["timestamp_start"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert all(c["minimum_event_id"] == 1 for c in calls)
    assert all(c["timestamp_end"] <= REREAD_CURSOR_TS for c in calls)
    assert calls[-1]["timestamp_end"] == REREAD_CURSOR_TS
    sent = [obs for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert len(sent) == 2
    # The cursor state is never written; the request is gone and the bird un-forced.
    assert mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] == cursor
    assert not any(c.args[1] == "pull_events_for_individual"
                   for c in mock_state_store_set_calls(mocker))
    assert (str(integration.id), "reread_request", "111") not in mock_state_store
    mock_schedule.clear_forced.assert_awaited_once_with(str(integration.id), "111")
    # Due now, not a successful pull: the regular pull has not run since the re-read began.
    assert _recorded(mock_schedule) == ("reread_in_progress", True, None)


def mock_state_store_set_calls(mocker):
    from app.actions import handlers
    return handlers.state_manager.set_state.await_args_list


@pytest.mark.asyncio
async def test_reread_saves_progress_when_record_cap_is_hit(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mocker.patch("app.actions.handlers.MAXIMUM_RECORDS_PER_INDIVIDUAL", 1)
    _seed_reread(mock_state_store, integration)
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-03 10:00:00"), _gps_event(301, "2026-12-10 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "in_progress", "observations_sent": 1}
    assert len(calls) == 1
    # One 5-day window was read; the next run resumes after it.
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {
        "from": "2026-12-06T00:00:00+00:00"}
    assert not mock_schedule.clear_forced.called
    assert _recorded(mock_schedule) == ("reread_in_progress", True, None)


@pytest.mark.asyncio
async def test_reread_overrides_not_due_guard(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_schedule import BirdSchedule
    mock_schedule.read_bird.return_value = (BirdSchedule(due_at=time.time() + 3600, events_seen=120), True)
    _seed_reread(mock_state_store, integration)
    gen, calls = _ranged_events_generator([_gps_event(300, "2026-12-03 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120))

    assert result == {"reread": "done", "observations_sent": 1}


@pytest.mark.asyncio
async def test_reread_keeps_request_when_no_slot(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_connections import NoConnectionSlot

    def _raise(*a, **k):
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)
    _seed_reread(mock_state_store, integration)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["skipped"] == "no_connection_slot"
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {
        "from": "2026-12-01T00:00:00+00:00"}
    assert not mock_schedule.clear_forced.called
    assert _recorded(mock_schedule) == ("no_slot", False, None)


@pytest.mark.asyncio
async def test_reread_rate_limited_keeps_progress(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from movebank_client.errors import MBRateLimitError
    _seed_reread(mock_state_store, integration)
    count = {"n": 0}

    async def _gen(**kwargs):
        count["n"] += 1
        if count["n"] > 1:
            raise MBRateLimitError("Rate limit retries exhausted")
        yield _gps_event(300, "2026-12-03 10:00:00")
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["skipped"] == "rate_limited"
    assert result["observations_sent"] == 1
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {
        "from": "2026-12-06T00:00:00+00:00"}
    assert _recorded(mock_schedule) == ("rate_limited", False, None)


@pytest.mark.asyncio
async def test_reread_error_records_error_and_keeps_request(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    _seed_reread(mock_state_store, integration)
    gen, _ = _ranged_events_generator([_gps_event(300, "2026-12-03 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(side_effect=RuntimeError("boom")))

    with pytest.raises(RuntimeError, match="boom"):
        await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {
        "from": "2026-12-01T00:00:00+00:00"}
    assert _recorded(mock_schedule) == ("error", False, None)


@pytest.mark.asyncio
async def test_reread_halves_an_overfull_window_before_sending(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_PULL_WINDOW", 1)
    cursor = _seed_reread(mock_state_store, integration)
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-01 10:00:00"), _gps_event(301, "2026-12-04 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "done", "observations_sent": 2}
    # 5 days held both events: dropped, retried at 2.5 days.
    assert calls[0]["timestamp_end"] - calls[0]["timestamp_start"] == timedelta(days=5)
    assert calls[1]["timestamp_end"] - calls[1]["timestamp_start"] == timedelta(days=2.5)
    assert sum(len(c.kwargs["observations"]) for c in mock_send.await_args_list) == 2
    assert mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] == cursor


@pytest.mark.asyncio
async def test_reread_with_nothing_left_continues_with_the_normal_pull(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    _seed_reread(mock_state_store, integration, reread_from="2026-12-15T00:00:00+00:00")
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert "reread" not in result
    assert (str(integration.id), "reread_request", "111") not in mock_state_store
    mock_schedule.clear_forced.assert_awaited_once_with(str(integration.id), "111")
    assert _recorded(mock_schedule)[0] == "nothing_new"


@pytest.mark.asyncio
async def test_reread_without_a_cursor_reads_up_to_now(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    reread_from = datetime.now(tz=timezone.utc) - timedelta(days=2)
    mock_state_store[(str(integration.id), "reread_request", "111")] = {"from": reread_from.isoformat()}
    gen, calls = _ranged_events_generator([])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    before = datetime.now(tz=timezone.utc)
    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "done", "observations_sent": 0}
    assert len(calls) == 1
    assert calls[0]["timestamp_end"] >= before
    # The pull that follows carries on from the re-read, not from its lookback
    # before now: one settling margin before the stop, but not before the start.
    state = IndividualState.parse_obj(mock_state_store[(str(integration.id), "pull_events_for_individual", "111")])
    assert state.get_sensor_state(653).latest_timestamp == calls[0]["timestamp_start"]
    assert state.get_sensor_state(653).highest_event_id == 0


# ------------------------------------------------- final-review fixes (A1-A4, B3, C1, C2, C4)

def _movebank_records(records):
    """Stands in for Movebank: yields the stored events whose timestamp is in the
    queried range and whose id passes the client's own `>= minimum_event_id`
    filter, recording each call's kwargs."""
    calls = []

    async def _gen(**kwargs):
        calls.append(kwargs)
        for e in records:
            try:
                ts = datetime.strptime(e["timestamp"], "%Y-%m-%d %H:%M:%S.000").replace(tzinfo=timezone.utc)
            except ValueError:
                ts = None
            in_range = ts is None or kwargs["timestamp_start"] <= ts <= kwargs["timestamp_end"]
            if in_range and int(e["event_id"]) >= kwargs["minimum_event_id"]:
                yield e
    return _gen, calls


def _fmt(ts):
    return ts.strftime("%Y-%m-%d %H:%M:%S.000")


def _seed_gps_cursor(mock_state_store, integration, cursor_ts, highest_event_id):
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, highest_event_id)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()



def _sent_count(mock_send):
    return sum(len(call.kwargs["observations"]) for call in mock_send.await_args_list)


def test_keep_pulled_event_rule():
    from app.actions.handlers import _keep_pulled_event
    cursor = datetime(2026, 12, 8, 14, tzinfo=timezone.utc)
    newer = _fmt(cursor + timedelta(seconds=1))
    older = _fmt(cursor - timedelta(hours=1))
    # Newer than the timestamp cursor: always kept, whatever its id.
    assert _keep_pulled_event(_gps_event(1, newer), cursor, 501)
    # At or before the cursor: the event-id filter applies.
    assert _keep_pulled_event(_gps_event(900, older), cursor, 501)
    assert not _keep_pulled_event(_gps_event(450, older), cursor, 501)
    assert not _keep_pulled_event(_gps_event(500, _fmt(cursor)), cursor, 501)
    assert _keep_pulled_event(_gps_event(501, _fmt(cursor)), cursor, 501)
    # Unparseable timestamp: the event-id filter applies.
    assert not _keep_pulled_event(_gps_event(450, "garbage"), cursor, 501)
    assert _keep_pulled_event(_gps_event(501, "garbage"), cursor, 501)


@pytest.mark.asyncio
async def test_pull_sends_newer_fixes_with_lower_ids_after_a_late_fix(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Window N sends a late fix (old timestamp, high id); window N+1 holds fixes
    # with newer timestamps but lower ids. They must still be sent.
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=10)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 500)
    late = _gps_event(900, _fmt(cursor_ts - timedelta(hours=1)))
    newer = [_gps_event(800, _fmt(cursor_ts + timedelta(days=6))),
             _gps_event(801, _fmt(cursor_ts + timedelta(days=7)))]
    gen, calls = _movebank_records([late, *newer])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 3
    assert all(c["minimum_event_id"] == 0 for c in calls)  # the handler filters, not the client
    saved = IndividualState.parse_obj(mock_state_store[(str(integration.id), "pull_events_for_individual", "111")])
    assert saved.get_sensor_state(653).latest_timestamp == cursor_ts + timedelta(days=7)
    assert saved.get_sensor_state(653).highest_event_id == 900


@pytest.mark.asyncio
async def test_pull_margin_reread_still_drops_already_sent_events(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=2)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 500)
    already_sent = _gps_event(450, _fmt(cursor_ts - timedelta(hours=2)))
    at_cursor = _gps_event(500, _fmt(cursor_ts))  # exactly at the cursor, id below it
    late = _gps_event(900, _fmt(cursor_ts - timedelta(hours=1)))
    gen, _ = _movebank_records([already_sent, at_cursor, late])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 1
    sent = [obs for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert [obs["recorded_at"] for obs in sent] == [(cursor_ts - timedelta(hours=1)).isoformat()]


@pytest.mark.asyncio
async def test_pull_overflowing_first_window_keeps_the_gps_margin_for_the_retry(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_PULL_WINDOW", 3)
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=10)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 500)
    late = _gps_event(900, _fmt(cursor_ts - timedelta(hours=1)))
    newer = [_gps_event(501, _fmt(cursor_ts + timedelta(days=1))),
             _gps_event(502, _fmt(cursor_ts + timedelta(days=2))),
             _gps_event(503, _fmt(cursor_ts + timedelta(days=3))),
             _gps_event(504, _fmt(cursor_ts + timedelta(days=4, hours=12)))]
    gen, calls = _movebank_records([late, *newer])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    # The first window (4 records newer than the cursor) was discarded; the
    # retry re-read the margin.
    assert calls[0]["timestamp_start"] == cursor_ts - timedelta(hours=72)
    assert calls[1]["timestamp_start"] == cursor_ts - timedelta(hours=72)
    assert result["observations_sent"] == 5
    sent_at = {obs["recorded_at"] for call in mock_send.await_args_list for obs in call.kwargs["observations"]}
    assert (cursor_ts - timedelta(hours=1)).isoformat() in sent_at


@pytest.mark.asyncio
async def test_reread_reads_each_sensor_up_to_its_own_cursor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # The accessory cursor is stale (before the requested start); the GPS cursor is
    # well after it. The GPS range is read in full; accessory has nothing to read.
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, REREAD_CURSOR_TS, 500)
    state.update_sensor_state(7842954, datetime(2026, 11, 20, tzinfo=timezone.utc), 400)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = json.loads(state.json())
    mock_state_store[(str(integration.id), "reread_request", "111")] = {"from": "2026-12-01T00:00:00+00:00"}
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-03 10:00:00"), _gps_event(301, "2026-12-10 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"sensor_type_ids": "gps,accessory-measurements"}),
    )

    assert result == {"reread": "done", "observations_sent": 2}
    assert all(c["sensor_type_ids"] == [653] for c in calls)
    assert calls[0]["timestamp_start"] == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert calls[-1]["timestamp_end"] == REREAD_CURSOR_TS
    assert _sent_count(mock_send) == 2
    assert (str(integration.id), "reread_request", "111") not in mock_state_store


@pytest.mark.asyncio
async def test_reread_with_nothing_to_read_warns(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, caplog
):
    import logging
    _seed_reread(mock_state_store, integration, reread_from="2026-12-15T00:00:00+00:00")
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    with caplog.at_level(logging.WARNING, logger="app.actions.handlers"):
        await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("individual:111" in m and "2026-12-15" in m for m in warnings)
    assert (str(integration.id), "reread_request", "111") not in mock_state_store


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides, skipped", [
    ({"timestamp_start": ""}, "no_timestamp_start"),
    ({"sensor_type_ids": "no-such-sensor"}, "no_supported_sensors"),
])
async def test_not_pullable_bird_stores_count_and_drops_its_reread(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, caplog,
        overrides, skipped
):
    import logging
    mock_state_store[(str(integration.id), "reread_request", "111")] = {"from": "2026-12-01T00:00:00+00:00"}
    mock_schedule.read_bird.return_value = (None, True)

    with caplog.at_level(logging.WARNING, logger="app.actions.handlers"):
        result = await action_pull_events_for_individual(
            integration=integration,
            action_config=_sub_action_config(individual_overrides=overrides, number_of_events_at_trigger=120),
        )

    assert result == {"skipped": skipped}
    assert _recorded(mock_schedule) == ("not_pullable", True, 120)
    assert (str(integration.id), "reread_request", "111") not in mock_state_store
    mock_schedule.clear_forced.assert_awaited_once_with(str(integration.id), "111")
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("re-read" in m.lower() and "individual:111" in m for m in warnings)


@pytest.mark.asyncio
async def test_not_pullable_bird_without_reread_leaves_forced_alone(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"timestamp_start": ""}),
    )
    assert result == {"skipped": "no_timestamp_start"}
    assert not mock_schedule.clear_forced.called


@pytest.mark.asyncio
async def test_not_due_skip_clears_the_waiting_mark(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_schedule import BirdSchedule
    mock_schedule.read_bird.return_value = (BirdSchedule(due_at=time.time() + 3600, events_seen=120), False)

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120))

    assert result == {"skipped": "not_due"}
    mock_schedule.clear_waiting.assert_awaited_once_with(str(integration.id), "111")
    assert not mock_schedule.record_outcome.called


@pytest.mark.asyncio
async def test_forced_bird_without_reread_request_is_unforced_and_pulled(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_schedule.read_bird.return_value = (None, True)
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"observations_sent": 1}
    mock_schedule.clear_forced.assert_awaited_once_with(str(integration.id), "111")
    assert _recorded(mock_schedule)[0] == "fetched"


@pytest.mark.asyncio
async def test_reread_action_reports_busy_when_no_listing_slot(
        mocker, integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from contextlib import asynccontextmanager
    from app.actions.handlers import BUSY_MESSAGE, action_reread_individuals
    from app.services.errors import IntegrationRateLimitError
    from app.services.movebank_connections import NoConnectionSlot

    @asynccontextmanager
    async def _no_slot(username, **kwargs):
        raise NoConnectionSlot("full")
        yield
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _no_slot)

    with pytest.raises(IntegrationRateLimitError, match=BUSY_MESSAGE):
        await action_reread_individuals(integration=integration, action_config=_reread_config())
    assert mock_state_store == {}
    assert not mock_schedule.force_due.called


@pytest.mark.asyncio
async def test_reread_leaves_a_request_the_operator_replaced_during_the_run(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    _seed_reread(mock_state_store, integration)
    key = (str(integration.id), "reread_request", "111")
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-03 10:00:00"), _gps_event(301, "2026-12-10 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen

    async def _operator_queues_earlier_start(**kwargs):
        mock_state_store[key] = {"from": "2026-11-01T00:00:00+00:00"}
        return []
    mocker.patch("app.actions.handlers.send_observations_to_gundi", side_effect=_operator_queues_earlier_start)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    # The run stops after the window it was sending; the operator's request and
    # the forced flag are untouched, so the next run starts from the new date.
    assert result == {"reread": "in_progress", "observations_sent": 1}
    assert len(calls) == 1
    assert mock_state_store[key] == {"from": "2026-11-01T00:00:00+00:00"}
    assert not mock_schedule.clear_forced.called
    assert _recorded(mock_schedule) == ("reread_in_progress", True, None)


@pytest.mark.asyncio
async def test_reread_does_not_delete_a_request_replaced_during_its_last_window(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    _seed_reread(mock_state_store, integration, reread_from="2026-12-12T00:00:00+00:00")
    key = (str(integration.id), "reread_request", "111")
    gen, _ = _ranged_events_generator([_gps_event(300, "2026-12-13 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen

    async def _operator_queues_earlier_start(**kwargs):
        mock_state_store[key] = {"from": "2026-11-01T00:00:00+00:00"}
        return []
    mocker.patch("app.actions.handlers.send_observations_to_gundi", side_effect=_operator_queues_earlier_start)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "in_progress", "observations_sent": 1}
    assert mock_state_store[key] == {"from": "2026-11-01T00:00:00+00:00"}
    assert not mock_schedule.clear_forced.called


@pytest.mark.asyncio
async def test_reread_saves_a_reduced_window_with_its_progress(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_PULL_WINDOW", 1)
    mocker.patch("app.actions.handlers.MAXIMUM_RECORDS_PER_INDIVIDUAL", 1)
    _seed_reread(mock_state_store, integration)
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-01 10:00:00"), _gps_event(301, "2026-12-04 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    # 5 days was over the cap; the 2.5-day window that replaced it is kept in the
    # request so the next run does not start from 5 days again.
    assert result == {"reread": "in_progress", "observations_sent": 1}
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {
        "from": "2026-12-03T12:00:00+00:00", "window_seconds": 216000.0}


@pytest.mark.asyncio
async def test_reread_starts_from_a_saved_reduced_window(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    _seed_reread(mock_state_store, integration)
    mock_state_store[(str(integration.id), "reread_request", "111")]["window_seconds"] = 86400
    gen, calls = _ranged_events_generator([_gps_event(300, "2026-12-01 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert calls[0]["timestamp_end"] - calls[0]["timestamp_start"] == timedelta(days=1)


@pytest.mark.asyncio
async def test_reread_that_sends_nothing_keeps_the_waiting_mark(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # No time budget at all: the run ends before any window is read.
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0)
    _seed_reread(mock_state_store, integration)
    gen, calls = _ranged_events_generator([_gps_event(300, "2026-12-03 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "in_progress", "observations_sent": 0}
    assert calls == []
    assert _recorded(mock_schedule) == ("reread_in_progress", False, None)
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {"from": "2026-12-01T00:00:00+00:00"}


@pytest.mark.asyncio
async def test_reread_action_keeps_a_reduced_window_when_it_moves_the_start_earlier(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    mock_state_store[_reread_key(integration, "1")] = {"from": "2026-12-10T00:00:00+00:00", "window_seconds": 3600}

    await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert mock_state_store[_reread_key(integration, "1")] == {
        "from": "2026-12-01T00:00:00+00:00", "start": "2026-12-01T00:00:00+00:00", "window_seconds": 3600}


@pytest.mark.asyncio
async def test_reread_action_fails_when_the_request_cannot_be_stored(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    mock_schedule.swap_reread.side_effect = ConnectionError("redis down")

    with pytest.raises(ConnectionError):
        await action_reread_individuals(integration=integration, action_config=_reread_config())


@pytest.mark.asyncio
async def test_reread_action_retries_when_the_request_changes_under_it(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    real_swap = mock_schedule.swap_reread.side_effect
    attempts = []

    async def _a_pull_saves_progress_first(integration_id, individual_id, *, expected, new):
        attempts.append(expected)
        if len(attempts) == 1:
            # A running re-read stores its progress between this action's read and its write.
            mock_state_store[_reread_key(integration, "1")] = {"from": "2026-12-08T00:00:00+00:00"}
        return await real_swap(integration_id, individual_id, expected=expected, new=new)
    mock_schedule.swap_reread.side_effect = _a_pull_saves_progress_first

    result = await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert len(attempts) == 2
    assert result["queued"] == ["1"]
    assert mock_state_store[_reread_key(integration, "1")] == {"from": "2026-12-01T00:00:00+00:00", "start": "2026-12-01T00:00:00+00:00"}


@pytest.mark.asyncio
async def test_reread_cuts_off_a_fetch_at_the_time_budget_and_halves_the_window(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # A fetch that never returns: the run must stop it at its own deadline, send
    # nothing, and leave a smaller window for the next run.
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 0.2)
    _seed_reread(mock_state_store, integration)

    async def _never_returns(**kwargs):
        await asyncio.sleep(30)
        yield {}
    mock_movebank_client.get_individual_events_by_time = _never_returns
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await asyncio.wait_for(
        action_pull_events_for_individual(integration=integration, action_config=_sub_action_config()), timeout=5)

    assert result == {"reread": "in_progress", "observations_sent": 0}
    assert not mock_send.called
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {
        "from": "2026-12-01T00:00:00+00:00", "window_seconds": 216000.0}
    # Nothing was sent, so the bird keeps its waiting mark and can show as overdue.
    assert _recorded(mock_schedule) == ("reread_in_progress", False, None)


@pytest.mark.asyncio
async def test_reread_action_rejects_a_study_this_connection_does_not_pull(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    integration.configurations = [_pull_observations_configuration("99999")]

    with pytest.raises(ValueError, match="pulls study 99999"):
        await action_reread_individuals(integration=integration, action_config=_reread_config())

    # Nothing was listed, stored or forced.
    assert not reread_listing.get_individuals_by_study.called
    assert _reread_key(integration, "1") not in mock_state_store
    assert not mock_schedule.force_due.called


@pytest.mark.asyncio
async def test_reread_action_rejects_a_connection_with_no_pull_configuration(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    integration.configurations = []

    with pytest.raises(ValueError, match="no Pull Observations configuration"):
        await action_reread_individuals(integration=integration, action_config=_reread_config())


@pytest.mark.asyncio
async def test_reread_starts_no_earlier_than_the_birds_first_record(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # Asked to start years before the bird's first record: the scan begins at the
    # first record (less the backfill's margin), not in 2016.
    _seed_reread(mock_state_store, integration, reread_from="2016-01-01T00:00:00+00:00")
    gen, calls = _ranged_events_generator([_gps_event(300, "2026-12-03 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    config = _sub_action_config()
    first_record = config.individual.timestamp_start

    await action_pull_events_for_individual(integration=integration, action_config=config)

    from app import settings
    floor = first_record - timedelta(seconds=settings.BACKFILL_START_CLAMP_MARGIN_SECONDS)
    assert calls[0]["timestamp_start"] == max(floor, datetime(2016, 1, 1, tzinfo=timezone.utc))
    assert calls[0]["timestamp_start"] > datetime(2020, 1, 1, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_pull_carries_on_when_the_reread_request_cannot_be_read(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, caplog
):
    # One Redis error on the request lookup must not fail the pull, and must not
    # un-force the bird: its request may still be there.
    mock_schedule.read_bird.return_value = (None, True)
    mock_schedule.read_reread.side_effect = ConnectionError("redis blip")
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    with caplog.at_level(logging.WARNING):
        result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"observations_sent": 1}
    assert "Could not read the re-read request" in caplog.text
    assert not mock_schedule.swap_reread.called
    assert not mock_schedule.clear_forced.called
    assert _recorded(mock_schedule)[0] == "fetched"


@pytest.mark.asyncio
async def test_not_pullable_bird_is_skipped_when_the_reread_request_cannot_be_read(
        integration, mock_auth_config, mock_state_store, mock_schedule
):
    mock_schedule.read_reread.side_effect = ConnectionError("redis blip")
    config = _sub_action_config(individual_overrides={"timestamp_start": None})

    result = await action_pull_events_for_individual(integration=integration, action_config=config)

    assert result == {"skipped": "no_timestamp_start"}
    assert _recorded(mock_schedule)[0] == "not_pullable"


@pytest.mark.asyncio
async def test_unforcing_a_bird_cannot_remove_the_flag_of_a_request_queued_meanwhile(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # Forced with no request. The operator queues one after this pull looked: the
    # un-force is a swap that expects "no request", so it does nothing.
    mock_schedule.read_bird.return_value = (None, True)
    key = (str(integration.id), "reread_request", "111")

    async def _no_request_yet(integration_id, individual_id):
        mock_state_store[key] = {"from": "2026-12-01T00:00:00+00:00"}  # queued right after the read
        return None
    mock_schedule.read_reread.side_effect = _no_request_yet
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    mock_schedule.swap_reread.assert_awaited_once_with(str(integration.id), "111", expected=None, new=None)
    assert mock_state_store[key] == {"from": "2026-12-01T00:00:00+00:00"}
    assert not mock_schedule.clear_forced.called


@pytest.mark.asyncio
async def test_reread_action_rejects_a_connection_whose_scheduled_pull_is_off(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    integration.configurations[0].data["run_on_schedule"] = False

    with pytest.raises(ValueError, match="Scheduled pulling is turned off"):
        await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert _reread_key(integration, "1") not in mock_state_store


@pytest.mark.asyncio
async def test_reread_action_cancels_queued_requests(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.configurations import RereadIndividualsConfig
    from app.actions.handlers import action_reread_individuals
    mock_state_store[_reread_key(integration, "1")] = {"from": "2026-12-01T00:00:00+00:00", "window_seconds": 60}
    # Cancelling works whatever the pull settings are, and needs no Movebank call.
    integration.configurations = []

    result = await action_reread_individuals(
        integration=integration,
        action_config=RereadIndividualsConfig(study_id="12345", individual_ids=["1", "2"], cancel=True))

    assert result == {"cancelled": ["1"], "not_queued": ["2"]}
    assert _reread_key(integration, "1") not in mock_state_store
    mock_schedule.clear_forced.assert_awaited_once_with(str(integration.id), "1")
    assert not reread_listing.get_individuals_by_study.called


@pytest.mark.asyncio
async def test_cancelling_during_a_running_reread_stops_it_and_keeps_it_cancelled(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    _seed_reread(mock_state_store, integration)
    key = (str(integration.id), "reread_request", "111")
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-03 10:00:00"), _gps_event(301, "2026-12-10 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen

    async def _operator_cancels(**kwargs):
        mock_state_store.pop(key, None)
        return []
    mocker.patch("app.actions.handlers.send_observations_to_gundi", side_effect=_operator_cancels)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "in_progress", "observations_sent": 1}
    assert len(calls) == 1          # stopped after the window it was sending
    assert key not in mock_state_store  # and did not write its progress back


def test_observed_rate_counts_a_very_short_span_as_the_smallest_window(mocker):
    from app.actions.handlers import _observed_events_per_hour
    mocker.patch("app.actions.handlers.settings.MIN_BACKFILL_WINDOW_SECONDS", 300)
    assert _observed_events_per_hour(2000, timedelta(hours=1)) == 2000
    assert _observed_events_per_hour(600, timedelta(minutes=10)) == 3600
    assert _observed_events_per_hour(10, timedelta(seconds=1)) == 120  # as if over 5 minutes


def test_recent_rate_rises_stays_current_while_dense_and_ages_out(mocker):
    from app.actions.handlers import _note_observed_rate, _recent_events_per_hour
    mocker.patch("app.actions.handlers.settings.GPS_SETTLING_HOURS", 72)
    t0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
    state = IndividualState(individual_id="111", study_id="12345")
    assert _recent_events_per_hour(state, t0) == 0

    _note_observed_rate(state, 4000, t0)
    assert _recent_events_per_hour(state, t0 + timedelta(hours=72)) == 4000
    # A lower rate neither lowers it nor, below half, keeps it current.
    _note_observed_rate(state, 1000, t0 + timedelta(hours=10))
    assert (state.dense_events_per_hour, state.dense_rate_measured_at) == (4000, t0)
    # Still about as dense: kept current, so it does not age out on a tag that stays dense.
    _note_observed_rate(state, 3000, t0 + timedelta(hours=60))
    assert _recent_events_per_hour(state, t0 + timedelta(hours=120)) == 4000
    # The tag calms down: after the margin's length the old rate no longer counts,
    # and the next window's rate replaces it.
    later = t0 + timedelta(hours=60 + 73)
    assert _recent_events_per_hour(state, later) == 0
    _note_observed_rate(state, 1, later)
    assert state.dense_events_per_hour == 1


@pytest.mark.asyncio
async def test_gps_margin_is_sized_from_a_measured_dense_rate_not_only_the_lifetime_rate(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # A tag whose lifetime average is low but which was measured at 4000 events
    # an hour when a window overflowed: the margin is SETTLING_MAX_EVENTS at
    # that rate, not the full 72 hours.
    mocker.patch("app.actions.handlers.settings.SETTLING_MAX_EVENTS", 5000)
    cursor_ts = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 100)
    state.dense_events_per_hour = 4000
    state.dense_rate_measured_at = datetime.now(tz=timezone.utc)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = json.loads(state.json())
    calls = []

    async def _gen(**kwargs):
        calls.append(kwargs)
        return
        yield
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    gps_calls = [c for c in calls if c["sensor_type_ids"] == [653]]
    # 5000 events at 4000 an hour span 1.25 hours.
    assert gps_calls[0]["timestamp_start"] == cursor_ts - timedelta(hours=1.25)


@pytest.mark.asyncio
async def test_a_late_fix_arriving_between_two_windows_of_a_run_is_not_lost(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Window 1 sends id 101. Then a late fix (id 102, timestamp behind the cursor)
    # reaches Movebank. Window 2 holds id 103, which lifts the id cursor past 102:
    # the margin is re-read before window 2 is sent, so 102 goes out with it.
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=10)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 100)
    records = [_gps_event(101, _fmt(cursor_ts + timedelta(days=1))),
               _gps_event(103, _fmt(cursor_ts + timedelta(days=6)))]
    gen, calls = _movebank_records(records)
    mock_movebank_client.get_individual_events_by_time = gen
    late_ts = cursor_ts - timedelta(hours=1)
    sent = []

    async def _send(observations, **kwargs):
        if not sent:  # right after window 1 went out
            records.append(_gps_event(102, _fmt(late_ts)))
        sent.extend(observations)
        return []
    mocker.patch("app.actions.handlers.send_observations_to_gundi", side_effect=_send)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 3
    assert late_ts.isoformat() in {obs["recorded_at"] for obs in sent}
    gps_state = IndividualState.parse_obj(
        mock_state_store[(str(integration.id), "pull_events_for_individual", "111")]).get_sensor_state(653)
    assert gps_state.highest_event_id == 103
    # Window 2 was read again as one query from the settling margin to its end.
    rereads = [c for c in calls[1:] if c["timestamp_start"] == cursor_ts + timedelta(days=1) - timedelta(hours=72)]
    assert len(rereads) == 1
    assert rereads[0]["timestamp_end"] == cursor_ts + timedelta(days=10)


@pytest.mark.asyncio
async def test_late_fixes_in_the_margin_do_not_shrink_the_pull_window(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Five late fixes behind the cursor and one new one, with a cap of 3 per
    # window. The late ones are not this window's density: nothing is shrunk or
    # discarded, and all six are sent.
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_PULL_WINDOW", 3)
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=2)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 500)
    late = [_gps_event(900 + i, _fmt(cursor_ts - timedelta(hours=60, minutes=i))) for i in range(5)]
    newer = [_gps_event(950, _fmt(cursor_ts + timedelta(hours=1)))]
    gen, calls = _movebank_records([*late, *newer])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 6
    assert sum(len(c.kwargs["observations"]) for c in mock_send.await_args_list) == 6
    saved = IndividualState.parse_obj(mock_state_store[(str(integration.id), "pull_events_for_individual", "111")])
    assert saved.window_seconds is None
    assert len([c for c in calls if c["sensor_type_ids"] == [653]]) == 1  # no discard and retry


@pytest.mark.asyncio
async def test_a_window_reduced_for_slowness_does_not_shorten_the_gps_margin(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # window_seconds alone (reduced because fetches were slow) says nothing about
    # density: the margin stays at the full 72 hours.
    cursor_ts = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 100)
    state.window_seconds = 1800
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = json.loads(state.json())
    calls = []

    async def _gen(**kwargs):
        calls.append(kwargs)
        return
        yield
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    gps_calls = [c for c in calls if c["sensor_type_ids"] == [653]]
    assert gps_calls[0]["timestamp_start"] == cursor_ts - timedelta(hours=72)


@pytest.mark.asyncio
async def test_an_overfull_window_records_the_dense_rate(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    gen, calls = make_sized_events_generator([3000, 100])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    saved = IndividualState.parse_obj(mock_state_store[(str(integration.id), "pull_events_for_individual", "111")])
    assert saved.window_seconds is not None
    # The highest rate seen this run: the 3000 records of the 24-hour window that overflowed.
    assert saved.dense_events_per_hour == pytest.approx(3000 / 24)
    assert saved.dense_rate_measured_at is not None


@pytest.mark.asyncio
async def test_asking_again_for_the_same_reread_does_not_restart_it(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    # Queued from 1 Dec and already progressed to 10 Dec.
    progressed = {"from": "2026-12-10T00:00:00+00:00", "start": "2026-12-01T00:00:00+00:00"}
    mock_state_store[_reread_key(integration, "1")] = dict(progressed)

    result = await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert result == {"queued": [], "unchanged": ["1"], "unknown_individual_ids": []}
    assert mock_state_store[_reread_key(integration, "1")] == progressed


@pytest.mark.asyncio
async def test_reread_progress_keeps_the_operators_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mocker.patch("app.actions.handlers.MAXIMUM_RECORDS_PER_INDIVIDUAL", 1)
    _seed_reread(mock_state_store, integration)
    key = (str(integration.id), "reread_request", "111")
    mock_state_store[key]["start"] = "2026-12-01T00:00:00+00:00"
    gen, _ = _ranged_events_generator([
        _gps_event(300, "2026-12-03 10:00:00"), _gps_event(301, "2026-12-10 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert mock_state_store[key] == {"from": "2026-12-06T00:00:00+00:00", "start": "2026-12-01T00:00:00+00:00"}


@pytest.mark.asyncio
async def test_reread_ends_as_in_progress_when_its_progress_cannot_be_stored(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, caplog
):
    _seed_reread(mock_state_store, integration)
    gen, calls = _ranged_events_generator([
        _gps_event(300, "2026-12-03 10:00:00"), _gps_event(301, "2026-12-10 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mock_schedule.swap_reread.side_effect = ConnectionError("redis blip")

    with caplog.at_level(logging.WARNING):
        result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    # No error: the run stops after the window it sent and the request is as it was.
    assert result == {"reread": "in_progress", "observations_sent": 1}
    assert len(calls) == 1
    assert "Could not save re-read progress" in caplog.text
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == {"from": "2026-12-01T00:00:00+00:00"}
    assert _recorded(mock_schedule)[0] == "reread_in_progress"


@pytest.mark.asyncio
async def test_reread_does_not_count_or_send_records_before_the_window_start(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # The client returns accessory records from an hour before the start it is
    # given. With a cap of 1, counting that extra hour would halve every window.
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_PULL_WINDOW", 1)
    _seed_reread(mock_state_store, integration, reread_from="2026-12-12T00:00:00+00:00")
    before_start = [_gps_event(290 + i, f"2026-12-11 23:{10 + i}:00") for i in range(3)]
    in_window = _gps_event(300, "2026-12-13 10:00:00")

    async def _gen(**kwargs):
        for event in [*before_start, in_window]:
            yield event
    mock_movebank_client.get_individual_events_by_time = _gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"reread": "done", "observations_sent": 1}
    sent = [obs for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert [obs["recorded_at"] for obs in sent] == ["2026-12-13T10:00:00+00:00"]


@pytest.mark.asyncio
async def test_a_dense_rate_older_than_the_margin_no_longer_shortens_it(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # The tag was dense four days ago and has been quiet since: the full margin is back.
    cursor_ts = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 100)
    state.dense_events_per_hour = 24000
    state.dense_rate_measured_at = datetime.now(tz=timezone.utc) - timedelta(days=4)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = json.loads(state.json())
    calls = []

    async def _gen(**kwargs):
        calls.append(kwargs)
        return
        yield
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    gps_calls = [c for c in calls if c["sensor_type_ids"] == [653]]
    assert gps_calls[0]["timestamp_start"] == cursor_ts - timedelta(hours=72)


@pytest.mark.asyncio
async def test_a_resumed_scan_that_overflows_walks_the_stretch_again_from_the_cursor(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # An earlier run found the stretch after the cursor empty and saved a resume
    # point. The tag has since uploaded its backlog into that stretch. The first
    # GPS query (margin to resume point plus one window) returns all of it, which
    # no window size can reduce: the resume point is dropped and the stretch is
    # read again from the cursor in ordinary windows.
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_PULL_WINDOW", 3)
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=20)).replace(microsecond=0)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 500)
    state.scan_from = cursor_ts + timedelta(days=10)
    key = (str(integration.id), "pull_events_for_individual", "111")
    mock_state_store[key] = json.loads(state.json())
    backlog = [_gps_event(600 + i, _fmt(cursor_ts + timedelta(days=1 + i))) for i in range(5)]
    gen, calls = _movebank_records(backlog)
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    gps_calls = [c for c in calls if c["sensor_type_ids"] == [653]]
    # First: the resumed query, spanning from behind the cursor past the resume point.
    assert gps_calls[0]["timestamp_end"] > cursor_ts + timedelta(days=10)
    # Then: back at the cursor, one ordinary window.
    assert gps_calls[1]["timestamp_start"] == cursor_ts - timedelta(hours=72)
    assert gps_calls[1]["timestamp_end"] == cursor_ts + timedelta(days=5)
    assert result["observations_sent"] == 5
    assert max(len(c.kwargs["observations"]) for c in mock_send.await_args_list) <= 3
    assert IndividualState.parse_obj(mock_state_store[key]).scan_from is None


@pytest.mark.asyncio
async def test_fixes_arriving_while_a_later_window_is_being_read_are_not_lost(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Window 2 is first read from the cursor and returns id 110. Before it is
    # read again, two more fixes reach Movebank: id 111 with a timestamp inside
    # window 2 (earlier than 110), and id 112 behind the cursor. The second read
    # covers the margin AND the window in one query, so both are in it. Reading
    # only the margin the second time would send 110 and 112, move the cursors
    # past 111, and lose it.
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=10)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 100)
    records = [_gps_event(101, _fmt(cursor_ts + timedelta(days=1))),
               _gps_event(110, _fmt(cursor_ts + timedelta(days=6)))]
    inner, calls = _movebank_records(records)
    in_window_ts, behind_cursor_ts = cursor_ts + timedelta(days=5, hours=12), cursor_ts - timedelta(hours=1)

    async def _gen(**kwargs):
        async for event in inner(**kwargs):
            yield event
        if len(calls) == 2:  # right after window 2's first read
            records.append(_gps_event(111, _fmt(in_window_ts)))
            records.append(_gps_event(112, _fmt(behind_cursor_ts)))
    mock_movebank_client.get_individual_events_by_time = _gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    sent_at = [obs["recorded_at"] for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert result["observations_sent"] == 4
    assert in_window_ts.isoformat() in sent_at and behind_cursor_ts.isoformat() in sent_at
    assert len(sent_at) == len(set(sent_at))  # 110 came back in both reads and is sent once


@pytest.mark.asyncio
async def test_late_fixes_are_sent_before_an_over_cap_window_is_discarded(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # The first window holds a late fix 60 hours behind the cursor and too many
    # new records. The window is discarded and retried smaller, and the denser
    # rate just measured shortens the margin the retry reads. The late fix was
    # already fetched: it is sent before the discard, once.
    mocker.patch("app.actions.handlers.settings.MAX_RECORDS_PER_PULL_WINDOW", 3)
    mocker.patch("app.actions.handlers.settings.SETTLING_MAX_EVENTS", 1)  # any measured rate cuts the margin hard
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=2)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 500)
    late_ts = cursor_ts - timedelta(hours=60)
    newer = [_gps_event(950 + i, _fmt(cursor_ts + timedelta(hours=1 + 8 * i))) for i in range(5)]
    gen, calls = _movebank_records([_gps_event(900, _fmt(late_ts)), *newer])
    mock_movebank_client.get_individual_events_by_time = gen
    mock_send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    sent_at = [obs["recorded_at"] for call in mock_send.await_args_list for obs in call.kwargs["observations"]]
    assert sent_at.count(late_ts.isoformat()) == 1
    assert mock_send.await_args_list[0].kwargs["observations"][0]["recorded_at"] == late_ts.isoformat()
    assert result["observations_sent"] == 6
    assert len(sent_at) == len(set(sent_at)) == 6
    # The retry did read a shorter margin, one that no longer reaches the late fix.
    gps_calls = [c for c in calls if c["sensor_type_ids"] == [653]]
    assert gps_calls[1]["timestamp_start"] > late_ts


@pytest.mark.asyncio
async def test_reread_of_a_sensor_without_a_cursor_keeps_its_first_stop_across_runs(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # No cursor state: the re-read stops at "now". That moment is fixed on the
    # first run and stored, so later runs do not chase the present.
    mocker.patch("app.actions.handlers.MAXIMUM_RECORDS_PER_INDIVIDUAL", 1)
    key = (str(integration.id), "reread_request", "111")
    reread_from = (datetime.now(tz=timezone.utc) - timedelta(days=12)).replace(microsecond=0)
    mock_state_store[key] = {"from": reread_from.isoformat(), "start": reread_from.isoformat()}
    events = [_gps_event(300 + i, _fmt(reread_from + timedelta(days=1 + 5 * i))) for i in range(3)]
    gen, calls = _movebank_records(events)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    first = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
    assert first == {"reread": "in_progress", "observations_sent": 1}
    stops = mock_state_store[key]["stops"]
    assert "653" in stops
    first_stop = datetime.fromisoformat(stops["653"])

    # Later runs keep the stop the first one stored.
    for _ in range(4):
        result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
        if result.get("reread") == "done":
            break
        assert mock_state_store[key]["stops"] == stops
    assert result["reread"] == "done"
    assert max(c["timestamp_end"] for c in calls) == first_stop
    # The pull carries on one settling margin before the stop (records from just
    # before it can still reach Movebank later), and a later backfill can tell
    # what the pull owns: the floor is where the re-read started.
    state = IndividualState.parse_obj(mock_state_store[(str(integration.id), "pull_events_for_individual", "111")])
    assert state.get_sensor_state(653).latest_timestamp == first_stop - timedelta(hours=72)
    assert state.get_sensor_state(653).highest_event_id == 0
    assert state.coverage_start == reread_from


@pytest.mark.asyncio
async def test_reread_seeds_the_missing_cursor_before_it_drops_the_request(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # If the cursor write fails, the request must still be there for the next run.
    import app.actions.handlers as handlers
    key = (str(integration.id), "reread_request", "111")
    reread_from = datetime.now(tz=timezone.utc) - timedelta(days=2)
    mock_state_store[key] = {"from": reread_from.isoformat()}
    gen, _ = _ranged_events_generator([])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch.object(handlers.state_manager, "set_state", AsyncMock(side_effect=RuntimeError("store down")))

    with pytest.raises(RuntimeError):
        await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert key in mock_state_store


@pytest.mark.asyncio
async def test_reread_action_keeps_the_fixed_stops_when_it_moves_the_start_earlier(
        integration, mock_auth_config, reread_listing, mock_state_store, mock_schedule
):
    from app.actions.handlers import action_reread_individuals
    stops = {"653": "2026-12-15T00:00:00+00:00"}
    mock_state_store[_reread_key(integration, "1")] = {"from": "2026-12-10T00:00:00+00:00", "stops": stops}

    await action_reread_individuals(integration=integration, action_config=_reread_config())

    assert mock_state_store[_reread_key(integration, "1")]["stops"] == stops


@pytest.mark.asyncio
async def test_a_sent_window_sizes_the_margin_for_the_rest_of_the_run(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # Window 1 turns out dense (4 records in 5 days against SETTLING_MAX_EVENTS=1
    # makes any measured rate cut the margin). Window 2's re-read then starts
    # from the shorter margin, not from 72 hours back.
    mocker.patch("app.actions.handlers.settings.SETTLING_MAX_EVENTS", 1)
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=10)).replace(microsecond=0)
    _seed_gps_cursor(mock_state_store, integration, cursor_ts, 100)
    records = [_gps_event(101 + i, _fmt(cursor_ts + timedelta(days=1 + i))) for i in range(4)]
    records.append(_gps_event(200, _fmt(cursor_ts + timedelta(days=6))))
    gen, calls = _movebank_records(records)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 5
    new_cursor = cursor_ts + timedelta(days=4)
    window_two_reads = [c for c in calls if c["sensor_type_ids"] == [653]
                        and c["timestamp_end"] == cursor_ts + timedelta(days=10)]
    assert len(window_two_reads) == 2  # from the cursor, then again from the margin
    reread_start = min(c["timestamp_start"] for c in window_two_reads)
    assert new_cursor - timedelta(hours=72) < reread_start < new_cursor


@pytest.mark.asyncio
async def test_the_margin_rate_counts_gps_records_only(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # One GPS fix and fifty accessory records in the same window: the rate that
    # sizes the GPS settling margin is measured from the one fix.
    import app.actions.handlers as handlers
    accessory = 7842954
    cursor_ts = (datetime.now(tz=timezone.utc) - timedelta(days=2)).replace(microsecond=0)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 100)
    state.update_sensor_state(accessory, cursor_ts, 100)
    mock_state_store[(str(integration.id), "pull_events_for_individual", "111")] = state.dict()
    records = [_gps_event(101, _fmt(cursor_ts + timedelta(hours=1)))]
    records += [{**_gps_event(200 + i, _fmt(cursor_ts + timedelta(hours=1, minutes=i))),
                 "sensor_type_id": str(accessory)} for i in range(50)]

    async def _gen(**kwargs):
        for e in records:
            ts = datetime.strptime(e["timestamp"], "%Y-%m-%d %H:%M:%S.000").replace(tzinfo=timezone.utc)
            if (e["sensor_type_id"] == str(kwargs["sensor_type_ids"][0])
                    and kwargs["timestamp_start"] <= ts <= kwargs["timestamp_end"]):
                yield e
    mock_movebank_client.get_individual_events_by_time = _gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    rate = mocker.spy(handlers, "_observed_events_per_hour")

    result = await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"sensor_type_ids": "gps,accessory-measurements"}))

    assert result["observations_sent"] == 51
    assert [call.args[0] for call in rate.call_args_list] == [1]


@pytest.mark.asyncio
async def test_a_resumed_scan_does_not_measure_the_margin_rate(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    # The run resumes ten minutes before now, but the GPS margin query starts
    # behind the cursor, so a backlog uploaded into the skipped stretch comes
    # back in the first, short window. That is not that window's density.
    key = (str(integration.id), "pull_events_for_individual", "111")
    now = datetime.now(tz=timezone.utc).replace(microsecond=0)
    cursor_ts = now - timedelta(days=3)
    state = IndividualState(individual_id="111", study_id="12345")
    state.update_sensor_state(653, cursor_ts, 100)
    state.scan_from = now - timedelta(minutes=10)
    mock_state_store[key] = state.dict()
    records = [_gps_event(101 + i, _fmt(cursor_ts + timedelta(hours=1 + i))) for i in range(20)]
    gen, calls = _movebank_records(records)
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 20
    assert IndividualState.parse_obj(mock_state_store[key]).dense_events_per_hour is None


@pytest.mark.asyncio
async def test_pull_after_a_cursorless_reread_fetches_fixes_uploaded_after_it(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # The re-read finishes; then the tag uploads fixes recorded before the
    # re-read's stop. The pull that follows must still send them.
    key = (str(integration.id), "reread_request", "111")
    reread_from = (datetime.now(tz=timezone.utc) - timedelta(days=2)).replace(microsecond=0)
    mock_state_store[key] = {"from": reread_from.isoformat(), "start": reread_from.isoformat()}
    records = [_gps_event(300, _fmt(reread_from + timedelta(hours=1)))]
    gen, _ = _movebank_records(records)
    mock_movebank_client.get_individual_events_by_time = gen
    send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    first = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
    assert first == {"reread": "done", "observations_sent": 1}

    late = datetime.now(tz=timezone.utc).replace(microsecond=0) - timedelta(hours=2)
    records.append(_gps_event(301, _fmt(late)))
    send.reset_mock()
    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    sent = [obs for call in send.await_args_list for obs in call.kwargs["observations"]]
    assert len(sent) == 2  # the late fix, and the re-sent one Gundi drops


# --- The pull waits briefly for a connection slot (one budget per run) ---

def _real_slot_wait(mocker, eval_results):
    """Run the real wait_for_movebank_slot against a fake Redis whose acquire
    script answers `eval_results` in turn (then 1), with no real pauses."""
    from app.services import movebank_connections
    redis_client = MagicMock()
    answers = iter(eval_results)
    redis_client.eval = AsyncMock(side_effect=lambda *a, **k: next(answers, 1))
    redis_client.zrem = AsyncMock(return_value=1)
    mocker.patch("app.services.movebank_connections._client", return_value=redis_client)
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", movebank_connections.wait_for_movebank_slot)
    sleep = AsyncMock()
    mocker.patch("app.services.movebank_connections.asyncio.sleep", sleep)
    return redis_client, sleep


@pytest.mark.asyncio
async def test_pull_takes_its_slot_through_the_run_budget(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    from contextlib import asynccontextmanager
    from app.services.movebank_connections import SlotWaitBudget
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.handlers.settings.PULL_SLOT_WAIT_SECONDS", 17)
    plain = mocker.patch("app.actions.handlers.movebank_slot")
    calls = []

    @asynccontextmanager
    async def _slot(username, **kwargs):
        calls.append((username, kwargs))
        yield
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _slot)

    await action_pull_events_for_individual(
        integration=integration,
        action_config=_sub_action_config(individual_overrides={"sensor_type_ids": "gps,accessory-measurements"}))

    assert len(calls) >= 2  # one query per sensor
    budgets = {id(kwargs["budget"]) for _, kwargs in calls}
    assert len(budgets) == 1  # one budget for the whole run
    budget = calls[0][1]["budget"]
    assert isinstance(budget, SlotWaitBudget) and budget.remaining == 17
    for username, kwargs in calls:
        assert username == "user"
        assert kwargs["ceiling"] == 20
        assert "wait_seconds" not in kwargs
    assert not plain.called  # the pull no longer takes a slot without waiting


@pytest.mark.asyncio
async def test_pull_completes_when_a_slot_frees_within_the_budget(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    redis_client, sleep = _real_slot_wait(mocker, [0, 0, 1])

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert "skipped" not in result
    assert send.await_count == 1
    assert sleep.await_count == 2  # it waited twice, then got the slot
    assert redis_client.zrem.await_count >= 1  # and gave the slot back


@pytest.mark.asyncio
async def test_pull_with_zero_wait_skips_without_sleeping(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mocker.patch("app.actions.handlers.settings.PULL_SLOT_WAIT_SECONDS", 0)
    send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    redis_client, sleep = _real_slot_wait(mocker, [0] * 50)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["skipped"] == "no_connection_slot"
    assert _recorded(mock_schedule) == ("no_slot", False, None)
    assert sleep.await_count == 0
    assert redis_client.eval.await_count == 1
    assert not send.called


@pytest.mark.asyncio
async def test_pull_skips_when_the_budget_runs_out(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, caplog
):
    import logging
    from app.services import movebank_connections
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    redis_client, _ = _real_slot_wait(mocker, [0] * 50)
    now = {"t": 500.0}
    mocker.patch("app.services.movebank_connections.time.monotonic", lambda: now["t"])

    async def _sleep(_seconds):
        now["t"] += 11
    mocker.patch("app.services.movebank_connections.asyncio.sleep", AsyncMock(side_effect=_sleep))

    with caplog.at_level(logging.WARNING, logger="app.actions.handlers"):
        result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["skipped"] == "no_connection_slot"
    assert _recorded(mock_schedule) == ("no_slot", False, None)
    assert redis_client.eval.await_count == 4  # tries at 0, 11, 22 and 33 s of a 30 s budget
    assert any("no Movebank connection slot" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_reread_shares_the_run_budget_and_pauses_when_it_runs_out(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_connections import NoConnectionSlot, SlotWaitBudget
    seen = []

    def _raise(username, **kwargs):
        seen.append(kwargs)
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)
    mocker.patch("app.actions.handlers.settings.PULL_SLOT_WAIT_SECONDS", 4)
    mocker.patch("app.actions.handlers.settings.REREAD_SLOT_WAIT_SECONDS", 9)   # its own, longer wait
    _seed_reread(mock_state_store, integration)
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"skipped": "no_connection_slot", "reread": "in_progress", "observations_sent": 0}
    assert isinstance(seen[0]["budget"], SlotWaitBudget) and seen[0]["budget"].remaining == 9
    assert seen[0]["ceiling"] == 20
    assert (str(integration.id), "reread_request", "111") in mock_state_store


@pytest.mark.asyncio
async def test_regular_pull_keeps_the_short_slot_wait(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_connections import NoConnectionSlot
    seen = []

    def _raise(username, **kwargs):
        seen.append(kwargs)
        raise NoConnectionSlot("full")
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)
    mocker.patch("app.actions.handlers.settings.PULL_SLOT_WAIT_SECONDS", 4)
    mocker.patch("app.actions.handlers.settings.REREAD_SLOT_WAIT_SECONDS", 9)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["skipped"] == "no_connection_slot"
    assert seen[0]["budget"].remaining == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("counted_as_waiting, finished", [(True, True), (False, False)])
async def test_reread_time_spent_waiting_for_a_slot_does_not_use_up_its_time_budget(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule,
        counted_as_waiting, finished
):
    # The re-read's first query takes 280 s to return, past the 270 s it has for
    # fetching. When that time was spent waiting for a connection slot, the
    # re-read still has its fetching time and reads the remaining windows; when
    # it was Movebank being slow, it stops and carries on next run.
    from contextlib import asynccontextmanager
    _seed_reread(mock_state_store, integration)
    gen, _ = _ranged_events_generator([_gps_event(300, "2026-12-03 10:00:00"),
                                       _gps_event(301, "2026-12-12 10:00:00")])
    mock_movebank_client.get_individual_events_by_time = gen
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 540)
    mocker.patch("app.actions.handlers.settings.REREAD_SLOT_WAIT_SECONDS", 300)
    now, entries = [0.0], []
    mocker.patch("app.actions.handlers.time.monotonic", side_effect=lambda: now[0])

    @asynccontextmanager
    async def _slot(username, *, budget, ceiling):
        entries.append(now[0])
        if len(entries) == 1:
            if counted_as_waiting:
                budget.spend(280)
            now[0] += 280
        yield
    mocker.patch("app.actions.handlers.wait_for_movebank_slot", _slot)

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert (result["reread"] == "done") is finished, (result, entries)
    assert (result["observations_sent"] == 2) is finished


# --- One pull per bird at a time (the "pull in flight" marker) ---

def _marker_key(integration):
    return (str(integration.id), "111")


@pytest.mark.asyncio
async def test_second_pull_of_a_bird_is_skipped_as_already_running(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_schedule.markers[_marker_key(integration)] = "another-run"
    send = mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    mock_movebank_client.get_individual_events_by_time = MagicMock()

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"skipped": "already_running"}
    assert not mock_schedule.record_outcome.called
    assert not mock_schedule.clear_waiting.called
    assert not send.called
    assert not mock_movebank_client.get_individual_events_by_time.called
    assert _marker_key(integration) in mock_schedule.markers  # the running pull's marker is left alone
    assert mock_schedule.release_pull.await_args_list == []


@pytest.mark.asyncio
async def test_marker_set_with_ttl_and_removed_after_a_pull(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.actions import handlers
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 1
    mock_schedule.claim_pull.assert_awaited_once_with(str(integration.id), "111", token=ANY, ttl_seconds=660)
    assert len(mock_schedule.release_pull.await_args_list) == 1
    assert _marker_key(integration) not in mock_schedule.markers


@pytest.mark.asyncio
async def test_marker_outlives_a_raised_action_time_limit(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # The marker must outlast the longest run, or a long run would remove the
    # marker of a later one.
    from app.actions import handlers
    mocker.patch("app.actions.handlers.settings.MAX_ACTION_EXECUTION_TIME", 900)
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    mock_schedule.claim_pull.assert_awaited_once_with(str(integration.id), "111", token=ANY, ttl_seconds=1020)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure, raised", [
    ("no_slot", None), ("error", RuntimeError), ("cancelled", asyncio.CancelledError)])
async def test_marker_removed_after_no_slot_skip_error_and_cancellation(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule,
        failure, raised
):
    from app.services.movebank_connections import NoConnectionSlot
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))
    if failure == "no_slot":
        def _raise(*a, **k):
            raise NoConnectionSlot("full")
        mocker.patch("app.actions.handlers.wait_for_movebank_slot", _raise)
    else:
        def _fetch(*a, **k):
            raise raised("boom")
        mock_movebank_client.get_individual_events_by_time = _fetch

    if raised is None:
        result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
        assert result["skipped"] == "no_connection_slot"
    else:
        with pytest.raises(raised):
            await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert len(mock_schedule.release_pull.await_args_list) == 1
    assert _marker_key(integration) not in mock_schedule.markers


@pytest.mark.asyncio
async def test_not_due_bird_does_not_touch_the_marker(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.actions import handlers
    from app.services.movebank_schedule import BirdSchedule
    mock_schedule.read_bird.return_value = (BirdSchedule(due_at=time.time() + 3600, events_seen=120), False)

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120))

    assert result == {"skipped": "not_due"}
    assert not mock_schedule.claim_pull.called
    assert mock_schedule.release_pull.await_args_list == []


@pytest.mark.asyncio
async def test_redis_error_setting_the_marker_does_not_stop_the_pull(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_schedule.claim_pull.side_effect = ConnectionError("redis down")
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 1
    # The schedule is not read a second time when the marker could not be set.
    assert mock_schedule.read_bird.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ConnectionError("reply lost"), asyncio.CancelledError()])
async def test_marker_set_by_an_interrupted_claim_is_removed(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule, error
):
    # Redis stored the marker, but the run never got the answer: the reply was
    # lost, or the task was cancelled. The marker must not outlive the run.
    async def _stored_then_interrupted(integration_id, individual_id, *, token, ttl_seconds):
        mock_schedule.markers[(integration_id, individual_id)] = token
        raise error
    mock_schedule.claim_pull.side_effect = _stored_then_interrupted
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    if isinstance(error, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
    else:
        # A lost reply is not another run's marker: the bird is still pulled.
        result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
        assert result["observations_sent"] == 1

    assert _marker_key(integration) not in mock_schedule.markers


@pytest.mark.asyncio
async def test_cancelled_claim_finishes_before_its_marker_is_removed(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # A real task cancelled while the claim is in flight. The removal must wait
    # for the claim: sent first, it would remove nothing and the marker the
    # claim then stores would have no owner.
    from app.services import movebank_connections
    mocker.patch("app.actions.handlers.finish_before_cancel", movebank_connections.finish_before_cancel)
    entered = asyncio.Event()

    async def _slow_claim(integration_id, individual_id, *, token, ttl_seconds):
        def _store():
            mock_schedule.markers[(integration_id, individual_id)] = token
        entered.set()
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            # Redis runs a command it has received even if the client stopped
            # waiting for the reply.
            asyncio.get_running_loop().call_later(0.05, _store)
            raise
        _store()
        return True
    mock_schedule.claim_pull.side_effect = _slow_claim

    task = asyncio.ensure_future(
        action_pull_events_for_individual(integration=integration, action_config=_sub_action_config()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.sleep(0.1)  # time for an abandoned claim to land
    assert mock_schedule.release_pull.await_count == 1
    assert _marker_key(integration) not in mock_schedule.markers


@pytest.mark.asyncio
async def test_a_run_never_removes_another_runs_marker(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # This run's marker expired mid-pull and a later run claimed the bird.
    def _fetch(*a, **k):
        mock_schedule.markers[_marker_key(integration)] = "a-later-run"
        return make_events_generator([])(*a, **k)
    mock_movebank_client.get_individual_events_by_time = _fetch
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    claim_token = mock_schedule.claim_pull.await_args.kwargs["token"]
    mock_schedule.release_pull.assert_awaited_once_with(str(integration.id), "111", token=claim_token)
    assert mock_schedule.markers[_marker_key(integration)] == "a-later-run"


@pytest.mark.asyncio
async def test_each_run_claims_with_its_own_token(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())
    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    first, second = (c.kwargs["token"] for c in mock_schedule.claim_pull.await_args_list)
    assert first and second and first != second


@pytest.mark.asyncio
async def test_bird_pulled_while_this_run_claimed_it_is_not_pulled_again(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # Another run finished between this run's due check and its claim: the
    # schedule, read again once the bird is claimed, says it is no longer due.
    from app.services.movebank_schedule import BirdSchedule
    mock_schedule.read_bird.side_effect = [
        (None, False), (BirdSchedule(due_at=time.time() + 3600, events_seen=120), False)]
    mock_movebank_client.get_individual_events_by_time = MagicMock()

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120))

    assert result == {"skipped": "not_due"}
    assert not mock_movebank_client.get_individual_events_by_time.called
    assert not mock_schedule.record_outcome.called
    assert mock_schedule.clear_waiting.called
    assert _marker_key(integration) not in mock_schedule.markers


@pytest.mark.asyncio
async def test_outcome_is_recorded_against_the_schedule_read_after_the_claim(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_schedule import BirdSchedule
    fresh = BirdSchedule(due_at=time.time() - 60, events_seen=100)
    mock_schedule.read_bird.side_effect = [(None, False), (fresh, False)]
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert mock_schedule.record_outcome.await_args.kwargs["previous"] is fresh


@pytest.mark.asyncio
async def test_failed_second_schedule_read_keeps_the_first_reading(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # A Redis error on the read after the claim must not turn a known entry
    # into "no entry": the outcome would be recorded against nothing, resetting
    # the bird's back-off.
    from redis import exceptions as redis_errors
    from app.services.movebank_schedule import BirdSchedule
    first = BirdSchedule(due_at=time.time() - 60, events_seen=100, empty_streak=6)
    mock_schedule.read_bird.side_effect = [(first, True), redis_errors.RedisError("blip")]
    mock_movebank_client.get_individual_events_by_time = make_events_generator([])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert mock_schedule.read_bird.await_args_list[1].kwargs == {"raise_errors": True}
    assert mock_schedule.record_outcome.await_args.kwargs["previous"] is first
    assert _marker_key(integration) not in mock_schedule.markers


@pytest.mark.asyncio
async def test_error_removing_the_marker_does_not_fail_the_pull(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mock_schedule.release_pull.side_effect = ConnectionError("redis down")
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result["observations_sent"] == 1


@pytest.mark.asyncio
async def test_marker_removal_gives_up_on_a_redis_that_does_not_answer(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services import movebank_connections
    mocker.patch("app.actions.handlers.within_grace", movebank_connections.within_grace)
    mocker.patch("app.services.movebank_connections.CANCEL_GRACE_SECONDS", 0.05)

    async def _hung(*a, **k):
        await asyncio.sleep(3600)
    mock_schedule.release_pull.side_effect = _hung
    mock_movebank_client.get_individual_events_by_time = make_events_generator(
        [_gps_event(100, "2026-01-01 10:00:00.000")])
    mocker.patch("app.actions.handlers.send_observations_to_gundi", AsyncMock(return_value=[]))

    result = await asyncio.wait_for(
        action_pull_events_for_individual(integration=integration, action_config=_sub_action_config()), timeout=2)

    assert result["observations_sent"] == 1


@pytest.mark.asyncio
async def test_already_running_keeps_a_queued_reread(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    from app.services.movebank_schedule import BirdSchedule
    mock_schedule.read_bird.return_value = (BirdSchedule(due_at=time.time() + 3600, events_seen=120), True)
    _seed_reread(mock_state_store, integration)
    request_before = dict(mock_state_store[(str(integration.id), "reread_request", "111")])
    mock_schedule.markers[_marker_key(integration)] = "another-run"

    result = await action_pull_events_for_individual(
        integration=integration, action_config=_sub_action_config(number_of_events_at_trigger=120))

    assert result == {"skipped": "already_running"}
    assert mock_state_store[(str(integration.id), "reread_request", "111")] == request_before
    assert not mock_schedule.clear_forced.called
    assert not mock_schedule.swap_reread.called


@pytest.mark.asyncio
async def test_already_running_keeps_the_waiting_mark(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    # A marker left behind by a run that died: the bird skips until it expires,
    # and stays marked as waiting so the overdue warning still counts it.
    mock_schedule.markers[_marker_key(integration)] = "another-run"

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"skipped": "already_running"}
    assert not mock_schedule.clear_waiting.called
    assert not mock_schedule.record_outcome.called


@pytest.mark.asyncio
async def test_marker_applies_with_the_schedule_switched_off(
        mocker, integration, mock_auth_config, mock_movebank_client, mock_state_store, mock_schedule
):
    mocker.patch("app.actions.handlers.settings.PULL_SCHEDULE_ENABLED", False)
    mock_schedule.markers[_marker_key(integration)] = "another-run"

    result = await action_pull_events_for_individual(integration=integration, action_config=_sub_action_config())

    assert result == {"skipped": "already_running"}
