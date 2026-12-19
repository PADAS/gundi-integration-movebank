# Pull Slot Wait Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A per-bird Movebank pull waits up to 30 seconds (one budget per run) for a connection slot before skipping, and only one pull per bird runs at a time.

**Architecture:** `wait_for_movebank_slot` learns to draw its waiting time from a shared `SlotWaitBudget`, so several queries in one run share one allowance. The regular pull and the re-read create one budget per run and take their slots through it. A per-bird Redis marker, set after the due check and removed on every exit, turns a second concurrent pull into a recorded-nothing skip.

**Tech Stack:** Python 3, asyncio, redis.asyncio, pytest with pytest-asyncio and pytest-mock. Run tests with `.venv/bin/python -m pytest app -q`.

**Spec:** `docs/superpowers/specs/2026-12-19-pull-slot-wait-design.md`

## Global Constraints

- Setting name and default: `PULL_SLOT_WAIT_SECONDS`, default `30`. Zero (or a negative value) means skip at once, as today.
- Pull slot ceiling is unchanged: `settings.MOVEBANK_PULL_MAX_CONNECTIONS`.
- A run whose budget runs out ends exactly as a no-slot skip does today: same log line, same result dict, same schedule outcome (`movebank_schedule.NO_SLOT`, `clear_waiting=False`), progress so far kept.
- Marker: `state_manager.set_if_absent(integration_id, "pull_in_flight", ttl_seconds=660, source_id=<individual id>)`. A bird whose marker is set returns `{"skipped": "already_running"}`, records no schedule outcome and leaves the waiting mark alone.
- A Redis failure when setting or removing the marker never stops or fails a pull.
- Not changed: the cron, the study listing and its 45-second wait, the backfill, reference lookups, how many birds a listing triggers.
- Do not edit template-owned files: `app/services/action_runner.py`, `app/services/state.py`, `app/services/action_scheduler.py`, `app/services/activity_logger.py`, `requirements-base.in`, `requirements-dev.in`, `app/conftest.py`, CI workflows.
- No new dependencies.
- Commit trailer: `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.

## Review Focus

1. A pull is cancelled (runner deadline, instance shutdown) while waiting for a slot: no slot is left taken, and the marker is removed. Tests in Task 1 and Task 3.
2. A queued re-read meets `already_running`: the re-read request and the forced flag stay queued for the next run. Test in Task 3.
3. `PULL_SLOT_WAIT_SECONDS` is negative or zero: one attempt, no sleep. Test in Task 1.
4. The marker is left behind by a crashed run: the bird skips as `already_running` until the marker expires, and its waiting mark is kept so the overdue warning still counts it. Test in Task 3.
5. The schedule is switched off (`PULL_SCHEDULE_ENABLED` false), so every bird is triggered every tick: the marker still applies. Test in Task 3.

## Files

| File | Change |
|---|---|
| `app/settings/integration.py` | Add `PULL_SLOT_WAIT_SECONDS`. |
| `app/services/movebank_connections.py` | Add `SlotWaitBudget`; `wait_for_movebank_slot` accepts `budget`. |
| `app/services/tests/test_movebank_connections.py` | Budget tests. |
| `app/actions/handlers.py` | Pull and re-read take slots through a per-run budget; per-bird marker. |
| `app/actions/tests/test_handlers.py` | Wait and marker tests; update patches of the slot helper for pull and re-read tests. |
| `README.md` | New setting; pull waits before skipping; one pull per bird. |

---

### Task 1: A shared wait budget for connection slots

**Files:**
- Modify: `app/settings/integration.py` (next to `STUDY_LISTING_SLOT_WAIT_SECONDS`)
- Modify: `app/services/movebank_connections.py`
- Test: `app/services/tests/test_movebank_connections.py`

**Interfaces:**
- Produces:
  - `settings.PULL_SLOT_WAIT_SECONDS: int` (env, default 30).
  - `class SlotWaitBudget` with `__init__(self, seconds: float)` and property `remaining -> float` (never below 0; a negative `seconds` reads as 0).
  - `wait_for_movebank_slot(username, *, wait_seconds: Optional[float] = None, budget: Optional[SlotWaitBudget] = None, ttl_seconds=600, ceiling=None)`. Exactly one of `wait_seconds` and `budget` is given; anything else raises `ValueError`. With `budget`, the wait lasts at most `budget.remaining`, and the time spent waiting (acquired or not) is taken off the budget. Time spent holding the slot is not.

- [ ] **Step 1: Write the failing tests**

Use the existing `mock_redis` fixture and the clock-patching style of `test_wait_for_slot_gives_up_after_deadline`.

```python
def test_budget_never_negative():
    assert SlotWaitBudget(-5).remaining == 0
    assert SlotWaitBudget(30).remaining == 30

async def test_wait_with_budget_deducts_time_waited(mock_redis, mocker):
    # eval: busy, busy, acquired; monotonic advances 20 s across the wait
    budget = SlotWaitBudget(30)
    async with wait_for_movebank_slot("u", budget=budget):
        pass
    assert budget.remaining == pytest.approx(10)

async def test_wait_with_budget_does_not_charge_time_holding_the_slot(mock_redis, mocker):
    # acquired on the first try; clock advances 40 s inside the block
    assert budget.remaining == pytest.approx(30)

async def test_wait_with_spent_budget_tries_once_and_skips(mock_redis, mocker):
    # eval always 0, SlotWaitBudget(0)
    # raises NoConnectionSlot; eval awaited once; asyncio.sleep never awaited

async def test_wait_with_budget_exhausts_it_on_failure(mock_redis, mocker):
    # eval always 0, SlotWaitBudget(30), clock runs past 30 s
    # raises NoConnectionSlot; budget.remaining == 0

async def test_cancelled_while_waiting_takes_no_slot(mock_redis, mocker):
    # asyncio.sleep raises CancelledError on first call
    # CancelledError propagates; mock_redis.zrem not awaited; eval never returned 1

async def test_wait_requires_exactly_one_of_wait_seconds_and_budget(mock_redis):
    # neither, and both -> ValueError
```

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m pytest app/services/tests/test_movebank_connections.py -q`
Expected: the new tests fail (`SlotWaitBudget` not defined).

- [ ] **Step 3: Add the setting**

`PULL_SLOT_WAIT_SECONDS = env.int("PULL_SLOT_WAIT_SECONDS", 30)` with a one-line comment: how long one bird pull may wait in total for connection slots; 0 skips at once.

- [ ] **Step 4: Implement `SlotWaitBudget` and the `budget` parameter**

The budget measures waiting with `time.monotonic()`. Deduct in a `finally` around the acquire loop so a cancelled or failed wait is charged too. The existing `wait_seconds` behaviour and its tests stay as they are.

- [ ] **Step 5: Run the file's tests**

Run: `.venv/bin/python -m pytest app/services/tests/test_movebank_connections.py -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add app/settings/integration.py app/services/movebank_connections.py app/services/tests/test_movebank_connections.py
git commit -m "Connection slots: a wait budget shared by several acquisitions"
```

---

### Task 2: The pull and the re-read wait for a slot

**Files:**
- Modify: `app/actions/handlers.py` (the per-sensor fetch in `action_pull_events_for_individual`; `_fetch_sensor` in `_run_reread`)
- Modify: `README.md` (Settings list; the text that says a pull skips when no slot is free)
- Test: `app/actions/tests/test_handlers.py`

**Interfaces:**
- Consumes: `SlotWaitBudget`, `wait_for_movebank_slot(..., budget=...)`, `settings.PULL_SLOT_WAIT_SECONDS` from Task 1.
- Produces: nothing later tasks call. Task 3 relies on the run still ending through `finish(...)` on a no-slot skip.

Decisions:
- One `SlotWaitBudget(settings.PULL_SLOT_WAIT_SECONDS)` is created per run of `action_pull_events_for_individual`, before the re-read check, and the same object is used by the re-read (pass it into `_run_reread`) and by every query of the regular pull.
- Both call sites use `wait_for_movebank_slot(auth_config.username, budget=..., ceiling=settings.MOVEBANK_PULL_MAX_CONNECTIONS)`. Neither calls `movebank_slot` any more. The backfill, the reference lookups and the listing are untouched.
- The `except NoConnectionSlot` blocks are unchanged.
- Existing tests that patch `app.actions.handlers.movebank_slot` for the regular pull or the re-read now patch `app.actions.handlers.wait_for_movebank_slot`. Tests for the backfill and lookups keep patching `movebank_slot`. Tests that patch `wait_for_movebank_slot` for the listing must still pass; where one test exercises both the listing and a bird pull, the fake accepts both `wait_seconds` and `budget`.

- [ ] **Step 1: Write the failing tests**

Model them on `test_pull_events_skips_on_no_connection_slot` (same fixtures, `_sub_action_config()`).

```python
async def test_pull_takes_its_slot_through_the_run_budget(...):
    # fake wait_for_movebank_slot records its kwargs and yields
    # every call got the same SlotWaitBudget object, built from PULL_SLOT_WAIT_SECONDS,
    # and ceiling == settings.MOVEBANK_PULL_MAX_CONNECTIONS; no call passed wait_seconds

async def test_pull_completes_when_a_slot_frees_within_the_budget(...):
    # real wait_for_movebank_slot, Redis eval: 0, 0, then 1; asyncio.sleep patched
    # result has no "skipped" key; observations were sent

async def test_pull_skips_when_the_budget_runs_out(...):
    # fake raises NoConnectionSlot
    # result["skipped"] == "no_connection_slot"; record_outcome called once with
    # outcome NO_SLOT and clear_waiting False; warning "Pull skipped for ...: no Movebank connection slot"

async def test_pull_with_zero_wait_skips_without_sleeping(...):
    # settings.PULL_SLOT_WAIT_SECONDS = 0, real helper, eval returns 0
    # skipped as above; asyncio.sleep in movebank_connections never awaited

async def test_reread_shares_the_run_budget_and_pauses_when_it_runs_out(...):
    # queued re-read; fake raises NoConnectionSlot
    # result == {"skipped": "no_connection_slot", "reread": "in_progress", "observations_sent": 0}
    # the re-read request is still stored
```

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m pytest app/actions/tests/test_handlers.py -q -k "budget or zero_wait or within_the_budget"`
Expected: fail (handlers still call `movebank_slot`).

- [ ] **Step 3: Switch the two call sites and thread the budget through**

- [ ] **Step 4: Update the existing tests' patches as decided above**

- [ ] **Step 5: Update `README.md`**

Add under Settings: `PULL_SLOT_WAIT_SECONDS` (default 30): how long one bird pull, across all its queries, waits for a free connection slot before skipping; 0 skips at once. Change the sentence describing a no-slot skip to say the pull waits that long first.

- [ ] **Step 6: Run the whole suite**

Run: `.venv/bin/python -m pytest app -q`
Expected: all pass (1048 passed, 19 skipped before this plan, plus the new tests).

- [ ] **Step 7: Commit**

```bash
git add app/actions/handlers.py app/actions/tests/test_handlers.py README.md
git commit -m "Pull and re-read: wait briefly for a connection slot, one budget per run"
```

---

### Task 3: One pull per bird at a time

**Files:**
- Modify: `app/actions/handlers.py` (`action_pull_events_for_individual`)
- Modify: `README.md`
- Test: `app/actions/tests/test_handlers.py`

**Interfaces:**
- Consumes: `state_manager.set_if_absent(integration_id, action_id, *, ttl_seconds, source_id) -> bool` and `state_manager.delete_state(integration_id, action_id, source_id)` (existing, template-owned, not edited).
- Produces: module constants `PULL_IN_FLIGHT_ACTION_ID = "pull_in_flight"` and `PULL_IN_FLIGHT_TTL_SECONDS = 660`.

Decisions:
- Order in the action: due check first (a not-due bird returns `not_due` as today, without touching the marker), then the marker, then everything else.
- `set_if_absent` returns False: log at INFO and return `{"skipped": "already_running"}`. Do not call `finish`, `record_outcome` or `clear_waiting`, and do not read or settle a queued re-read.
- `set_if_absent` raises: log a warning and run the pull without a marker. Nothing is removed afterwards.
- The run that set the marker removes it on every exit: result, skip, error, cancellation. Removal failing is logged and swallowed. Removal must still happen when the task is being cancelled.
- Moving the body after the marker into a private coroutine is fine if it keeps the diff readable.

- [ ] **Step 1: Write the failing tests**

```python
async def test_second_pull_of_a_bird_is_skipped_as_already_running(...):
    # set_if_absent -> False
    # result == {"skipped": "already_running"}; record_outcome, clear_waiting,
    # send_observations_to_gundi and the Movebank client are never called

async def test_marker_set_with_ttl_and_removed_after_a_pull(...):
    # set_if_absent called with (integration_id, "pull_in_flight", ttl_seconds=660, source_id=ind.id)
    # delete_state called once with the same key after a completed pull

async def test_marker_removed_after_no_slot_skip_error_and_cancellation(...):
    # three cases: NoConnectionSlot skip; fetch raises RuntimeError (re-raised);
    # fetch raises asyncio.CancelledError (re-raised). delete_state called once in each

async def test_not_due_bird_does_not_touch_the_marker(...):
    # result == {"skipped": "not_due"}; set_if_absent never called

async def test_redis_error_setting_the_marker_does_not_stop_the_pull(...):
    # set_if_absent raises ConnectionError
    # pull completes and sends; delete_state not called

async def test_error_removing_the_marker_does_not_fail_the_pull(...):
    # delete_state raises ConnectionError; result is the normal pull result

async def test_already_running_keeps_a_queued_reread(...):
    # re-read queued and bird forced; set_if_absent -> False
    # read_reread still returns the request; the forced flag is still set

async def test_already_running_keeps_the_waiting_mark(...):
    # stale marker (set_if_absent -> False), waiting mark present
    # waiting mark unchanged, so movebank_schedule.overdue still reports the bird

async def test_marker_applies_with_the_schedule_switched_off(...):
    # settings.PULL_SCHEDULE_ENABLED = False; set_if_absent -> False
    # result == {"skipped": "already_running"}
```

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/python -m pytest app/actions/tests/test_handlers.py -q -k "already_running or marker"`
Expected: fail.

- [ ] **Step 3: Implement the marker in `action_pull_events_for_individual`**

- [ ] **Step 4: Update `README.md`**

One short paragraph where the pull is described: only one pull per bird runs at a time; a second one skips as `already_running`; the marker expires after 11 minutes if a run dies.

- [ ] **Step 5: Run the whole suite**

Run: `.venv/bin/python -m pytest app -q`
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add app/actions/handlers.py app/actions/tests/test_handlers.py README.md
git commit -m "Pull: one run per bird at a time, guarded by an expiring marker"
```

---

## After the code (not part of this plan's tasks)

These need Chris's go-ahead and are listed so they are not forgotten:

- Before deploy, measure from production logs how many listings are lost per cycle to no slot and to Cloud Run refusals (the baseline the spec asks for).
- Raise the Cloud Run instance limit for `movebank-actions-runner` in the infra repo alongside the release.
- After deploy, compare 12 hours with the 19 December baseline in the spec's table.
