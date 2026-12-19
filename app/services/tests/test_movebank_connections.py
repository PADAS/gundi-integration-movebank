import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import movebank_connections
from app.services.movebank_connections import (
    NoConnectionSlot,
    SlotWaitBudget,
    connection_key,
    movebank_slot,
    wait_for_movebank_slot,
)
from app import settings


def test_connection_key_hashes_username():
    key = connection_key("gundi_user")
    assert key.startswith("movebank:connections:")
    # Plaintext username must not appear in the key.
    assert "gundi_user" not in key
    # Stable and same-length for any username.
    assert key == connection_key("gundi_user")
    assert len(connection_key("a")) == len(connection_key("a-much-longer-name"))


@pytest.fixture
def mock_redis(mocker):
    # Reset singleton before each test so the mock can intercept client creation
    movebank_connections._shared_client = None

    client = MagicMock()
    client.eval = AsyncMock(return_value=1)      # acquired by default
    client.zrem = AsyncMock(return_value=1)
    redis_module = MagicMock()
    redis_module.Redis.return_value = client
    mocker.patch("app.services.movebank_connections.redis", redis_module)

    # Clean up after test
    yield client
    movebank_connections._shared_client = None


@pytest.mark.asyncio
async def test_movebank_slot_acquires_and_releases(mock_redis):
    async with movebank_slot("gundi_user"):
        pass
    assert mock_redis.eval.await_count == 1      # acquire
    assert mock_redis.zrem.await_count == 1      # release


@pytest.mark.asyncio
async def test_movebank_slot_raises_when_full(mock_redis):
    mock_redis.eval = AsyncMock(return_value=0)  # at capacity
    with pytest.raises(NoConnectionSlot):
        async with movebank_slot("gundi_user"):
            pass
    # Nothing acquired, so nothing released.
    assert mock_redis.zrem.await_count == 0


@pytest.mark.asyncio
async def test_movebank_slot_releases_on_exception(mock_redis):
    with pytest.raises(ValueError):
        async with movebank_slot("gundi_user"):
            raise ValueError("boom")
    assert mock_redis.zrem.await_count == 1      # released despite the error


@pytest.mark.asyncio
async def test_slot_uses_given_ceiling(mock_redis):
    async with movebank_slot("u", ceiling=20):
        pass
    assert mock_redis.eval.await_args.args[5] == 20  # ARGV[3]


@pytest.mark.asyncio
async def test_slot_defaults_to_max_connections(mock_redis):
    async with movebank_slot("u"):
        pass
    assert mock_redis.eval.await_args.args[5] == settings.MOVEBANK_MAX_CONNECTIONS


@pytest.mark.asyncio
async def test_wait_for_slot_retries_until_acquired(mock_redis, mocker):
    mock_redis.eval = AsyncMock(side_effect=[0, 0, 1])
    sleep = mocker.patch("app.services.movebank_connections.asyncio.sleep", AsyncMock())
    async with wait_for_movebank_slot("u", wait_seconds=45):
        pass
    assert mock_redis.eval.await_count == 3
    assert sleep.await_count == 2
    assert all(1 <= c.args[0] <= 3 for c in sleep.await_args_list)


@pytest.mark.asyncio
async def test_wait_for_slot_gives_up_after_deadline(mock_redis, mocker):
    mock_redis.eval = AsyncMock(return_value=0)
    mocker.patch("app.services.movebank_connections.asyncio.sleep", AsyncMock())
    clock = iter([0.0, 10.0, 50.0, 100.0, 200.0])
    mocker.patch("app.services.movebank_connections.time.monotonic", side_effect=lambda: next(clock))
    with pytest.raises(NoConnectionSlot):
        async with wait_for_movebank_slot("u", wait_seconds=45):
            pass
    assert mock_redis.zrem.await_count == 0


@pytest.mark.asyncio
async def test_wait_for_slot_releases_on_exit(mock_redis):
    async with wait_for_movebank_slot("u", wait_seconds=45):
        pass
    assert mock_redis.zrem.await_count == 1


@pytest.mark.asyncio
async def test_slot_ceiling_never_exceeds_max_connections(mocker, mock_redis):
    mocker.patch("app.services.movebank_connections.settings.MOVEBANK_MAX_CONNECTIONS", 10)
    async with movebank_slot("u", ceiling=20):
        pass
    assert mock_redis.eval.await_args.args[5] == 10  # ARGV[3]


class _Clock:
    """A monotonic clock the test moves by hand; the fake sleep advances it."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def sleeper(self, step):
        async def _sleep(_seconds):
            self.now += step
        return AsyncMock(side_effect=_sleep)


@pytest.fixture
def clock(mocker):
    clock = _Clock()
    mocker.patch("app.services.movebank_connections.time.monotonic", clock)
    return clock


def test_budget_never_negative():
    assert SlotWaitBudget(-5).remaining == 0
    assert SlotWaitBudget(30).remaining == 30


@pytest.mark.asyncio
async def test_wait_with_budget_deducts_time_waited(mock_redis, mocker, clock):
    mock_redis.eval = AsyncMock(side_effect=[0, 0, 1])
    mocker.patch("app.services.movebank_connections.asyncio.sleep", clock.sleeper(10))
    budget = SlotWaitBudget(30)
    async with wait_for_movebank_slot("u", budget=budget):
        pass
    assert budget.remaining == pytest.approx(10)
    assert mock_redis.zrem.await_count == 1


@pytest.mark.asyncio
async def test_wait_with_budget_does_not_charge_time_holding_the_slot(mock_redis, clock):
    budget = SlotWaitBudget(30)
    async with wait_for_movebank_slot("u", budget=budget):
        clock.now += 40
    assert budget.remaining == pytest.approx(30)


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [0, -3])
async def test_wait_with_spent_budget_tries_once_and_skips(mock_redis, mocker, clock, seconds):
    mock_redis.eval = AsyncMock(return_value=0)
    sleep = mocker.patch("app.services.movebank_connections.asyncio.sleep", clock.sleeper(1))
    with pytest.raises(NoConnectionSlot):
        async with wait_for_movebank_slot("u", budget=SlotWaitBudget(seconds)):
            pass
    assert mock_redis.eval.await_count == 1
    assert sleep.await_count == 0
    assert mock_redis.zrem.await_count == 0


@pytest.mark.asyncio
async def test_wait_with_budget_exhausts_it_on_failure(mock_redis, mocker, clock):
    mock_redis.eval = AsyncMock(return_value=0)
    mocker.patch("app.services.movebank_connections.asyncio.sleep", clock.sleeper(12))
    budget = SlotWaitBudget(30)
    with pytest.raises(NoConnectionSlot):
        async with wait_for_movebank_slot("u", budget=budget):
            pass
    assert budget.remaining == 0


@pytest.mark.asyncio
async def test_wait_with_budget_never_sleeps_past_it(mock_redis, mocker, clock):
    mock_redis.eval = AsyncMock(return_value=0)
    sleep = mocker.patch("app.services.movebank_connections.asyncio.sleep", clock.sleeper(0.4))
    with pytest.raises(NoConnectionSlot):
        async with wait_for_movebank_slot("u", budget=SlotWaitBudget(0.5)):
            pass
    assert all(c.args[0] <= 0.5 for c in sleep.await_args_list)


@pytest.mark.asyncio
async def test_cancelled_while_waiting_takes_no_slot(mock_redis, mocker, clock):
    mock_redis.eval = AsyncMock(return_value=0)

    async def _cancelled(_seconds):
        clock.now += 7
        raise asyncio.CancelledError()
    mocker.patch("app.services.movebank_connections.asyncio.sleep", AsyncMock(side_effect=_cancelled))
    budget = SlotWaitBudget(30)
    with pytest.raises(asyncio.CancelledError):
        async with wait_for_movebank_slot("u", budget=budget):
            pass
    assert mock_redis.zrem.await_count == 0
    assert budget.remaining == pytest.approx(23)  # the wait is charged all the same


@pytest.mark.asyncio
async def test_wait_requires_exactly_one_of_wait_seconds_and_budget(mock_redis):
    with pytest.raises(ValueError):
        async with wait_for_movebank_slot("u"):
            pass
    with pytest.raises(ValueError):
        async with wait_for_movebank_slot("u", wait_seconds=5, budget=SlotWaitBudget(5)):
            pass
    assert mock_redis.eval.await_count == 0


# A cancellation or a lost reply can arrive after Redis has already added the
# slot. The caller never learns it holds one, so the slot must be given back.
@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), ConnectionError("reply lost")])
async def test_wait_releases_a_slot_it_may_hold_when_acquiring_is_interrupted(mock_redis, error):
    mock_redis.eval = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        async with wait_for_movebank_slot("u", budget=SlotWaitBudget(30)):
            pass
    token = mock_redis.eval.await_args.args[-1]
    mock_redis.zrem.assert_awaited_once_with(connection_key("u"), token)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [asyncio.CancelledError(), ConnectionError("reply lost")])
async def test_slot_releases_a_slot_it_may_hold_when_acquiring_is_interrupted(mock_redis, error):
    mock_redis.eval = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        async with movebank_slot("u"):
            pass
    token = mock_redis.eval.await_args.args[-1]
    mock_redis.zrem.assert_awaited_once_with(connection_key("u"), token)


@pytest.mark.asyncio
async def test_wait_releases_when_cancelled_during_a_real_acquire(mock_redis):
    # A real task cancelled while the acquire call is in flight.
    entered = asyncio.Event()

    async def _slow_eval(*_args):
        entered.set()
        await asyncio.sleep(3600)
    mock_redis.eval = AsyncMock(side_effect=_slow_eval)

    async def _use_slot():
        async with wait_for_movebank_slot("u", budget=SlotWaitBudget(30)):
            pass
    task = asyncio.ensure_future(_use_slot())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mock_redis.zrem.await_count == 1
