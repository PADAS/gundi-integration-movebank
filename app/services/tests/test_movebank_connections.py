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
async def test_wait_for_slot_gives_up_after_deadline(mock_redis, mocker, clock):
    mock_redis.eval = AsyncMock(return_value=0)
    mocker.patch("app.services.movebank_connections.asyncio.sleep", clock.sleeper(20))
    with pytest.raises(NoConnectionSlot):
        async with wait_for_movebank_slot("u", wait_seconds=45):
            pass
    assert mock_redis.zrem.await_count == 0
    assert mock_redis.eval.await_count == 4  # at 0, 20 and 40 s, and a last try at 45 s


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


async def _cancel_once_entered(coroutine, entered):
    task = asyncio.ensure_future(coroutine)
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", ["wait", "plain"])
async def test_cancelled_acquire_finishes_before_its_slot_is_given_back(mock_redis, helper):
    # The release goes out on another connection, so it must not be sent until
    # the interrupted acquire has finished: sent earlier, it could reach Redis
    # first, remove nothing, and leave the slot taken with no owner.
    entered, order = asyncio.Event(), []

    async def _slow_eval(*_args):
        entered.set()
        await asyncio.sleep(0.05)
        order.append("acquired")
        return 1

    async def _zrem(*_args):
        order.append("released")
    mock_redis.eval = AsyncMock(side_effect=_slow_eval)
    mock_redis.zrem = AsyncMock(side_effect=_zrem)

    async def _use_slot():
        slot = (wait_for_movebank_slot("u", budget=SlotWaitBudget(30)) if helper == "wait"
                else movebank_slot("u"))
        async with slot:
            pass
    await _cancel_once_entered(_use_slot(), entered)
    assert order == ["acquired", "released"]


@pytest.mark.asyncio
async def test_cancelled_acquire_that_hangs_is_abandoned_after_a_grace_period(mock_redis, mocker):
    mocker.patch("app.services.movebank_connections.CANCEL_GRACE_SECONDS", 0.05)
    entered, cancelled = asyncio.Event(), []

    async def _hung_eval(*_args):
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
    mock_redis.eval = AsyncMock(side_effect=_hung_eval)

    async def _use_slot():
        async with wait_for_movebank_slot("u", budget=SlotWaitBudget(30)):
            pass
    await _cancel_once_entered(_use_slot(), entered)
    assert cancelled == [True]
    assert mock_redis.zrem.await_count == 1


@pytest.mark.asyncio
async def test_finish_before_cancel_passes_results_and_errors_through():
    async def _value():
        return 7

    async def _boom():
        raise ConnectionError("down")
    assert await movebank_connections.finish_before_cancel(_value()) == 7
    with pytest.raises(ConnectionError):
        await movebank_connections.finish_before_cancel(_boom())


@pytest.mark.asyncio
async def test_release_gives_up_on_a_redis_that_does_not_answer(mock_redis, mocker):
    # A stalled Redis must not hold a finished or cancelled pull open.
    mocker.patch("app.services.movebank_connections.CANCEL_GRACE_SECONDS", 0.05)

    async def _hung(*_args):
        await asyncio.sleep(3600)
    mock_redis.zrem = AsyncMock(side_effect=_hung)

    async def _use_slot():
        async with movebank_slot("u"):
            return "done"
    assert await asyncio.wait_for(_use_slot(), timeout=2) == "done"


@pytest.mark.asyncio
async def test_within_grace_passes_results_and_errors_through_and_times_out(mocker):
    mocker.patch("app.services.movebank_connections.CANCEL_GRACE_SECONDS", 0.05)

    async def _value():
        return 7

    async def _boom():
        raise ConnectionError("down")

    async def _hung():
        await asyncio.sleep(3600)
    assert await movebank_connections.within_grace(_value()) == 7
    with pytest.raises(ConnectionError):
        await movebank_connections.within_grace(_boom())
    with pytest.raises(asyncio.TimeoutError):
        await movebank_connections.within_grace(_hung())


def test_budget_reports_what_was_spent():
    budget = SlotWaitBudget(30)
    budget.spend(12)
    budget.spend(40)  # only what was left can be spent
    assert budget.spent == 30 and budget.remaining == 0


@pytest.mark.asyncio
async def test_within_grace_never_swallows_a_cancellation():
    # The command completes in the same loop step in which the caller is
    # cancelled. (asyncio.wait_for on Python 3.10 returns the result here and
    # the cancellation is lost.)
    command = asyncio.get_running_loop().create_future()

    async def _clean_up():
        return await movebank_connections.within_grace(command)
    task = asyncio.ensure_future(_clean_up())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    command.set_result(1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_clean_up_finishes_when_the_caller_is_cancelled_meanwhile(mock_redis):
    # A cancellation that lands while a slot is being given back must not
    # abandon the release: the slot would stay taken until it expires.
    entered, released = asyncio.Event(), []

    async def _slow_zrem(*_args):
        entered.set()
        await asyncio.sleep(0.05)
        released.append(True)
    mock_redis.zrem = AsyncMock(side_effect=_slow_zrem)

    async def _use_slot():
        async with movebank_slot("u"):
            pass
    await _cancel_once_entered(_use_slot(), entered)
    assert released == [True]


@pytest.mark.asyncio
async def test_within_grace_abandons_a_hung_command_when_the_caller_is_cancelled(mocker):
    mocker.patch("app.services.movebank_connections.CANCEL_GRACE_SECONDS", 0.05)
    entered, stopped = asyncio.Event(), []

    async def _hung():
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            stopped.append(True)
            raise
    await _cancel_once_entered(movebank_connections.within_grace(_hung()), entered)
    await asyncio.sleep(0)
    assert stopped == [True]
