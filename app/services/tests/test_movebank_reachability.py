import signal

import pytest

from app.services import movebank_reachability as reach


class FakeRedis:
    """`ttl` is what Redis would answer for the fleet key: seconds left, or -2
    when it is gone. By default the key was written just now, on every read."""
    def __init__(self, *, present=True, fail=False):
        self.present = present
        self.fail = fail
        self.sets = []
        self.ttl_left = 120

    async def ttl(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return self.ttl_left if self.present else -2

    async def set(self, key, value, ex=None):
        if self.fail:
            raise ConnectionError("redis down")
        self.sets.append((key, ex))
        self.present = True

    async def exists(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return 1 if self.present else 0


@pytest.fixture
def now(mocker):
    t = {"v": 1000.0}
    mocker.patch("app.services.movebank_reachability.time.monotonic", side_effect=lambda: t["v"])
    return t


@pytest.fixture
def kill(mocker):
    return mocker.patch("app.services.movebank_reachability.os.kill")


@pytest.fixture
def fleet(mocker):
    fake = FakeRedis()
    mocker.patch("app.services.movebank_reachability._client", return_value=fake)
    return fake


@pytest.fixture(autouse=True)
def fresh(mocker):
    mocker.patch("app.services.movebank_reachability.settings.MOVEBANK_RETIRE_UNREACHABLE_INSTANCES", True)
    # No test may ask the real lookup service; those about the lookup set their own.
    mocker.patch("app.services.movebank_reachability.settings.OUTBOUND_ADDRESS_LOOKUP_URL", "")
    reach.reset()
    yield
    reach.reset()


async def _fail(now, times, *, over):
    """`times` failed calls spread evenly over `over` seconds; the last result."""
    result = None
    for i in range(times):
        result = await reach.record_connect_failure()
        if i < times - 1:
            now["v"] += over / (times - 1)
    return result


@pytest.mark.asyncio
async def test_retires_after_enough_failures_while_others_reach_movebank(now, kill, fleet):
    assert await _fail(now, 5, over=30) is True
    kill.assert_called_once()
    assert kill.call_args.args[1] == signal.SIGTERM


@pytest.mark.asyncio
async def test_does_not_retire_before_five_failed_calls(now, kill, fleet):
    assert await _fail(now, 4, over=300) is False
    assert not kill.called


@pytest.mark.asyncio
async def test_does_not_retire_before_thirty_seconds(now, kill, fleet):
    assert await _fail(now, 8, over=29) is False
    assert not kill.called


@pytest.mark.asyncio
async def test_does_not_retire_when_nobody_reaches_movebank(now, kill, fleet):
    fleet.present = False   # a real outage: the fleet key has expired
    assert await _fail(now, 20, over=600) is False
    assert not kill.called


@pytest.mark.asyncio
async def test_does_not_retire_on_an_answer_older_than_its_own_failures(now, kill, fleet):
    # Movebank went down for everyone: the key is still there, but it was last
    # written before this instance began failing (40s ago; failing for 30s).
    fleet.ttl_left = 80
    assert await _fail(now, 5, over=30) is False
    assert not kill.called


@pytest.mark.asyncio
async def test_retires_on_an_answer_newer_than_its_first_failure(now, kill, fleet):
    fleet.ttl_left = 95          # written 25s ago; failing for 30s
    assert await _fail(now, 5, over=30) is True
    kill.assert_called_once()


@pytest.mark.asyncio
async def test_an_instance_that_ever_got_an_answer_never_retires(now, kill, fleet):
    await reach.record_answer()
    assert await _fail(now, 20, over=600) is False
    assert not kill.called


@pytest.mark.asyncio
async def test_does_not_retire_when_the_setting_is_off(mocker, now, kill, fleet):
    mocker.patch("app.services.movebank_reachability.settings.MOVEBANK_RETIRE_UNREACHABLE_INSTANCES", False)
    assert await _fail(now, 20, over=600) is False
    assert not kill.called


@pytest.mark.asyncio
async def test_a_redis_error_means_no_retirement(now, kill, fleet):
    fleet.fail = True
    assert await _fail(now, 20, over=600) is False
    assert not kill.called


@pytest.mark.asyncio
async def test_signals_only_once(now, kill, fleet):
    assert await _fail(now, 5, over=30) is True
    assert await reach.record_connect_failure() is False
    assert await reach.record_connect_failure() is False
    kill.assert_called_once()


@pytest.mark.asyncio
async def test_an_answer_writes_the_fleet_key_at_most_every_ten_seconds(now, fleet):
    await reach.record_answer()
    await reach.record_answer()
    now["v"] += 9
    await reach.record_answer()
    assert fleet.sets == [("movebank:reachable", 120)]
    now["v"] += 1
    await reach.record_answer()
    assert fleet.sets == [("movebank:reachable", 120)] * 2


@pytest.mark.asyncio
async def test_an_answer_survives_a_redis_error_and_tries_again_next_time(now, fleet):
    fleet.fail = True
    await reach.record_answer()          # must not raise
    fleet.fail = False
    await reach.record_answer()
    assert fleet.sets == [("movebank:reachable", 120)]


@pytest.mark.asyncio
async def test_the_retirement_warning_names_the_outbound_address(mocker, now, kill, fleet, caplog):
    lookup = mocker.patch("app.services.movebank_reachability._outbound_address",
                          new=mocker.AsyncMock(return_value="203.0.113.7"))
    with caplog.at_level("WARNING", logger="app.services.movebank_reachability"):
        assert await _fail(now, 5, over=30) is True
    assert lookup.await_count == 1
    assert "outbound address 203.0.113.7" in caplog.text
    kill.assert_called_once()


@pytest.mark.asyncio
async def test_a_failed_address_lookup_does_not_stop_the_retirement(mocker, now, kill, fleet, caplog):
    import httpx
    mocker.patch("app.services.movebank_reachability.settings.OUTBOUND_ADDRESS_LOOKUP_URL", "https://lookup.test")
    mocker.patch("app.services.movebank_reachability.httpx.AsyncClient.get",
                 new=mocker.AsyncMock(side_effect=httpx.ConnectError("no route")))
    with caplog.at_level("WARNING", logger="app.services.movebank_reachability"):
        assert await _fail(now, 5, over=30) is True
    assert "outbound address unknown" in caplog.text
    kill.assert_called_once()


@pytest.mark.asyncio
async def test_no_address_lookup_when_no_url_is_set(mocker, now, kill, fleet, caplog):
    mocker.patch("app.services.movebank_reachability.settings.OUTBOUND_ADDRESS_LOOKUP_URL", "")
    get = mocker.patch("app.services.movebank_reachability.httpx.AsyncClient.get", new=mocker.AsyncMock())
    with caplog.at_level("WARNING", logger="app.services.movebank_reachability"):
        assert await _fail(now, 5, over=30) is True
    assert not get.called
    assert "outbound address unknown" in caplog.text


@pytest.mark.asyncio
async def test_an_address_lookup_answer_that_is_not_an_address_is_not_logged(mocker, now, kill, fleet, caplog):
    response = mocker.Mock(text="<html>captive portal</html>", raise_for_status=mocker.Mock())
    mocker.patch("app.services.movebank_reachability.settings.OUTBOUND_ADDRESS_LOOKUP_URL", "https://lookup.test")
    mocker.patch("app.services.movebank_reachability.httpx.AsyncClient.get",
                 new=mocker.AsyncMock(return_value=response))
    with caplog.at_level("WARNING", logger="app.services.movebank_reachability"):
        assert await _fail(now, 5, over=30) is True
    assert "outbound address unknown" in caplog.text
    assert "captive" not in caplog.text


def _blocked_lookup(mocker):
    """An address lookup that waits until the test lets it go."""
    import asyncio
    started, release = asyncio.Event(), asyncio.Event()

    async def lookup():
        started.set()
        await release.wait()
        return "203.0.113.7"
    mocker.patch("app.services.movebank_reachability._outbound_address", new=lookup)
    return started, release


@pytest.mark.asyncio
async def test_an_answer_that_arrives_during_the_address_lookup_stops_the_retirement(mocker, now, kill, fleet):
    import asyncio
    started, release = _blocked_lookup(mocker)
    await _fail(now, 4, over=30)
    retiring = asyncio.ensure_future(reach.record_connect_failure())
    await started.wait()

    await reach.record_answer()     # another call on this instance got through
    release.set()

    assert await retiring is False
    assert not kill.called


@pytest.mark.asyncio
async def test_a_retirement_cancelled_during_the_address_lookup_can_happen_later(mocker, now, kill, fleet):
    import asyncio
    started, release = _blocked_lookup(mocker)
    await _fail(now, 4, over=30)
    retiring = asyncio.ensure_future(reach.record_connect_failure())
    await started.wait()

    retiring.cancel()               # the pull that was failing ran out of time
    with pytest.raises(asyncio.CancelledError):
        await retiring
    assert not kill.called

    release.set()
    assert await reach.record_connect_failure() is True
    kill.assert_called_once()


@pytest.mark.asyncio
async def test_the_first_answer_logs_the_outbound_address_once(mocker, now, fleet, caplog):
    lookup = mocker.patch("app.services.movebank_reachability._outbound_address",
                          new=mocker.AsyncMock(return_value="203.0.113.9"))
    with caplog.at_level("INFO", logger="app.services.movebank_reachability"):
        await reach.record_answer()
        await reach.record_answer()
        await reach._address_task
    assert lookup.await_count == 1
    assert caplog.text.count("This instance reaches Movebank. Its outbound address 203.0.113.9.") == 1


@pytest.mark.asyncio
async def test_the_first_answer_does_not_wait_for_the_address_lookup(mocker, now, fleet):
    started, release = _blocked_lookup(mocker)
    await reach.record_answer()          # returns while the lookup is still waiting
    await started.wait()
    assert not reach._address_task.done()
    release.set()
    await reach._address_task
