# Retire Unreachable Instances Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** an instance that cannot reach Movebank while others can shuts itself down.

**Architecture:** a small state module records Movebank answers and connection failures per process and a fleet-wide Redis key; the runner's `MovebankClient._call_api` reports to it.

**Tech Stack:** Python 3.10, httpx, redis.asyncio, pytest.

**Spec:** `docs/superpowers/specs/2026-12-20-retire-unreachable-instances-design.md`

## Global Constraints

- Do not edit template-owned files (`app/main.py`, `app/services/action_runner.py`, `state.py`, `action_scheduler.py`, `activity_logger.py`, `app/conftest.py`).
- Redis key `movebank:reachable`, expiry 120 s, at most one write per 10 s per instance.
- Thresholds: 5 failed calls, 30 s since the first, fleet key present, no answer ever.
- A Redis error never fails a Movebank call.

## Review Focus

- A healthy instance during a full Movebank outage must not retire (fleet key expired).
- An instance that had one answer, then only connection failures, must not retire.
- Redis down while failing to connect: no retirement, the original httpx error still reaches the caller.
- Retirement must signal once, not once per concurrent failing call.
- An answer that is an error (429 give-up, 403, 500) counts as reachable.

### Task 1: `app/services/movebank_reachability.py`

**Files:** create `app/services/movebank_reachability.py`, `app/services/tests/test_movebank_reachability.py`; modify `app/settings/integration.py`.

**Interfaces — produces:**
- `async def record_answer() -> None`
- `async def record_connect_failure() -> bool` (True when it signalled retirement)
- `def reset() -> None` (tests)
- constants `FLEET_KEY = "movebank:reachable"`, `FLEET_KEY_TTL_SECONDS = 120`, `FLEET_WRITE_INTERVAL_SECONDS = 10`, `MIN_FAILED_CALLS = 5`, `MIN_FAILING_SECONDS = 30`
- `settings.MOVEBANK_RETIRE_UNREACHABLE_INSTANCES` (bool, default True)

Tests (fake Redis object with `set`/`exists`, patched `time.monotonic`, patched `os.kill`):
retires after 5 failures over 30 s with the fleet key present; not before 5; not before 30 s; not without the fleet key; never after an answer; not when the setting is off; Redis `exists` raising → False, no signal; signals once across repeated calls; `record_answer` writes the key with `ex=120` and throttles to one write per 10 s; `record_answer` swallows a Redis error.

### Task 2: report from `MovebankClient._call_api`

**Files:** modify `app/actions/client.py`, `app/actions/tests/test_client.py`, `README.md`.

Override `_call_api(self, *args, **kwargs)`: await the parent's; on `httpx.ConnectTimeout`/`httpx.ConnectError` call `record_connect_failure()` and re-raise; on any other `httpx.TransportError` re-raise without recording; on any other exception call `record_answer()` and re-raise; on return call `record_answer()`.

Tests: a returned response records an answer; `MBRateLimitError` records an answer and still raises; `ConnectTimeout` records a failure and still raises; `ReadTimeout` records neither.

README Settings: `MOVEBANK_RETIRE_UNREACHABLE_INSTANCES` (default true).

Run `.venv/bin/python -m pytest app -q`; expected: all pass (1,110 passed, 20 skipped before).
