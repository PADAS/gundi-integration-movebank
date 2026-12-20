import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.actions.configurations import AuthenticateConfig


@pytest.fixture(autouse=True)
def mock_activity_publish(mocker):
    """Keep @activity_logger from touching PubSub in tests."""
    mocker.patch("app.services.activity_logger.publish_event", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def mock_connection_slot(mocker):
    """Stub the Redis-backed connection semaphore so handler tests don't need a
    live Redis. Tests that care about slot acquisition re-patch it explicitly."""
    @asynccontextmanager
    async def _noop_slot(username, **kwargs):
        yield

    mocker.patch("app.actions.handlers.wait_for_movebank_slot", side_effect=_noop_slot)
    return mocker.patch("app.actions.handlers.movebank_slot", side_effect=_noop_slot)


@pytest.fixture(autouse=True)
def plain_marker_calls(mocker):
    """Await the pull marker's claim and removal directly. The real
    finish_before_cancel and within_grace run them as tasks, which makes the
    event loop read time.monotonic; many handler tests replace that clock with
    a fixed list of readings. The tests of a cancelled claim and of a removal
    that hangs put the real ones back."""
    async def _plain(awaitable):
        return await awaitable
    mocker.patch("app.actions.handlers.within_grace", side_effect=_plain)
    return mocker.patch("app.actions.handlers.finish_before_cancel", side_effect=_plain)


@pytest.fixture(autouse=True)
def mock_step_claim_and_delay(mocker, request):
    """Every delivery wins its step lease, and re-trigger waits are instant,
    unless a test re-patches these to exercise them. The queue's own tests
    exercise the real claim against the fake (and a real) Redis, so they are
    exempt."""
    if request.module.__name__.endswith("test_backfill_queue"):
        return None
    from app.actions.backfill_queue import STEP_ACQUIRED
    mocker.patch("app.actions.backfill_queue.BackfillJob.claim_step", AsyncMock(return_value=STEP_ACQUIRED))
    mocker.patch("app.actions.backfill_queue.BackfillJob.renew_step_lease", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.finish_step", AsyncMock(return_value=True))
    mocker.patch("app.actions.backfill_queue.BackfillJob.release_step", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.reset_steps", AsyncMock(return_value=None))
    mocker.patch("app.actions.backfill_queue.BackfillJob.run_id", AsyncMock(return_value="run-test"))
    return mocker.patch("app.actions.handlers._delay_before_retrigger", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def mock_state_manager_redis(mocker):
    """Stub the state manager's Redis calls so handler tests don't need a live
    Redis. Tests that care about specific saved state re-patch state_manager
    explicitly (e.g. the mock_state_store fixture below)."""
    mocker.patch("app.actions.handlers.state_manager.get_state", AsyncMock(return_value={}))
    mocker.patch("app.actions.handlers.state_manager.set_state", AsyncMock(return_value=None))
    mocker.patch("app.actions.handlers.state_manager.delete_state", AsyncMock(return_value=None))
    mocker.patch("app.actions.handlers.state_manager.set_if_absent", AsyncMock(return_value=False))


@pytest.fixture(autouse=True)
def mock_schedule(mocker):
    """Stub the per-bird pull schedule's Redis calls: every bird is due by
    default and nothing is written. The pure rules (is_due, next_due, overdue)
    stay real. Tests read or re-program the mocks on the returned object."""
    from types import SimpleNamespace
    from app.services.movebank_schedule import ScheduleSnapshot

    target = "app.actions.handlers.movebank_schedule"
    ns = SimpleNamespace(
        read_bird=mocker.patch(f"{target}.read_bird", AsyncMock(return_value=(None, False))),
        read_schedule=mocker.patch(
            f"{target}.read_schedule",
            AsyncMock(return_value=ScheduleSnapshot(entries={}, waiting={}, forced=set())),
        ),
        record_outcome=mocker.patch(f"{target}.record_outcome", AsyncMock(return_value=None)),
        mark_waiting=mocker.patch(f"{target}.mark_waiting", AsyncMock(return_value=None)),
        clear_waiting=mocker.patch(f"{target}.clear_waiting", AsyncMock(return_value=None)),
        force_due=mocker.patch(f"{target}.force_due", AsyncMock(return_value=None)),
        clear_forced=mocker.patch(f"{target}.clear_forced", AsyncMock(return_value=None)),
        # Re-read requests, as dicts under (integration id, "reread_request",
        # individual id). The mock_state_store fixture points this at its own
        # dict, so a test seeds and reads requests there.
        reread_store={},
    )

    def _key(integration_id, individual_id):
        return (str(integration_id), "reread_request", individual_id)

    def _raw(integration_id, individual_id):
        request = ns.reread_store.get(_key(integration_id, individual_id))
        return json.dumps(request, sort_keys=True) if request else None

    async def read_reread(integration_id, individual_id):
        return _raw(integration_id, individual_id)

    async def swap_reread(integration_id, individual_id, *, expected, new):
        """The real one is a single atomic Redis script that also sets or clears
        the forced flag; here that side effect goes through the force_due and
        clear_forced mocks so tests can assert on it."""
        if _raw(integration_id, individual_id) != expected:
            return False
        if new:
            ns.reread_store[_key(integration_id, individual_id)] = json.loads(new)
            await ns.force_due(integration_id, [individual_id])
        else:
            ns.reread_store.pop(_key(integration_id, individual_id), None)
            await ns.clear_forced(integration_id, individual_id)
        return True

    # The per-bird "pull in flight" marker: (integration id, individual id) ->
    # the token of the run that holds it. Like the real scripts, a claim with
    # the holder's own token succeeds and a release removes only its own marker.
    ns.markers = {}

    async def claim_pull(integration_id, individual_id, *, token, ttl_seconds):
        return ns.markers.setdefault((str(integration_id), individual_id), token) == token

    async def release_pull(integration_id, individual_id, *, token):
        if ns.markers.get((str(integration_id), individual_id)) != token:
            return False
        del ns.markers[(str(integration_id), individual_id)]
        return True

    ns.claim_pull = mocker.patch(f"{target}.claim_pull", AsyncMock(side_effect=claim_pull))
    ns.release_pull = mocker.patch(f"{target}.release_pull", AsyncMock(side_effect=release_pull))

    ns.read_reread = mocker.patch(f"{target}.read_reread", AsyncMock(side_effect=read_reread))
    ns.swap_reread = mocker.patch(f"{target}.swap_reread", AsyncMock(side_effect=swap_reread))
    return ns


@pytest.fixture
def integration():
    integration = MagicMock()
    integration.id = uuid4()
    integration.base_url = "https://www.movebank.org"
    integration.name = "Movebank Test"
    return integration


@pytest.fixture
def mock_auth_config(mocker):
    mocker.patch(
        "app.actions.client.get_auth_config",
        return_value=AuthenticateConfig(username="user", password="pass"),
    )


@pytest.fixture
def mock_movebank_client(mocker):
    """A MovebankClient instance mock usable as an async context manager."""
    mb = MagicMock()
    mb.__aenter__ = AsyncMock(return_value=mb)
    mb.__aexit__ = AsyncMock(return_value=False)
    mocker.patch("app.actions.client.MovebankClient", return_value=mb)
    return mb


def make_events_generator(events):
    """Build a stand-in for the async-generator method get_individual_events_by_time."""
    async def _gen(**kwargs):
        for event in events:
            yield event
    return _gen


INDIVIDUAL_ROW = {
    "id": "111",
    "local_identifier": "tag-1",
    "nick_name": "Aquila",
    "ring_id": "R1",
    "sex": "f",
    "taxon_canonical_name": "Aquila chrysaetos",
    "timestamp_start": "2025-01-01 00:00:00.000",
    "timestamp_end": "2026-07-01 00:00:00.000",
    "number_of_events": "100",
    "number_of_deployments": "1",
    "sensor_type_ids": "gps",
    "taxon_detail": "",
}


@pytest.fixture
def fake_backfill_redis():
    """Minimal in-memory stand-in for the subset of redis.asyncio that
    BackfillJob uses. Hashes are keyed by their Redis key so distinct hashes
    (meta vs. the per-individual configs hash) don't collide on field names.
    Shared by the queue unit tests and the handler tests that need real
    key-level semantics (e.g. whether a flag survives a cleanup)."""
    store = {"hashes": {}, "list": [], "ttls": {}, "strings": {}}

    client = MagicMock()

    async def hincrby(key, field, n):
        h = store["hashes"].setdefault(key, {})
        h[field] = int(h.get(field, 0)) + n
        return h[field]

    async def hset(key, mapping=None, **kw):
        h = store["hashes"].setdefault(key, {})
        h.update(mapping or kw)

    async def hgetall(key):
        return {k: str(v) for k, v in store["hashes"].get(key, {}).items()}

    async def hget(key, field):
        return store["hashes"].get(key, {}).get(field)

    async def hdel(key, *fields):
        h = store["hashes"].get(key, {})
        for f in fields:
            h.pop(f, None)

    async def exists(key):
        return 1 if store["hashes"].get(key) else 0

    async def rpush(key, *vals):
        store["list"].extend(vals)
        return len(store["list"])

    async def lpop(key):
        return store["list"].pop(0) if store["list"] else None

    async def llen(key):
        return len(store["list"])

    async def delete(*keys):
        for key in keys:
            store["hashes"].pop(key, None)
            store["ttls"].pop(key, None)
            store["strings"].pop(key, None)
            if key.endswith(".pending"):
                store["list"].clear()

    async def expire(key, seconds):
        store["ttls"][key] = seconds
        return 1

    # The step-claim Lua scripts, mirrored in Python. Leases never lapse on
    # their own here; a test deletes the lease key to simulate expiry. The
    # same scenarios also run against a real Redis in test_backfill_queue.py
    # when one is reachable, which is what checks the Lua itself.
    from app.actions import backfill_queue as bq

    async def eval_(script, numkeys, *args):
        keys, argv = args[:numkeys], [str(a) for a in args[numkeys:]]
        strings = store["strings"]
        if script is bq.CLAIM_STEP_LUA:
            meta, lease = keys
            field, seq, token, _ttl = argv[:4]
            run = argv[4] if len(argv) > 4 else ""
            seeded_run = store["hashes"].get(meta, {}).get("run_id")
            if seeded_run and run and run != seeded_run:
                return -2
            current = store["hashes"].get(meta, {}).get(field)
            if current is not None and int(seq) < int(current):
                return 0
            if lease in strings:
                return -1
            strings[lease] = token
            if store["hashes"].get(meta):
                store["hashes"][meta][field] = int(seq)
            return 1
        if script is bq.RENEW_STEP_LUA:
            (lease,), (token, _ttl) = keys, argv
            return 1 if strings.get(lease) == token else 0
        if script is bq.FINISH_STEP_LUA:
            meta, lease = keys
            field, seq, token = argv
            if strings.get(lease) != token:
                return 0
            del strings[lease]
            h = store["hashes"].get(meta)
            if h:
                h[field] = max(int(h.get(field, -1)), int(seq) + 1)
            return 1
        if script is bq.RELEASE_STEP_LUA:
            (lease,), (token,) = keys, argv
            if strings.get(lease) == token:
                del strings[lease]
                return 1
            return 0
        raise NotImplementedError("fake_backfill_redis: unknown script")

    client.eval = AsyncMock(side_effect=eval_)
    client.hincrby = AsyncMock(side_effect=hincrby)
    client.hset = AsyncMock(side_effect=hset)
    client.hgetall = AsyncMock(side_effect=hgetall)
    client.hget = AsyncMock(side_effect=hget)
    client.hdel = AsyncMock(side_effect=hdel)
    client.exists = AsyncMock(side_effect=exists)
    client.rpush = AsyncMock(side_effect=rpush)
    client.lpop = AsyncMock(side_effect=lpop)
    client.llen = AsyncMock(side_effect=llen)
    client.delete = AsyncMock(side_effect=delete)
    client.expire = AsyncMock(side_effect=expire)
    # Expose the backing store so tests can assert TTLs and simulate expiry.
    client.store = store
    return client


@pytest.fixture(autouse=True)
def no_reachability_reports(mocker):
    """A client built in a test must not report to movebank_reachability: the
    real module keeps process-wide state and writes to Redis. Its own tests
    are in app/services/tests; tests here that check the reporting patch
    these again."""
    mocker.patch("app.actions.client.movebank_reachability.record_answer", new=AsyncMock())
    mocker.patch("app.actions.client.movebank_reachability.record_connect_failure",
                 new=AsyncMock(return_value=False))
