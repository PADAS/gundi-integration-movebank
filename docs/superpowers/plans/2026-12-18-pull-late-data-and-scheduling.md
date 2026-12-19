# Movebank pull: late data, per-bird scheduling, visibility — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop the Movebank pull dropping late fixes and starving birds of pulls, make stuck birds visible in the portal, and add an operator re-read for past gaps.

**Architecture:** The per-bird pull re-reads a margin behind its GPS cursor. A new fork-owned Redis module holds a schedule entry per bird; the study-level action triggers only birds that are due (due time passed, or Movebank's event count changed) and the per-bird action records its outcome. Birds waiting too long are reported through the portal activity log. A small executable action queues a re-read that the next pull carries out.

**Tech Stack:** Python 3.10, FastAPI action runner (gundi-integration-action-runner template), pydantic v1, redis.asyncio, movebank-client, pytest + pytest-asyncio + pytest-mock.

**Spec:** `docs/superpowers/specs/2026-12-18-pull-late-data-and-scheduling-design.md`. Read it before any task.

## Global Constraints

- Do not edit template-owned files: `app/services/action_runner.py`, `app/services/state.py`, `app/services/action_scheduler.py`, `requirements-base.in`, `requirements-dev.in`.
- The study-level action keeps `@crontab_schedule("*/10 * * * *")`.
- No new dependencies.
- Every new setting is read with `env.<type>(NAME, default)` in `app/settings/integration.py` and documented in the README "Settings" list.
- Setting defaults, verbatim from the spec: `GPS_SETTLING_HOURS=72`, `SETTLING_MAX_EVENTS=5000`, `PULL_RECHECK_INTERVAL_SECONDS=3600`, `PULL_SAFETY_INTERVAL_SECONDS=21600`, `MOVEBANK_PULL_MAX_CONNECTIONS=20`, `STUDY_LISTING_SLOT_WAIT_SECONDS=45`, `OVERDUE_WARNING_HOURS=3`, `PULL_SCHEDULE_ENABLED=true`.
- A Redis failure in the schedule module must never fail or skip a pull.
- Sensor cursors never move backward. No duplicate observations in ER.
- All I/O is async; no blocking calls on the event loop.
- Run tests with `.venv/bin/python -m pytest app` (the venv is uv-managed, no pip).
- Work on a new branch from `main`: `fix/pull-late-data-and-scheduling`. The current branch `chore/shared-type-action-ownership` is unrelated work.

## Review Focus

1. **Schedule Redis is down or returns junk.** Expected: every bird is treated as due, pulls run, one warning is logged. Tests in Task 2 and Task 5.
2. **Movebank's event count is missing, zero, or goes down** (owner deletes events). Expected: the bird is pulled once and the new count is stored, not pulled every tick forever. Test in Task 2.
3. **The same per-bird trigger is delivered twice.** Expected: the second run returns `not_due` without calling Movebank. Test in Task 4.
4. **A bird leaves the study, or the hash holds entries for birds no longer listed.** Expected: the overdue warning names only birds in the current listing. Test in Task 6.
5. **Re-read asked for an id not in the study, or a start in the future.** Expected: nothing is queued for it and the result says so. Tests in Task 7.

---

### Task 0: Gating checks (no code)

Each check can stop the part that depends on it. Report the result to Chris before starting the dependent task; do not pick a fallback yourself.

- [ ] **V1 (gates Task 1): late fixes carry higher event ids.** Needs read credentials for the `EarthRanger_Integrations` Movebank account; ask Chris, and do not write them to any file. With a throwaway script in the session scratchpad, call `MovebankClient.get_individual_events_by_time(study_id="103394406", individual_id="2382023694", timestamp_start=2026-12-07T00:00Z, timestamp_end=2026-12-08T00:00Z, sensor_type_ids=[653])` and print `timestamp, event_id`.
  Pass: the smallest event id among fixes at 07:00–12:00 UTC is greater than the largest among fixes at 13:00–16:00 UTC.
  Fail: stop; the spec's fallback (a seen-id set) replaces the event-id dedup and needs Chris's go-ahead.

- [ ] **V2 (gates Tasks 2, 4, 5): the event count moves promptly.** From prod runner logs (project `cdip-prod1-78ca`, service `movebank-actions-runner`, account `chrisdo@earthranger.com`, read-only), take 10 birds from at least 3 studies over 7 days. For each, list the lines `(N events on record)` and `Processed Movebank data for … events by sensor: {…}`.
  Pass: no pull returns GPS events (sensor 653) while N is unchanged since that bird's previous non-empty pull.
  Fail: stop and report how far the count lagged.
  Already seen for individual 2382023694: count +27 between the 15 Dec and 18 Dec pulls, 27 GPS fixes fetched.

- [ ] **V3 (gates the prod use of Task 7): Gundi drops re-sent observations.** Read `is_duplicate_data` in the cdip repo and confirm it keys on source and recorded time. After Task 7 is on stage, re-read one stage bird for one day and confirm that source's observation count in the stage ER site is unchanged.
  Fail: do not run the re-read on prod.

---

### Task 1: GPS settling re-read

**Files:**
- Modify: `app/settings/integration.py`, `app/actions/handlers.py` (`_query_start_for_sensor` at line 71 and its one call site in `action_pull_events_for_individual`), `README.md` (Settings)
- Test: `app/actions/tests/test_handlers.py`

**Interfaces:**
- Produces: `_query_start_for_sensor(sensor_type_id: int, sensor_start: datetime, minimum_event_id: int, events_per_hour: float = 0.0) -> datetime`; settings `GPS_SETTLING_HOURS: int = 72`, `SETTLING_MAX_EVENTS: int = 5000`.

- [ ] **Step 1: Write the failing tests**

```python
GPS = 653
ACC = 7842954
T = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)

def test_gps_query_rereads_settling_margin():
    assert _query_start_for_sensor(GPS, T, minimum_event_id=10) == T - timedelta(hours=72)

def test_gps_query_not_widened_without_prior_events():
    assert _query_start_for_sensor(GPS, T, minimum_event_id=1) == T

def test_gps_margin_shrinks_for_dense_tags():
    # 3600 events/hour (1 Hz): 5000 events fit in 5000/3600 hours
    start = _query_start_for_sensor(GPS, T, minimum_event_id=10, events_per_hour=3600.0)
    assert start == T - timedelta(hours=5000 / 3600)

def test_gps_margin_full_for_sparse_tags():
    assert _query_start_for_sensor(GPS, T, 10, events_per_hour=2.0) == T - timedelta(hours=72)

def test_accessory_margin_unchanged_by_density():
    assert _query_start_for_sensor(ACC, T, 10, events_per_hour=3600.0) == T - timedelta(hours=12)
```

Also add `test_pull_gps_late_fix_is_fetched_and_sent`, modelled on `test_pull_accessory_query_applies_settling_margin` (line 658): saved GPS cursor at 2026-12-08T14:00Z with `highest_event_id=100`; the mocked client yields one GPS event at 2026-12-08T07:00Z with `event_id=101`. Assert the client was called with `timestamp_start == cursor - 72h` and `minimum_event_id == 101`, one observation was sent, and the saved GPS state is `latest_timestamp == 2026-12-08T14:00Z` (not moved back), `highest_event_id == 101`.

- [ ] **Step 2: Run them; expect FAIL** (`TypeError` on the new argument, and the GPS margin assertions)

Run: `.venv/bin/python -m pytest app/actions/tests/test_handlers.py -k "gps_query or gps_margin or accessory_margin or late_fix" -v`

- [ ] **Step 3: Implement**

Add the two settings. In `_query_start_for_sensor`: accessory behaves exactly as today. GPS (`MOVEBANK_SENSOR_TYPE_LABEL_TO_ID["gps"]`) with `minimum_event_id > 1` returns `sensor_start - margin`, where `margin = GPS_SETTLING_HOURS` hours, reduced to `SETTLING_MAX_EVENTS / events_per_hour` hours when `events_per_hour > 0` and that is smaller. At the call site pass `events_per_hour = (ind.number_of_events or 0) / max(total_seconds / 3600, 1)` using the `total_seconds` the handler already computes. Update the function's docstring; add both settings to the README.

- [ ] **Step 4: Run the whole handler suite; expect PASS**

Run: `.venv/bin/python -m pytest app/actions/tests/test_handlers.py -q`
Existing pull tests that assert an exact GPS `timestamp_start` with a real prior cursor will need their expectation moved back by the margin; change only the expected value.

- [ ] **Step 5: Commit** — `git commit -m "Pull: re-read a settling margin for GPS so late fixes are not skipped"`

---

### Task 2: Schedule storage and due rules

**Files:**
- Create: `app/services/movebank_schedule.py`
- Test: `app/services/tests/test_movebank_schedule.py` (mock Redis the way `test_movebank_connections.py` does)
- Modify: `app/settings/integration.py`, `README.md`

**Interfaces:**
- Produces (all in `app.services.movebank_schedule`):

```python
FETCHED, NOTHING_NEW, NO_SLOT, RATE_LIMITED = "fetched", "nothing_new", "no_slot", "rate_limited"
TIME_BUDGET, NOT_PULLABLE, ERROR, REREAD = "time_budget", "not_pullable", "error", "reread_in_progress"
LEGACY_QUIET_SECONDS = 3600      # "nothing new" interval when the schedule is switched off
NOT_PULLABLE_SECONDS = 3600
SCHEDULE_TTL_SECONDS = 30 * 24 * 3600

@dataclass
class BirdSchedule:
    due_at: float = 0.0
    last_success_at: Optional[float] = None
    events_seen: Optional[int] = None
    last_outcome: Optional[str] = None
    empty_streak: int = 0            # consecutive NOTHING_NEW pulls

@dataclass
class ScheduleSnapshot:
    entries: Dict[str, BirdSchedule]   # individual id -> entry
    waiting: Dict[str, float]          # individual id -> waiting_since (epoch)
    forced: Set[str]                   # individual ids an operator forced due

async def read_schedule(integration_id: str) -> ScheduleSnapshot
async def read_bird(integration_id: str, individual_id: str) -> Tuple[Optional[BirdSchedule], bool]  # (entry, forced)
def is_due(entry: Optional[BirdSchedule], *, now: float, number_of_events: Optional[int],
           forced: bool, schedule_enabled: bool) -> bool
def next_due(outcome: str, *, now: float, schedule_enabled: bool, empty_streak: int = 0,
             rng: Callable[[], float] = random.random) -> float   # empty_streak counts this pull
async def mark_waiting(integration_id: str, individual_ids: Iterable[str], now: float) -> None
async def record_outcome(integration_id: str, individual_id: str, *, previous: Optional[BirdSchedule],
                         outcome: str, now: float, events_seen: Optional[int],
                         clear_waiting: bool, schedule_enabled: bool) -> None
async def force_due(integration_id: str, individual_ids: Iterable[str]) -> None
async def clear_forced(integration_id: str, individual_id: str) -> None
def overdue(snapshot: ScheduleSnapshot, *, listed_ids: Iterable[str], now: float,
            threshold_hours: float) -> List[Tuple[str, float, Optional[str]]]  # (id, hours waiting, last_outcome), longest first
```

- Settings: `PULL_RECHECK_INTERVAL_SECONDS=3600`, `PULL_SAFETY_INTERVAL_SECONDS=21600`, `PULL_SCHEDULE_ENABLED=True` (`env.bool`), `OVERDUE_WARNING_HOURS=3`.

Revised 2026-12-18 after gating check V2 failed (Movebank's event count lags by up to a day for many birds; Chris asked for the hourly check to be configurable): the count is only a bonus trigger, and the due time backs off per bird. `PULL_RECHECK_INTERVAL_SECONDS` is the wait after a pull with data; each consecutive empty pull doubles it, capped at `PULL_SAFETY_INTERVAL_SECONDS` (default sequence 1 h, 2 h, 4 h, 6 h). Setting both to the same value gives a flat check.

Storage decisions (three keys per integration, same Redis and client pattern as `movebank_connections.py`):
- `movebank:schedule:{integration_id}` — hash, field = individual id, value = JSON of `BirdSchedule`. Written only by `record_outcome`.
- `movebank:schedule:waiting:{integration_id}` — hash, field = individual id, value = epoch. `mark_waiting` uses `HSETNX` so it never overwrites an earlier time and never touches an entry a pull is writing. This is where the spec's `waiting_since` lives.
- `movebank:schedule:forced:{integration_id}` — set of individual ids.
- Every write refreshes the key's TTL to `SCHEDULE_TTL_SECONDS`. `read_schedule` reads all three in one pipeline.
- Every async function catches `redis.RedisError`, logs one WARNING and returns the "everything due" answer: an empty snapshot, `(None, False)`, or nothing for writes. A hash value that is not valid JSON for `BirdSchedule` is skipped (that bird has no entry).

Rules:
- `is_due`: `True` when `entry is None`, or `forced`, or `now >= entry.due_at`. When `schedule_enabled`, also `True` when `number_of_events is not None and number_of_events != entry.events_seen`.
- `next_due`, with `jitter = 1 - 0.2 * rng()`:
  - `FETCHED` → `now + PULL_RECHECK_INTERVAL_SECONDS * jitter` when enabled, `now` when not (today a bird with data is tried again next tick).
  - `NOTHING_NEW` → `now + min(PULL_RECHECK_INTERVAL_SECONDS * 2 ** empty_streak, PULL_SAFETY_INTERVAL_SECONDS) * jitter` when enabled, `now + LEGACY_QUIET_SECONDS` when not.
  - `NOT_PULLABLE` → `now + NOT_PULLABLE_SECONDS`; every other outcome → `now`.
- `record_outcome`: `empty_streak` becomes `previous.empty_streak + 1` on `NOTHING_NEW`, `0` on `FETCHED`, and is otherwise unchanged; that new value is what it passes to `next_due`. Writes `due_at = next_due(...)`, `last_outcome = outcome`; `last_success_at = now` only for `FETCHED` and `NOTHING_NEW`, otherwise `previous.last_success_at`; `events_seen` is the argument when it is not `None` and the outcome is `FETCHED` or `NOTHING_NEW`, otherwise `previous.events_seen`. Deletes the waiting field when `clear_waiting`.
- `overdue`: ids in both `listed_ids` and `snapshot.waiting` whose wait is at least `threshold_hours`.

- [ ] **Step 1: Write the failing tests** — one per rule above, with these names and key assertions:

```python
def test_is_due_without_entry():                 # True
def test_is_due_when_time_passed():              # due_at=100, now=100 -> True; now=99 -> False
def test_is_due_when_event_count_changed():      # events_seen=10, number_of_events=11 -> True at now < due_at
def test_is_due_when_event_count_dropped():      # events_seen=10, number_of_events=7 -> True
def test_not_due_when_count_unknown():           # number_of_events=None, now < due_at -> False
def test_switch_off_ignores_event_count():       # schedule_enabled=False, count changed, now < due_at -> False
def test_forced_bird_is_due():                   # forced=True -> True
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
def test_flat_interval_when_recheck_equals_safety(mocker):         # both settings 3600 -> NOTHING_NEW streak 1..5 all give now + 3600
async def test_record_outcome_tracks_empty_streak():                # NOTHING_NEW twice -> streak 1 then 2; then FETCHED -> 0; NO_SLOT leaves it unchanged
async def test_record_outcome_success_stores_count_and_clears_waiting():
async def test_record_outcome_miss_keeps_last_success_and_count():   # NO_SLOT with previous(last_success_at=5, events_seen=10)
async def test_changed_count_is_not_due_again_after_a_successful_pull():  # Review Focus 2: record NOTHING_NEW with events_seen=7, then is_due(..., number_of_events=7) is False
async def test_mark_waiting_does_not_overwrite_earlier_time():       # asserts hsetnx is used
async def test_read_schedule_skips_malformed_entries():
async def test_read_schedule_returns_empty_on_redis_error():         # Review Focus 1; also asserts one WARNING logged
async def test_writes_swallow_redis_errors():                        # record_outcome, mark_waiting, force_due do not raise
def test_overdue_only_lists_birds_in_listing_and_over_threshold():   # Review Focus 4
```

- [ ] **Step 2: Run; expect FAIL** (`ModuleNotFoundError`)

Run: `.venv/bin/python -m pytest app/services/tests/test_movebank_schedule.py -v`

- [ ] **Step 3: Implement the module and settings; document the settings in the README**

- [ ] **Step 4: Run; expect PASS**

- [ ] **Step 5: Commit** — `git commit -m "Add per-bird pull schedule storage and due rules"`

---

### Task 3: Connection slots: lower ceiling for bird pulls, waiting for listings

**Files:**
- Modify: `app/services/movebank_connections.py`, `app/settings/integration.py`, `app/actions/tests/conftest.py` (`mock_connection_slot`), `README.md`
- Test: `app/services/tests/test_movebank_connections.py`

**Interfaces:**
- Produces:

```python
@asynccontextmanager
async def movebank_slot(username: str, *, ttl_seconds: int = 600, ceiling: Optional[int] = None)
# ceiling None -> settings.MOVEBANK_MAX_CONNECTIONS

@asynccontextmanager
async def wait_for_movebank_slot(username: str, *, wait_seconds: float, ttl_seconds: int = 600,
                                 ceiling: Optional[int] = None)
# retries the acquire with a random 1-3 s pause until wait_seconds has elapsed, then raises NoConnectionSlot
```

- Settings: `MOVEBANK_PULL_MAX_CONNECTIONS=20`, `STUDY_LISTING_SLOT_WAIT_SECONDS=45`.

- [ ] **Step 1: Write the failing tests**

```python
async def test_slot_uses_given_ceiling(mock_redis):
    async with movebank_slot("u", ceiling=20): pass
    assert mock_redis.eval.await_args.args[5] == 20          # ARGV[3]

async def test_slot_defaults_to_max_connections(mock_redis):  # args[5] == settings.MOVEBANK_MAX_CONNECTIONS

async def test_wait_for_slot_retries_until_acquired(mock_redis, mocker):
    mock_redis.eval = AsyncMock(side_effect=[0, 0, 1])
    sleep = mocker.patch("app.services.movebank_connections.asyncio.sleep", AsyncMock())
    async with wait_for_movebank_slot("u", wait_seconds=45): pass
    assert mock_redis.eval.await_count == 3 and sleep.await_count == 2
    assert all(1 <= c.args[0] <= 3 for c in sleep.await_args_list)

async def test_wait_for_slot_gives_up_after_deadline(mock_redis, mocker):
    # eval always 0; time.monotonic patched to jump past the deadline -> NoConnectionSlot, slot never released

async def test_wait_for_slot_releases_on_exit(mock_redis):     # zrem awaited once
```

- [ ] **Step 2: Run; expect FAIL**

Run: `.venv/bin/python -m pytest app/services/tests/test_movebank_connections.py -v`

- [ ] **Step 3: Implement.** Share the acquire and release code between the two context managers. In `conftest.py`, make `_noop_slot` accept `**kwargs` and add an equivalent autouse stub for `app.actions.handlers.wait_for_movebank_slot` (it is imported in Task 5; patch with `create=True` until then).

- [ ] **Step 4: Run both suites; expect PASS**

Run: `.venv/bin/python -m pytest app/services/tests/test_movebank_connections.py app/actions/tests -q`

- [ ] **Step 5: Commit** — `git commit -m "Connection slots: optional ceiling and a waiting acquire"`

---

### Task 4: Per-bird pull records its outcome

**Files:**
- Modify: `app/actions/handlers.py` (`action_pull_events_for_individual`, constants at lines 55–58), `app/actions/configurations.py` (`PullEventsForIndividualConfig`), `app/actions/tests/conftest.py`
- Test: `app/actions/tests/test_handlers.py`

**Interfaces:**
- Consumes: everything Task 2 produces; `movebank_slot(..., ceiling=...)` from Task 3.
- Produces: `PullEventsForIndividualConfig.number_of_events_at_trigger: Optional[int] = None`. Result dicts: `{"skipped": "not_due"}`, `{"skipped": "rate_limited", "observations_sent": n}`; the existing shapes are otherwise unchanged.

Behaviour, in the handler's order:
1. First thing: `entry, forced = await movebank_schedule.read_bird(...)`. If `entry` exists and `is_due(entry, now=…, number_of_events=config.number_of_events_at_trigger, forced=forced, schedule_enabled=settings.PULL_SCHEDULE_ENABLED)` is false, return `{"skipped": "not_due"}` with no Movebank call and no schedule write.
2. Remove the quiet flag: delete `QUIET_STATE_ACTION_ID`, `QUIET_PERIOD_SECONDS`, the `get_state` check at the top and the `set_state(... QUIET ...)` in the empty-window branch.
3. Bird fetches use `movebank_slot(auth_config.username, ceiling=settings.MOVEBANK_PULL_MAX_CONNECTIONS)`.
4. Catch `MBRateLimitError` next to the existing `NoConnectionSlot` handler, with the same state-saving behaviour, returning `{"skipped": "rate_limited", "observations_sent": total_observations_sent}`.
5. Both of those skips log at WARNING: `f"Pull skipped for {log_reference}: <no Movebank connection slot | rate limited by Movebank>"`.
6. Exactly one `record_outcome` call on every exit after step 1, per the spec's outcome table:

| Exit | `outcome` | `clear_waiting` | `events_seen` |
|---|---|---|---|
| At least one window sent events and the scan reached now | `FETCHED` | True | `number_of_events_at_trigger` |
| Record cap (`MAXIMUM_RECORDS_PER_INDIVIDUAL`) reached before the scan reached now | `TIME_BUDGET` | True | None |
| Scan reached now with no events at all | `NOTHING_NEW` | True | `number_of_events_at_trigger` |
| "No new data" early return (cursor at now) | `NOTHING_NEW` | True | `number_of_events_at_trigger` |
| `NoConnectionSlot` | `NO_SLOT` | False | None |
| `MBRateLimitError` | `RATE_LIMITED` | False | None |
| Time budget ran out before reaching now | `TIME_BUDGET` | True if any window was sent this run, else False | None |
| No `timestamp_start`, or no supported sensors | `NOT_PULLABLE` | True | None |
| Any other `Exception` | `ERROR` | False | None — then re-raise |

   `asyncio.CancelledError` is not caught and writes nothing. Pass `previous=entry` and `schedule_enabled=settings.PULL_SCHEDULE_ENABLED`.

- [ ] **Step 1: Add an autouse fixture `mock_schedule` to `conftest.py`** that patches `app.actions.handlers.movebank_schedule.read_bird` (returns `(None, False)`), `read_schedule` (empty snapshot), `record_outcome`, `mark_waiting`, `force_due`, `clear_forced` with `AsyncMock`s and returns an object exposing them. Leave `is_due`, `next_due` and `overdue` real.

- [ ] **Step 2: Write the failing tests** (reuse `_sub_action_config`, `_gps_event`, `mock_state_store`)

```python
async def test_pull_records_fetched_with_event_count(...):
    # config number_of_events_at_trigger=120, one GPS event returned
    kw = mock_schedule.record_outcome.await_args.kwargs
    assert (kw["outcome"], kw["clear_waiting"], kw["events_seen"]) == ("fetched", True, 120)

async def test_pull_records_nothing_new_when_window_is_empty(...):      # ("nothing_new", True, 120); no quiet-flag set_state call
async def test_pull_records_no_slot_and_keeps_waiting(...):             # ("no_slot", False, None); result["skipped"] == "no_connection_slot"
async def test_pull_rate_limited_is_a_recorded_skip(...):
    # client raises MBRateLimitError mid-fetch
    assert result["skipped"] == "rate_limited"
    # outcome "rate_limited", clear_waiting False; WARNING log contains "individual:" and the id
async def test_pull_records_error_and_reraises(...):                    # send_observations_to_gundi raises RuntimeError -> raises; outcome "error", clear_waiting False
async def test_pull_time_budget_clears_waiting_only_if_a_window_was_sent(...):   # two cases
async def test_pull_not_pullable_without_timestamp_start(...):          # ("not_pullable", True, None)
async def test_pull_skips_when_not_due(...):                            # Review Focus 3
    mock_schedule.read_bird.return_value = (BirdSchedule(due_at=time.time() + 3600, events_seen=120), False)
    result = await action_pull_events_for_individual(integration=integration,
                 action_config=_sub_action_config(number_of_events_at_trigger=120))
    assert result == {"skipped": "not_due"}
    assert not mock_movebank_client.get_individual_events_by_time.called
    assert not mock_schedule.record_outcome.called
async def test_pull_runs_when_event_count_changed_before_due_time(...): # same entry, trigger count 121 -> fetch happens
async def test_pull_uses_pull_ceiling_for_slots(...):                   # movebank_slot called with ceiling=20
```

Delete `test_pull_events_skips_individual_in_quiet_period` and `test_pull_events_sets_quiet_period_when_window_is_empty` (lines 170, 185); the tests above replace them.

- [ ] **Step 3: Run; expect FAIL**

Run: `.venv/bin/python -m pytest app/actions/tests/test_handlers.py -k "pull" -q`

- [ ] **Step 4: Implement.** Keep the fetch loop as it is; route every return through one small local helper that calls `record_outcome` and returns the result, and wrap the body after step 1 in `try/except Exception` for the `ERROR` row.

- [ ] **Step 5: Run the full suite; expect PASS**

Run: `.venv/bin/python -m pytest app -q`

- [ ] **Step 6: Commit** — `git commit -m "Pull: record each bird's outcome and next due time; drop the quiet flag"`

---

### Task 5: Study-level action triggers only due birds

**Files:**
- Modify: `app/actions/handlers.py` (`action_pull_observations`, imports)
- Test: `app/actions/tests/test_handlers.py`

**Interfaces:**
- Consumes: `read_schedule`, `is_due`, `mark_waiting` (Task 2); `wait_for_movebank_slot` (Task 3); `number_of_events_at_trigger` (Task 4); `trigger_actions(integration_id, action_id, configs)` from `app.services.action_scheduler`.
- Produces: result `{"individuals_found": int, "due": int, "sub_actions_triggered": int, "not_due": int}`; a module-level helper `_due_individuals(individuals, snapshot, *, now: float) -> list` (Task 6 reuses the snapshot read here).

Behaviour:
1. List individuals inside `wait_for_movebank_slot(auth_config.username, wait_seconds=settings.STUDY_LISTING_SLOT_WAIT_SECONDS)` (full ceiling). `NoConnectionSlot` after the wait returns `{"skipped": "no_connection_slot"}` as today.
2. `snapshot = await movebank_schedule.read_schedule(integration_id)`.
3. With `PULL_SCHEDULE_ENABLED` true, due birds are those where `is_due(snapshot.entries.get(i.id), now=…, number_of_events=i.number_of_events, forced=i.id in snapshot.forced, schedule_enabled=True)`. With it false, every bird is triggered (the per-bird guard from Task 4 does the skipping, as the quiet flag did).
4. `await movebank_schedule.mark_waiting(integration_id, [ids of triggered birds], now)`.
5. One `trigger_actions` call with a `PullEventsForIndividualConfig` per triggered bird, each carrying `number_of_events_at_trigger=i.number_of_events`. No call when the list is empty.

- [ ] **Step 1: Write the failing tests**

```python
async def test_study_pull_triggers_only_due_birds(...):
    # three birds A, B, C with number_of_events 10, 20, 30
    # snapshot: A due_at in the past; B due_at in the future, events_seen=20; C due_at in the future, events_seen=29
    assert result == {"individuals_found": 3, "due": 2, "sub_actions_triggered": 2, "not_due": 1}
    configs = mock_trigger_actions.await_args.kwargs["configs"]     # or positional, match the call you write
    assert [c.individual.id for c in configs] == ["A", "C"]
    assert configs[1].number_of_events_at_trigger == 30
    assert mock_schedule.mark_waiting.await_args.args[1] == ["A", "C"]

async def test_study_pull_triggers_bird_without_entry(...)
async def test_study_pull_triggers_forced_bird(...)
async def test_study_pull_triggers_everything_when_schedule_is_empty(...):   # Review Focus 1: read_schedule returned an empty snapshot (its Redis-error answer)
async def test_study_pull_triggers_everything_when_switch_is_off(...):       # PULL_SCHEDULE_ENABLED False, all three triggered
async def test_study_pull_publishes_nothing_when_no_bird_is_due(...):        # trigger_actions not called; counts correct
async def test_study_pull_waits_for_a_listing_slot(...):                     # wait_for_movebank_slot called with wait_seconds=45 and no ceiling
```

Update `test_pull_observations_triggers_subaction_per_individual` (line 36), `..._skips_unparseable_individuals` (59) and `..._skips_on_no_connection_slot` (2438) to patch `trigger_actions` and `wait_for_movebank_slot` in place of `trigger_action` and `movebank_slot`.

- [ ] **Step 2: Run; expect FAIL**

Run: `.venv/bin/python -m pytest app/actions/tests/test_handlers.py -k "study_pull or pull_observations" -v`

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run the full suite; expect PASS** — `.venv/bin/python -m pytest app -q`

- [ ] **Step 5: Commit** — `git commit -m "Study pull: trigger only birds that are due"`

---

### Task 6: Portal warnings for overdue birds and skipped listings

**Files:**
- Modify: `app/actions/handlers.py` (`action_pull_observations`)
- Test: `app/actions/tests/test_handlers.py`

**Interfaces:**
- Consumes: `overdue(...)` (Task 2), the snapshot and individuals from Task 5, `log_action_activity` and `LogLevel` (as imported in `app/services/activity_logger.py`), `state_manager.set_if_absent(integration_id, action_id, *, ttl_seconds)`.
- Produces: throttle keys `OVERDUE_WARNING_ACTION_ID = "pull_overdue_warning"`, `LISTING_SKIPPED_WARNING_ACTION_ID = "pull_listing_skipped_warning"`, both with `ttl_seconds=3600`.

Behaviour:
- After the listing and snapshot read: `late = overdue(snapshot, listed_ids=[i.id for i in individuals], now=…, threshold_hours=settings.OVERDUE_WARNING_HOURS)`. If `late` and `set_if_absent(OVERDUE…)` returns True, call `log_action_activity(integration_id=…, action_id="pull_observations", level=LogLevel.WARNING, title=…, data=…)` with
  - title: `f"{len(late)} individuals have had no completed Movebank pull for over {settings.OVERDUE_WARNING_HOURS} hours"` (singular "1 individual has" for one),
  - data: `{"study_id": …, "total": len(late), "individuals": [{"id", "local_identifier", "hours_waiting" (1 decimal), "last_outcome"}]}`, at most 20, longest wait first.
- When the listing gets no slot after waiting and `set_if_absent(LISTING_SKIPPED…)` returns True: WARNING activity log titled `f"Movebank study {study_id} could not be listed: no connection slot after {settings.STUDY_LISTING_SLOT_WAIT_SECONDS} s"`.
- A failure of `log_action_activity` or `set_if_absent` is logged and does not fail the action.

- [ ] **Step 1: Write the failing tests**

```python
async def test_overdue_birds_are_reported_once_per_hour(...):
    # waiting: A since now-4h, B since now-1h; set_if_absent returns True
    call = mock_log_activity.await_args.kwargs
    assert call["level"] == LogLevel.WARNING
    assert call["title"] == "1 individual has had no completed Movebank pull for over 3 hours"
    assert [i["id"] for i in call["data"]["individuals"]] == ["A"]
async def test_overdue_warning_is_throttled(...):                 # set_if_absent False -> log_action_activity not called
async def test_overdue_warning_ignores_birds_not_in_listing(...): # Review Focus 4: waiting has "GONE" since now-9h, not listed -> no warning
async def test_overdue_warning_lists_at_most_20_and_reports_total(...):   # 25 overdue -> 20 listed, total 25, title says 25
async def test_listing_skip_is_reported(...):                     # title contains "could not be listed" and "45 s"
async def test_warning_failure_does_not_fail_the_pull(...):       # log_action_activity raises -> result still has sub_actions_triggered
```

- [ ] **Step 2: Run; expect FAIL** — `.venv/bin/python -m pytest app/actions/tests/test_handlers.py -k "overdue or listing_skip or warning_failure" -v`

- [ ] **Step 3: Implement**

- [ ] **Step 4: Run the full suite; expect PASS**

- [ ] **Step 5: Commit** — `git commit -m "Study pull: warn in the portal about overdue birds and skipped listings"`

---

### Task 7: Re-read a date range for listed birds

**Files:**
- Modify: `app/actions/configurations.py`, `app/actions/handlers.py`, `README.md` (actions list and the "Shared integration type" section)
- Test: `app/actions/tests/test_handlers.py`, `app/actions/tests/test_configurations.py`

**Interfaces:**
- Consumes: `force_due`, `clear_forced`, `REREAD` (Task 2); the Task 4 outcome helper.
- Produces:

```python
class RereadIndividualsConfig(GenericActionConfiguration, ExecutableActionMixin):
    study_id: str            # same Field title and study reference ui_schema as BackfillConfig
    individual_ids: List[str]  # required, 1 to 50 items, title "Individual IDs"
    start: str               # title "Start date", e.g. 2026-12-01; parsed with dateutil, UTC

REREAD_STATE_ACTION_ID = "reread_request"     # state_manager key per individual; value {"from": "<ISO 8601 UTC>"}

@action_title("(4) Re-read Movebank Data for Individuals")
@activity_logger()
async def action_reread_individuals(integration, action_config: RereadIndividualsConfig) -> dict
# returns {"queued": [ids], "unchanged": [ids], "unknown_individual_ids": [ids]}
```

Operator action behaviour:
- Reject a `start` that does not parse or is not in the past with a `ValueError` naming the field.
- List the study's individuals (same listing call and `wait_for_movebank_slot` as Task 5). Ids not in the listing go to `unknown_individual_ids` and get nothing written.
- For each known id: read any existing request. Write `{"from": start}` if there is none or the new start is earlier (→ `queued`); otherwise leave it (→ `unchanged`). Then `force_due` for all queued ids. No fetching.

Pull behaviour (in `action_pull_events_for_individual`, right after the Task 4 due check):
- If a re-read request exists for the bird, this run does only the re-read, in a separate function `_run_reread(...)`; do not add branches inside the steady-state window loop.
- `_run_reread` scans forward from the request's `from` in windows of the bird's usual size, one request per sensor with `timestamp_start = window start`, `timestamp_end = min(window end, stop_at)` and `minimum_event_id = 1`, where `stop_at` is the earliest saved sensor cursor (or now if the bird has none). It honours the same per-run limits as the steady-state loop (`MAXIMUM_RECORDS_PER_INDIVIDUAL`, the 0.5 × `MAX_ACTION_EXECUTION_TIME` budget, the pull slot ceiling) and sends with `send_observations_to_gundi` in `OBSERVATIONS_BATCH_SIZE` chunks.
- After each window is sent (or found empty), save the request with `from = window end`. When `from >= stop_at`, delete the request and call `clear_forced`.
- It never writes `IndividualState`.
- Outcomes: finished → `record_outcome(outcome=FETCHED, clear_waiting=True, events_seen=None)`; not finished → `REREAD`, `clear_waiting=True`. `NoConnectionSlot`, `MBRateLimitError` and other exceptions are recorded exactly as in Task 4, and the request keeps the progress saved so far.
- Result: `{"reread": "in_progress" | "done", "observations_sent": n}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_reread_config_requires_1_to_50_individuals():         # [] and 51 ids raise ValidationError
def test_reread_action_is_registered_and_not_owned_elsewhere(): # "reread_individuals" in discover_actions(...); extend test_shared_type_contract if it enumerates this runner's actions

async def test_reread_queues_request_and_forces_due(...):
    # listing has ids "1","2"; config individual_ids ["1"], start "2026-12-01"
    assert result == {"queued": ["1"], "unchanged": [], "unknown_individual_ids": []}
    # set_state called with REREAD_STATE_ACTION_ID, {"from": "2026-12-01T00:00:00+00:00"}, source_id="1"
    # force_due awaited with ["1"]
async def test_reread_ignores_unknown_individual(...):          # Review Focus 5: ids ["1","999"] -> "999" in unknown, no set_state for it
async def test_reread_rejects_future_start(...):                # Review Focus 5: raises ValueError, nothing written
async def test_reread_keeps_earlier_existing_request(...):      # existing from 2026-11-15, new 2026-12-01 -> unchanged
async def test_reread_replaces_later_existing_request(...):     # existing from 2026-12-05, new 2026-12-01 -> queued

async def test_pull_runs_pending_reread_instead_of_normal_pull(...):
    # request from 2026-12-01; GPS cursor at 2026-12-14T15:00Z, highest_event_id 500; client yields events with ids 300 and 301 inside the range
    # client called with minimum_event_id=1, timestamp_start=2026-12-01, timestamp_end <= cursor
    # two observations sent; IndividualState never saved; request deleted; clear_forced awaited
    assert result == {"reread": "done", "observations_sent": 2}
async def test_reread_saves_progress_when_record_cap_is_hit(...): # request re-saved with a later "from", not deleted; outcome "reread_in_progress"; result["reread"] == "in_progress"
async def test_reread_overrides_not_due_guard(...):              # entry not due, forced True -> the re-read runs
async def test_reread_keeps_request_when_no_slot(...):           # outcome "no_slot"; request not deleted
```

- [ ] **Step 2: Run; expect FAIL** — `.venv/bin/python -m pytest app/actions/tests -k "reread" -v`

- [ ] **Step 3: Implement the config, the operator action and `_run_reread`.** Document the action in the README, including that it re-sends records Gundi is expected to drop as duplicates (V3).

- [ ] **Step 4: Run the full suite; expect PASS** — `.venv/bin/python -m pytest app -q`

- [ ] **Step 5: Commit** — `git commit -m "Add an operator action to re-read a date range for listed individuals"`

---

### Task 8: Release and remediation (operational; needs Chris)

Pushing a `release-YYYYMMDD` branch deploys to stage then prod. Do not push or deploy without Chris's go-ahead for each step.

- [ ] **Step 1:** Open the PR from `fix/pull-late-data-and-scheduling` to `main`, description referencing GUNDI-6103 and the spec.
- [ ] **Step 2:** After merge and a stage deploy, run V3 on stage.
- [ ] **Step 3:** After the prod deploy, watch runner logs for 24 hours and report these against the spec's "Measurements" table: Movebank 429 count per tick, no-slot skips per tick, completed pulls per hour, number of overdue warnings, and the longest gap between completed pulls for any bird (must stay under 6 hours once the fleet has settled, expected within several hours of deploy). If 429s or skips are not clearly lower after 6 hours, set `PULL_SCHEDULE_ENABLED=false` and report.
- [ ] **Step 4:** Run "(4) Re-read Movebank Data for Individuals" on connection `6e2779e7-baff-4bc9-80bc-1efb25b06b59` with study `103394406`, individual `2382023694`, start `2026-12-01`. When it reports done, compare ER (ncz-vultures) with the client's Movebank export for 1–17 Dec: 198 GPS fixes expected, 147 present before the fix.
- [ ] **Step 5:** Draft the reply for ERCS-9185 and a closing comment for GUNDI-6103 for Chris to review before posting.
