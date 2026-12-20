# Movebank Connect Fail-Fast Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Movebank call that cannot open a connection gives up in about 6 seconds, not about a minute, so it releases its connection slot.

**Architecture:** movebank-client gains one opt-in constructor option that stops its 10-second retry loop for connection failures. The runner's own client subclass turns it on and lowers the transport retries, behind one setting.

**Tech Stack:** Python 3.10, httpx, backoff, respx, pytest. Two repos: `/Users/chrisdo/padas/movebank-client` (poetry) and `/Users/chrisdo/padas/gundi-integration-movebank` (uv-managed venv, pip-compile locks).

**Spec:** `docs/superpowers/specs/2026-12-19-movebank-connect-fail-fast-design.md` (in the runner repo)

## Global Constraints

- The client's defaults do not change: with no new option passed, 1.3.3 behaves exactly as 1.3.2.
- The exception a caller sees for a connection failure is the original httpx exception, unchanged in type (`httpx.ConnectTimeout`, `httpx.ConnectError`).
- Read timeouts, 5xx responses and 429 responses keep today's retries, with the option on or off.
- The POST calls (`post_permissions`, `post_tag_data`) are not touched.
- Runner: do not edit template-owned files (`app/services/action_runner.py`, `state.py`, `action_scheduler.py`, `activity_logger.py`, `requirements-base.in`, `requirements-dev.in`, `app/conftest.py`, CI workflows).
- Runner: no handler changes; the eight `client.MovebankClient(...)` calls stay as they are.
- Runner tests: `.venv/bin/python -m pytest app -q`. Client tests: `venv/bin/python -m pytest tests -q` in the client repo.
- Commit trailer: `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`.
- Commit, push, open PRs and publish only when Chris asks. Publishing 1.3.3 to PyPI is Chris's step.

## Review Focus

- A connection failure with the option off must not be swallowed or re-typed: the runner's template classifies `httpx.TransportError` as "could not reach the provider" (Task 1 test asserts the type).
- A marked exception must not leak state: the mark is on the exception instance, never on the client (Task 1: two calls in a row on one client, the second a read timeout, is still retried).
- A caller's explicit `max_http_retries` or `retry_connect_failures` must win over the runner's defaults (Task 2 test).
- With the runner setting off, the subclass must pass neither option, so the client's own defaults apply (Task 2 test).
- `httpx.PoolTimeout` is not a connection failure for this purpose and keeps today's retries (Task 1 test).

---

### Task 1: movebank-client 1.3.3, option `retry_connect_failures`

Repo: `/Users/chrisdo/padas/movebank-client`. Branch `feat/connect-fail-fast` from `main`.

**Files:**
- Modify: `movebank_client/client.py` (`MovebankClient.__init__`, the `backoff.on_exception` decorator on `_call_api`, `_call_api`)
- Modify: `pyproject.toml` (version `1.3.2` to `1.3.3`)
- Modify: `README.md` (document the option, if the README lists constructor options)
- Test: `tests/client/test_connect_failures.py` (new)

**Interfaces:**
- Produces: `MovebankClient(..., retry_connect_failures: bool = True)`, stored as `self.retry_connect_failures`. Existing option `max_http_retries: int` (default 5) is unchanged and is what `AsyncHTTPTransport(retries=...)` receives.

- [ ] **Step 1: Write the failing tests** in `tests/client/test_connect_failures.py`

The retry loop pauses 10 s between tries; every test replaces `asyncio.sleep` so nothing waits:

```python
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from movebank_client import MovebankClient


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())


@pytest.fixture
def fail_fast_client(client_settings):
    return MovebankClient(**{**client_settings, "retry_connect_failures": False})


async def _list_individuals(client, side_effect):
    async with respx.mock(assert_all_called=False) as api:
        route = api.get(client.direct_read_endpoint).mock(side_effect=side_effect)
        async with client as c:
            try:
                await c.get_individuals_by_study(study_id=1)
            except Exception as exc:
                return route.call_count, exc
        return route.call_count, None
```

Tests, each `@pytest.mark.asyncio`:

- `test_default_retries_a_connect_timeout`: `movebank_client`, side effect `httpx.ConnectTimeout("")` → `call_count == 3`, exception is `httpx.ConnectTimeout`.
- `test_fail_fast_does_not_retry_a_connect_timeout`: `fail_fast_client`, `httpx.ConnectTimeout("")` → `call_count == 1`, `type(exc) is httpx.ConnectTimeout`.
- `test_fail_fast_does_not_retry_a_connect_error`: `fail_fast_client`, `httpx.ConnectError("")` → `call_count == 1`, `type(exc) is httpx.ConnectError`.
- `test_fail_fast_still_retries_a_read_timeout`: `fail_fast_client`, `httpx.ReadTimeout("")` → `call_count == 3`.
- `test_fail_fast_still_retries_a_pool_timeout`: `fail_fast_client`, `httpx.PoolTimeout("")` → `call_count == 3`.
- `test_fail_fast_still_retries_a_server_error`: `fail_fast_client`, `httpx.Response(500)` → `call_count == 3`, exception is `httpx.HTTPStatusError`.
- `test_fail_fast_still_follows_rate_limit_retries`: `fail_fast_client`, three `httpx.Response(429, headers={"Retry-After": "0"})` → `call_count == 3`, exception is `MBRateLimitError`.
- `test_fail_fast_mark_does_not_carry_over_to_the_next_call`: one `fail_fast_client`; first call `httpx.ConnectTimeout("")` (1 call), second call on the same client `httpx.ReadTimeout("")` → 3 calls.
- `test_option_defaults_to_retrying`: `MovebankClient(**client_settings).retry_connect_failures is True`.
- `test_max_http_retries_reaches_the_transport`: `MovebankClient(**{**client_settings, "max_http_retries": 1})._session._transport._pool._retries == 1`.

- [ ] **Step 2: Run them to verify they fail**

Run: `venv/bin/python -m pytest tests/client/test_connect_failures.py -q`
Expected: the three `fail_fast_does_not_retry`/`mark_does_not_carry_over` tests and `test_option_defaults_to_retrying` FAIL (3 calls where 1 is expected; no attribute `retry_connect_failures`). The others pass already.

- [ ] **Step 3: Implement**

- `__init__`: `self.retry_connect_failures = kwargs.get("retry_connect_failures", True)`.
- Module-level `_is_marked_no_retry(exc) -> bool` returning `getattr(exc, "_mb_no_retry", False)`; pass it as `giveup=` to the existing `backoff.on_exception(...)` on `_call_api`. Nothing else in the decorator changes.
- `_call_api`: wrap the `self._session.get(...)` call; on `(httpx.ConnectTimeout, httpx.ConnectError)` with `self.retry_connect_failures` false, set `exc._mb_no_retry = True` and re-raise the same exception with a bare `raise`.
- `pyproject.toml`: version `1.3.3`.
- README: one line for the option where constructor options are described; skip if there is no such list.

- [ ] **Step 4: Run the whole client suite**

Run: `venv/bin/python -m pytest tests -q`
Expected: all pass, no test takes seconds (nothing really sleeps in the new file).

- [ ] **Step 5: Commit** (when asked)

```bash
git add movebank_client/client.py pyproject.toml README.md tests/client/test_connect_failures.py
git commit -m "feat: option to not retry connection failures (1.3.3)"
```

**Stop here.** Task 2's lock files need 1.3.3 on PyPI. Chris merges the client PR and publishes the GitHub release. Until then Task 2 can be developed against the local checkout (`uv pip install --python .venv/bin/python -e /Users/chrisdo/padas/movebank-client`), but its locks cannot be compiled.

---

### Task 2: runner uses fail-fast behind `MOVEBANK_CONNECT_FAIL_FAST`

Repo: `/Users/chrisdo/padas/gundi-integration-movebank`. Branch `fix/movebank-connect-fail-fast` (exists, from `main`).

**Files:**
- Modify: `app/settings/integration.py` (after `PULL_SLOT_WAIT_SECONDS`)
- Modify: `app/actions/client.py` (`MovebankClient.__init__`)
- Modify: `requirements.in` (`movebank-client~=1.3.3`), then `requirements.txt` and `requirements-dev.txt` by pip-compile
- Modify: `README.md` (Settings list)
- Test: `app/actions/tests/test_client.py`

**Interfaces:**
- Consumes: `MovebankClient(retry_connect_failures: bool, max_http_retries: int)` from Task 1.
- Produces: `settings.MOVEBANK_CONNECT_FAIL_FAST` (bool, env `MOVEBANK_CONNECT_FAIL_FAST`, default `True`); module constant `CONNECT_RETRIES_WHEN_FAILING_FAST = 1` in `app/actions/client.py`.

- [ ] **Step 1: Write the failing tests** in `app/actions/tests/test_client.py`

```python
def _built(mocker, setting, **kwargs):
    mocker.patch("app.actions.client.settings.MOVEBANK_CONNECT_FAIL_FAST", setting)
    return MovebankClient(base_url="https://x", username="u", password="p", **kwargs)


def test_client_fails_fast_on_connection_failures_by_default(mocker):
    c = _built(mocker, True)
    assert c.retry_connect_failures is False
    assert c.max_retries == 1


def test_client_keeps_the_library_defaults_when_fail_fast_is_off(mocker):
    c = _built(mocker, False)
    assert c.retry_connect_failures is True
    assert c.max_retries == _MovebankClient.DEFAULT_CONNECTION_RETRIES


def test_client_keeps_a_callers_own_retry_options(mocker):
    c = _built(mocker, True, retry_connect_failures=True, max_http_retries=4)
    assert c.retry_connect_failures is True
    assert c.max_retries == 4
```

If `app/actions/client.py` does not import `settings` yet, the patch target is created by Step 3's import (`from app import settings`).

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest app/actions/tests/test_client.py -q -k "fails_fast or library_defaults or callers_own"`
Expected: FAIL (no `MOVEBANK_CONNECT_FAIL_FAST`; no attribute `retry_connect_failures` until 1.3.3 is installed).

- [ ] **Step 3: Implement**

- `app/settings/integration.py`: `MOVEBANK_CONNECT_FAIL_FAST = env.bool("MOVEBANK_CONNECT_FAIL_FAST", True)` with a comment: what it does, and that `false` restores the client's own retries (about a minute per call that cannot connect).
- `app/actions/client.py`, in `MovebankClient.__init__` before `super().__init__`: when `settings.MOVEBANK_CONNECT_FAIL_FAST`, `kwargs.setdefault("retry_connect_failures", False)` and `kwargs.setdefault("max_http_retries", CONNECT_RETRIES_WHEN_FAILING_FAST)`. Extend the class docstring by one sentence.
- `requirements.in`: `movebank-client~=1.3.3`.
- Locks (needs 1.3.3 on PyPI):

```bash
pip-compile --output-file=requirements.txt requirements-base.in requirements.in
pip-compile --output-file=requirements-dev.txt requirements-dev.in requirements-test.in
```

- README Settings list, after `PULL_SLOT_WAIT_SECONDS`: `MOVEBANK_CONNECT_FAIL_FAST` (default true), one or two lines.

- [ ] **Step 4: Run the whole runner suite**

Run: `.venv/bin/python -m pytest app -q`
Expected: all pass (1,104 passed and 20 skipped before this task, plus the 3 new tests).

- [ ] **Step 5: Commit** (when asked)

```bash
git add app/settings/integration.py app/actions/client.py app/actions/tests/test_client.py requirements.in requirements.txt requirements-dev.txt README.md docs/superpowers
git commit -m "Movebank client: fail fast when a connection cannot be opened"
```

---

## After the code

Each needs Chris's go-ahead:

1. Release the runner as usual; no re-registration (no action type changes).
2. Measure after deploy, against the cycles of 19 Dec: connection-timeout give-ups per cycle, and the time from a call's first connection failure to its give-up (expected about 6 s).
3. Rollback without a release: `MOVEBANK_CONNECT_FAIL_FAST=false` in the infra repo.
