import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import random
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
import pydantic
import redis.asyncio as redis_asyncio
from dateutil.parser import parse as parse_date
from movebank_client import MovebankClient
from movebank_client.errors import MBRateLimitError

import app.actions.client as client
from app.actions.core import ReferenceDataResponse, action_title
from app import settings
from dataclasses import dataclass, field

from app.actions.backfill_queue import STEP_ACQUIRED, STEP_BUSY, BackfillJob
from app.actions.client import IndividualState, generate_individuals
from app.actions.configurations import (
    AuthenticateConfig,
    BackfillConfig,
    BackfillEventsForIndividualConfig,
    ListIndividualsQuery,
    ListStudiesQuery,
    PullObservationsConfig,
    PullEventsForIndividualConfig,
    RereadIndividualsConfig,
)
from app.actions import reference_data
from app.actions.transform import _ensure_utc, build_observation, chunks
from app.services import movebank_schedule, reference_cache
from app.services.action_scheduler import crontab_schedule, trigger_action, trigger_actions
from app.services.activity_logger import activity_logger, log_action_activity, LogLevel
from app.services.errors import IntegrationRateLimitError
from app.services.gundi import send_observations_to_gundi
from app.services.utils import find_config_for_action
from app.services.movebank_connections import (
    finish_before_cancel, movebank_slot, NoConnectionSlot, SlotWaitBudget, wait_for_movebank_slot, within_grace)
from app.services.state import IntegrationStateManager


logger = logging.getLogger(__name__)
state_manager = IntegrationStateManager()

# Ported from the v1 integration — production-proven values.
HIGH_FREQUENCY_INDIVIDUAL_THRESHOLD = 5000  # events; above this, shrink the fetch window
# Per-run cap, checked between windows: once total processed reaches this, no
# further windows are fetched. A single window may overshoot the cap — everything
# fetched in a window is sent so its cursors can advance consistently.
MAXIMUM_RECORDS_PER_INDIVIDUAL = 2000
DEFAULT_BATCH_WINDOW = timedelta(days=5)

CURSOR_STATE_ACTION_ID = "pull_events_for_individual"
# Per-individual pending re-read, {"from": "<ISO 8601 UTC>"}: the next pull of that
# individual re-reads [from, its earliest sensor cursor) instead of pulling forward.

BACKFILL_ACTION_ID = "backfill_events_for_individual"
BACKFILL_WATERMARK_ACTION_ID = "backfill_watermark"
BACKFILL_PROGRESS_THROTTLE_SECONDS = 300
BACKFILL_MAX_ATTEMPTS = 5
# Per-step backstop for the backfill cascade: once a single invocation's
# observations reach this, it stops taking more windows, persists its scan
# position, and re-triggers — bounding how long one PubSub-ack'd invocation
# can run even if window sizing (below) underestimates event density.
MAX_RECORDS_PER_BACKFILL_STEP = 10000


def _observed_events_per_hour(count: int, span: timedelta) -> float:
    """The rate `count` records over `span` stand for. A span shorter than the
    smallest pull window is counted as that window, so a handful of records in a
    few seconds does not read as a very dense tag."""
    seconds = max(span.total_seconds(), settings.MIN_BACKFILL_WINDOW_SECONDS)
    return count / seconds * 3600


def _recent_events_per_hour(state, now: datetime) -> float:
    """The tag's recently measured rate, or 0 when there is none or it is older
    than the GPS settling margin it is used to size."""
    if not state.dense_events_per_hour or state.dense_rate_measured_at is None:
        return 0.0
    age = now - _ensure_utc(state.dense_rate_measured_at)
    return state.dense_events_per_hour if age <= timedelta(hours=settings.GPS_SETTLING_HOURS) else 0.0


def _note_observed_rate(state, observed: float, now: datetime) -> None:
    """Fold one window's rate into the tag's recent rate: a higher rate (or any
    rate, once the stored one has aged out) replaces it; a rate at least half
    as high keeps it current. A tag that stays dense therefore keeps its rate,
    and one that calms down loses it after GPS_SETTLING_HOURS."""
    recent = _recent_events_per_hour(state, now)
    if observed >= recent:
        state.dense_events_per_hour = observed
        state.dense_rate_measured_at = now
    elif observed >= recent / 2:
        state.dense_rate_measured_at = now


def _query_start_for_sensor(sensor_type_id: int, sensor_start: datetime, minimum_event_id: int,
                            events_per_hour: float = 0.0) -> datetime:
    """Records can reach Movebank well after their timestamp, so the query
    re-reads a settling margin behind the sensor cursor: ACCESSORY_SETTLING_HOURS
    for accessory-measurements, GPS_SETTLING_HOURS for GPS. The event-id filter
    drops already-sent events, so the re-read emits no duplicates.

    The margin applies only once there's a real prior cursor for this sensor
    (minimum_event_id > 1, i.e. at least one event already recorded). Widening
    a freshly-seeded cursor (minimum_event_id == 1, no prior events — e.g. right
    after _seed_pull_cursor_at_end) would re-read [T-margin, T) with
    minimum_event_id=1 and re-emit duplicates of everything already sent in
    that span.

    The GPS margin is capped at the time SETTLING_MAX_EVENTS events span at the
    tag's average rate (events_per_hour), so a dense tag does not re-read an
    unbounded number of records. Accessory is not density-capped."""
    if minimum_event_id <= 1:
        return sensor_start
    if sensor_type_id == MovebankClient.MOVEBANK_SENSOR_TYPE_LABEL_TO_ID["accessory-measurements"]:
        return sensor_start - timedelta(hours=settings.ACCESSORY_SETTLING_HOURS)
    if sensor_type_id == MovebankClient.MOVEBANK_SENSOR_TYPE_LABEL_TO_ID["gps"]:
        margin_hours = settings.GPS_SETTLING_HOURS
        if events_per_hour > 0:
            margin_hours = min(margin_hours, settings.SETTLING_MAX_EVENTS / events_per_hour)
        return sensor_start - timedelta(hours=margin_hours)
    return sensor_start


def _keep_pulled_event(event: dict, sensor_start: datetime, minimum_event_id: int) -> bool:
    """The steady-state pull's dedup rule for one fetched event. An event newer
    than the sensor's timestamp cursor at query time (`sensor_start`) has never
    been sent, so it is always kept, whatever its id: a late fix sent earlier
    can lift the id cursor above fixes with newer timestamps that are still
    unsent. At or before the cursor (the settling margin), only an id at or above
    `minimum_event_id` is new. An unparseable timestamp falls back to the id rule.
    Relies on Movebank giving a fix that arrives later a higher event id than
    every fix already present."""
    if _is_newer_than_cursor(event, sensor_start):
        return True
    try:
        return int(event.get("event_id")) >= minimum_event_id
    except (TypeError, ValueError):
        return False


def _is_newer_than_cursor(event: dict, sensor_start: datetime) -> bool:
    """True when the event's timestamp is strictly after the sensor's timestamp
    cursor (False when it does not parse). A kept event that is not newer is a
    late arrival from the settling margin."""
    try:
        return _ensure_utc(parse_date(event.get("timestamp"))) > _ensure_utc(sensor_start)
    except Exception:
        return False


async def _cancel_fetch(task: "asyncio.Task") -> None:
    """Cancel an in-flight sensor fetch and wait for it to unwind (releasing
    its Movebank connection slot). The task's own CancelledError is expected;
    anything else it raises while unwinding is logged and dropped — the
    window is being discarded anyway. Cancellation of the calling step is
    NOT swallowed."""
    task.cancel()
    # Collect the fetch's own outcome, but let cancellation of THIS step
    # propagate: catching CancelledError around a direct await would also
    # swallow the runner's hard-deadline cancellation of the handler, which
    # could then persist state and publish a continuation despite being
    # cancelled (same split as action_runner._cancel_handler).
    (outcome,) = await asyncio.gather(task, return_exceptions=True)
    if isinstance(outcome, Exception):
        logger.warning(f"Backfill fetch raised while being cancelled (ignored): {outcome!r}")


def _window_fetch_outran_budget(window_started_at: float, budget_seconds: float, now: float = None, *,
                                slot_wait_seconds: float = 0.0) -> bool:
    """True when fetching the current window has consumed at least
    SLOW_WINDOW_BUDGET_FRACTION of the step budget: the window itself is too
    big (or Movebank too slow) for the budget and should be retried smaller.

    Shared by the pull and backfill loops. Running out of budget on the last
    window of a step is the normal case and must NOT shrink the window, so
    the decision is based on how long THIS window's fetching took, not on
    whether a fetch happened to be in progress at the deadline.

    `slot_wait_seconds` is how long the window waited for connection slots:
    that is not fetching, and busy slots must not shrink a window."""
    elapsed = (time.monotonic() if now is None else now) - window_started_at - slot_wait_seconds
    return elapsed >= settings.SLOW_WINDOW_BUDGET_FRACTION * budget_seconds


def _compute_batch_window(number_of_events, span_seconds) -> timedelta:
    """Shared window-sizing logic for the steady-state pull and backfill:
    high-frequency individuals get a window sized to hold roughly
    HIGH_FREQUENCY_INDIVIDUAL_THRESHOLD events over the given span, assuming
    an even distribution; falls back to DEFAULT_BATCH_WINDOW otherwise, or
    when the computed window would be non-positive (which would never
    advance the scan position and spin forever)."""
    if (number_of_events or 0) > HIGH_FREQUENCY_INDIVIDUAL_THRESHOLD:
        window = timedelta(seconds=(HIGH_FREQUENCY_INDIVIDUAL_THRESHOLD / number_of_events) * span_seconds)
    else:
        window = DEFAULT_BATCH_WINDOW
    if window <= timedelta(0):
        window = DEFAULT_BATCH_WINDOW
    return window


def _pin_unset_sensor_cursors(state, sensor_type_ids, sensor_type_timestamps, minimum_event_ids):
    """Store the start position of every sensor that has no saved cursor yet, so a
    state saved before any events arrive does not let the next run start from a
    later `now - maximum_lookback_hours` (skipping data the backfill also leaves
    out, since coverage_start is already saved). Event-id cursors are unchanged."""
    for stid in sensor_type_ids:
        if state.get_sensor_state(stid).latest_timestamp is None:
            state.update_sensor_state(stid, sensor_type_timestamps[stid], minimum_event_ids[stid] - 1)


def _display_name(ind) -> str:
    """Human-facing name for an individual, used as the observation's
    subject_name/source_name. Prefers the tag's local_identifier, falling
    back to the nick_name and then the ring_id."""
    return ind.local_identifier or ind.nick_name or ind.ring_id


def _supported_sensor_type_ids(ind) -> list:
    """Movebank sensor-type labels this individual reports, mapped to the
    numeric sensor_type_ids this integration knows how to handle."""
    labels = [label.strip().lower() for label in ind.sensor_type_ids.split(",")]
    return [
        MovebankClient.MOVEBANK_SENSOR_TYPE_LABEL_TO_ID[label]
        for label in labels
        if label in MovebankClient.MOVEBANK_SENSOR_TYPE_LABEL_TO_ID
    ]


def _advance_watermarks(state, events, sensor_type_ids, sensor_type_timestamps, minimum_event_ids):
    """Per-sensor cursor advancement shared by the steady-state pull and the
    backfill sub-action: regroups a flat event list by each event's own
    sensor_type_id field, then advances the timestamp/event-id cursor for each
    sensor type from what actually came back (event-id cursor still advances
    on unparseable timestamps so junk records aren't refetched forever)."""
    events_by_sensor = {}
    for e in events:
        try:
            events_by_sensor.setdefault(int(e.get("sensor_type_id")), []).append(e)
        except (TypeError, ValueError):
            continue
    for stid in sensor_type_ids:
        se = events_by_sensor.get(stid, [])
        stamps, ids = [], []
        for e in se:
            try:
                stamps.append(_ensure_utc(parse_date(e.get("timestamp"))))
            except Exception:
                pass
            try:
                ids.append(int(e.get("event_id")))
            except (TypeError, ValueError):
                pass
        if stamps or ids:
            existing = state.get_sensor_state(stid)
            window_latest = max(stamps) if stamps else sensor_type_timestamps[stid]
            window_max_id = max(ids) if ids else minimum_event_ids[stid] - 1
            # Never move a sensor cursor BACKWARD: max against what's already
            # stored. The steady-state pull is monotonic-forward, so this is a
            # no-op there; reverse backfill processes RECENT windows first, so
            # this preserves the most-recent window's timestamp/event-id for the
            # finalize forward-merge. Carrying the oldest window's lower id would
            # let the pull's accessory settling re-read re-emit seam events as
            # duplicates.
            candidate_stamps = [t for t in (existing.latest_timestamp, window_latest) if t]
            new_latest = max(candidate_stamps) if candidate_stamps else window_latest
            new_max = max(existing.highest_event_id or 0, window_max_id)
            state.update_sensor_state(stid, new_latest, new_max)
            sensor_type_timestamps[stid] = new_latest
            minimum_event_ids[stid] = new_max + 1


@action_title("(1) Movebank Credentials")
async def action_auth(integration, action_config: AuthenticateConfig):
    # Log identifiers only: the integration carries its configurations (the
    # plaintext Movebank password among them) and the action config the same
    # secret. Neither may reach the logs, on a saved integration or on the
    # ephemeral path where the credentials were never persisted anywhere.
    logger.info(f"Executing auth action for integration '{integration.id}'...")
    mb_client = client.MovebankClient(
        base_url=integration.base_url,
        username=action_config.username,
        password=action_config.password.get_secret_value(),
    )

    try:
        token = await mb_client.get_token()
    except client.MBForbiddenError:
        logger.exception(f"Auth unsuccessful for integration {str(integration.id)}. MB returned 403 (wrong credentials)")
        return {"valid_credentials": False, "message": "Invalid credentials"}
    except client.MBClientError as e:
        logger.exception(f"Auth action failed for integration {str(integration.id)}. Exception: {e}")
        return {"error": "An internal error occurred while trying to test credentials. Please try again later."}
    else:
        if token:
            logger.info(f"Auth successful for integration '{integration.id}'.")
            return {"valid_credentials": True}
        else:
            logger.error(f"Auth unsuccessful for integration '{integration.id}': Movebank returned no token.")
            return {"valid_credentials": False}


# --- Reference actions: the portal's study and individual pickers -----------
#
# The portal calls these while the user types (`q`) and to label saved values
# (`ids`). Movebank has no name search, so each list is fetched whole, cached
# trimmed in Redis per account, and searched here. Deliberately not wrapped in
# @activity_logger: an activity-log entry per keystroke would bury the log.

BUSY_MESSAGE = "Movebank is busy right now. Try again shortly."


@asynccontextmanager
async def _reference_movebank(integration, auth_config):
    """A Movebank client holding one of the account's connection slots.

    A lookup never waits for a slot: when pulls or a backfill hold them all,
    the picker reports Movebank as busy and the user retries, rather than a
    form field queueing behind a backfill. If Redis (which counts the slots)
    is unreachable, the lookup goes ahead uncounted: the cache read has
    already failed open for the same outage, and a form picker should not be
    the thing that turns it into an error.
    """
    mb_client = client.MovebankClient(
        base_url=integration.base_url,
        username=auth_config.username,
        password=auth_config.password.get_secret_value(),
    )
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(movebank_slot(auth_config.username))
        except NoConnectionSlot:
            # Retryable provider capacity, not a configuration fault. from
            # None: the message is all the portal needs.
            raise IntegrationRateLimitError(BUSY_MESSAGE) from None
        except redis_asyncio.RedisError as exc:
            logger.warning(f"Movebank connection slot unavailable (Redis); reference lookup proceeds uncounted: {exc}")
        mb = await stack.enter_async_context(mb_client)
        yield mb


async def _cached_reference_list(integration, auth_config, key: str, fetch, trim, fields) -> list:
    """The trimmed list under `key`: from Redis, else fetched from Movebank and
    cached. `fetch(mb)` returns Movebank's rows; only a real answer is cached.
    A cached entry that is not the shape this revision writes reads as a miss."""
    cached = await reference_cache.get_cached_list(key)
    if cached is not None and reference_data.has_shape(cached, fields):
        return cached
    async with _reference_movebank(integration, auth_config) as mb:
        rows = await fetch(mb)
    # Rows without an id cannot be picked; drop them rather than cache them.
    trimmed = [row for row in (trim(row) for row in rows or []) if row["id"]]
    await reference_cache.set_cached_list(key, trimmed)
    return trimmed


async def _lookup_uncached_studies(integration, auth_config, study_ids: list) -> list:
    """Ask Movebank for studies the cached list lacks, one by one. A lookup
    that fails is skipped: one bad saved value must not cost the others their
    labels. Free text is allowed in the form, so a value that is not a Movebank
    ID (they are numeric) is never sent."""
    study_ids = [study_id for study_id in study_ids if study_id.isdigit()]
    if not study_ids:
        return []
    logger.info(f"Resolving {len(study_ids)} uncached study id(s) for integration {integration.id}")
    found = []
    async with _reference_movebank(integration, auth_config) as mb:
        for study_id in study_ids:
            try:
                row = await mb.get_accessible_study(study_id=study_id)
            except Exception as exc:
                logger.warning(f"Could not look up study {study_id} for integration {integration.id}: {type(exc).__name__}")
                continue
            if row:
                found.append(reference_data.trim_study(row))
    return found


@action_title("Search Movebank Studies")
async def action_list_studies(integration, action_config: ListStudiesQuery):
    """Reference action (typeahead): studies this account can see.

    With `ids` it returns those studies in the order asked, so the portal can
    label saved values; IDs Movebank doesn't know are left out and the portal
    keeps showing them raw. Otherwise it searches by name or ID. An empty
    query returns nothing with truncated=True: the list runs to thousands.
    """
    auth_config = client.get_auth_config(integration)
    key = reference_cache.studies_key(
        integration.base_url, auth_config.username, auth_config.password.get_secret_value(),
    )
    studies = await _cached_reference_list(
        integration, auth_config, key,
        lambda mb: mb.get_accessible_studies(), reference_data.trim_study, reference_data.STUDY_FIELDS,
    )
    if not action_config.ids:
        return reference_data.search_studies(studies, action_config.q)

    # A study shared with the account after the list was cached is missing
    # from it. Ask Movebank for those directly so a saved value still gets its
    # name; they are not written back, the list refreshes on its own TTL.
    known = {study["id"] for study in studies}
    missing = [study_id for study_id in action_config.ids if study_id not in known]
    if missing:
        studies = studies + await _lookup_uncached_studies(integration, auth_config, missing)
    return reference_data.resolve(studies, action_config.ids, reference_data.study_option)


@action_title("Search Individuals in a Study")
async def action_list_individuals(integration, action_config: ListIndividualsQuery):
    """Reference action (typeahead): the individuals of one study.

    The study comes from the form field above the picker. Without one there is
    nothing to list. An empty query lists the study's first individuals, which
    is short enough to browse.
    """
    study_id = action_config.study_id
    if not study_id:
        return ReferenceDataResponse(options=[]).dict()
    auth_config = client.get_auth_config(integration)
    key = reference_cache.individuals_key(
        integration.base_url, auth_config.username, auth_config.password.get_secret_value(), study_id,
    )
    individuals = await _cached_reference_list(
        integration, auth_config, key,
        lambda mb: mb.get_individuals_by_study(study_id=study_id),
        reference_data.trim_individual, reference_data.INDIVIDUAL_FIELDS,
    )
    if action_config.ids:
        return reference_data.resolve(individuals, action_config.ids, reference_data.individual_option)
    return reference_data.search_individuals(individuals, action_config.q)


@action_title("(2) Read Movebank Data")
@activity_logger()
@crontab_schedule("*/10 * * * *")  # same cadence as the v1 cronjob
async def action_pull_observations(integration, action_config: PullObservationsConfig):
    """List the study's individuals and trigger one sub-action per individual."""
    integration_id = str(integration.id)
    logger.info(f"Pulling observations for study {action_config.study_id}, integration {integration_id}...")

    auth_config = client.get_auth_config(integration)
    mb_client = client.MovebankClient(
        base_url=integration.base_url,
        username=auth_config.username,
        password=auth_config.password.get_secret_value(),
    )
    try:
        async with mb_client as mb:
            async with wait_for_movebank_slot(
                    auth_config.username, wait_seconds=settings.STUDY_LISTING_SLOT_WAIT_SECONDS):
                individual_rows = await mb.get_individuals_by_study(study_id=action_config.study_id)
    except NoConnectionSlot:
        # Movebank connection budget exhausted (e.g. a backfill is saturating it).
        # This is a scheduled tick — skip cleanly and let the next one retry,
        # rather than surfacing an action failure and triggering no sub-actions.
        logger.info(
            f"Skipping pull for study {action_config.study_id}: Movebank connection budget "
            "exhausted; the next scheduled tick will retry."
        )
        await _warn_listing_skipped(integration_id, action_config.study_id)
        return {"skipped": "no_connection_slot"}

    individuals = list(generate_individuals(individual_rows))
    logger.info(f"{len(individuals)} individuals found for study {action_config.study_id}")

    now = time.time()
    snapshot = await movebank_schedule.read_schedule(integration_id)
    schedule_enabled = settings.PULL_SCHEDULE_ENABLED
    await _warn_overdue(integration_id, action_config.study_id, individuals, snapshot, now=now)
    due = _due_individuals(individuals, snapshot, now=now)
    # With the schedule off every bird is still triggered (the per-bird guard
    # does the skipping), but only the due ones are marked as waiting: the
    # per-bird action skips a not-due bird without clearing its mark.
    triggered = due if schedule_enabled else individuals
    if due:
        await movebank_schedule.mark_waiting(integration_id, [i.id for i in due], now)
    if triggered:
        await trigger_actions(
            integration_id=integration_id,
            action_id="pull_events_for_individual",
            configs=[
                PullEventsForIndividualConfig(
                    study_id=action_config.study_id,
                    individual=ind,
                    maximum_lookback_hours=action_config.maximum_lookback_hours,
                    subject_type=action_config.subject_type,
                    number_of_events_at_trigger=ind.number_of_events,
                )
                for ind in triggered
            ],
        )

    return {
        "individuals_found": len(individuals),
        "due": len(due),
        "sub_actions_triggered": len(triggered),
        "not_due": len(individuals) - len(due),
    }


OVERDUE_WARNING_ACTION_ID = "pull_overdue_warning"
LISTING_SKIPPED_WARNING_ACTION_ID = "pull_listing_skipped_warning"
WARNING_THROTTLE_SECONDS = 3600
MAX_OVERDUE_LISTED = 20


async def _warn_once_per_hour(integration_id: str, throttle_action_id: str, title: str, data: dict):
    """Write a WARNING to the portal activity log at most once an hour per
    throttle key. Never raises: a warning must not fail or skip a pull."""
    try:
        if not await state_manager.set_if_absent(
                integration_id, throttle_action_id, ttl_seconds=WARNING_THROTTLE_SECONDS):
            return
        await log_action_activity(
            integration_id=integration_id, action_id="pull_observations",
            level=LogLevel.WARNING, title=title, data=data,
        )
    except Exception as exc:
        logger.warning(f"Could not write the '{throttle_action_id}' activity log warning: {exc!r}")


async def _warn_overdue(integration_id: str, study_id: str, individuals, snapshot, *, now: float):
    """Warn about listed birds that have waited too long for a completed pull."""
    try:
        late = movebank_schedule.overdue(
            snapshot, listed_ids=[i.id for i in individuals], now=now,
            threshold_hours=settings.OVERDUE_WARNING_HOURS,
        )
    except Exception as exc:
        logger.warning(f"Could not compute overdue individuals: {exc!r}")
        return
    if not late:
        return
    names = {i.id: i.local_identifier for i in individuals}
    noun = "individual has" if len(late) == 1 else "individuals have"
    title = (
        f"{len(late)} {noun} had no completed Movebank pull for over "
        f"{settings.OVERDUE_WARNING_HOURS:g} hours"
    )
    data = {
        "study_id": study_id,
        "total": len(late),
        "individuals": [
            {"id": ind_id, "local_identifier": names.get(ind_id),
             "hours_waiting": round(hours, 1), "last_outcome": outcome}
            for ind_id, hours, outcome in late[:MAX_OVERDUE_LISTED]
        ],
    }
    await _warn_once_per_hour(integration_id, OVERDUE_WARNING_ACTION_ID, title, data)


async def _warn_listing_skipped(integration_id: str, study_id: str):
    title = (
        f"Movebank study {study_id} could not be listed: no connection slot after "
        f"{settings.STUDY_LISTING_SLOT_WAIT_SECONDS} s"
    )
    await _warn_once_per_hour(
        integration_id, LISTING_SKIPPED_WARNING_ACTION_ID, title, {"study_id": study_id})


def _due_individuals(individuals, snapshot, *, now: float) -> list:
    """The individuals the schedule says are due now (all of them when the
    schedule is empty, as it is after a Redis error)."""
    return [
        ind for ind in individuals
        if movebank_schedule.is_due(
            snapshot.entries.get(ind.id), now=now, number_of_events=ind.number_of_events,
            forced=ind.id in snapshot.forced, schedule_enabled=settings.PULL_SCHEDULE_ENABLED,
        )
    ]


@activity_logger()
async def action_pull_events_for_individual(integration, action_config: PullEventsForIndividualConfig):
    """Fetch events for one individual with per-sensor cursors, transform, and send to Gundi.

    Internal sub-action, triggered by pull_observations once per individual.
    """
    ind = action_config.individual
    integration_id = str(integration.id)
    log_reference = f"study:{action_config.study_id},individual:{ind.id},local_identifier:{ind.local_identifier}"

    # The per-bird schedule says whether this bird is due. A Redis failure reads
    # as "no entry" (due), so the schedule can never skip a pull.
    entry, forced = await movebank_schedule.read_bird(integration_id, ind.id)
    if not _bird_is_due(entry, forced, action_config):
        return await _skip_not_due(integration_id, ind.id, log_reference)

    # One pull per bird at a time. A pull can wait for a connection slot, so the
    # next tick's trigger or a redelivered command can arrive while it is still
    # running; a second run would read the same cursor and send the same fixes.
    token = uuid.uuid4().hex
    claimed = None
    try:
        # Claimed inside the try: a cancellation that lands while the marker is
        # being set must still remove it.
        claimed = await _mark_pull_in_flight(integration_id, ind.id, token, log_reference)
        if claimed is False:
            # The running pull records its own outcome: nothing is recorded here, and
            # the waiting mark, a queued re-read and the forced flag are left as they are.
            logger.info(f"Skipping individual {log_reference}: a pull of it is already running.")
            return {"skipped": "already_running"}
        if claimed:
            # Another run may have pulled this bird between the due check above
            # and the claim. Now that no other run can, read the schedule again:
            # it says whether the bird is still due, and it is the entry this
            # run's outcome must be recorded against.
            # A read that fails keeps the first reading: "could not read" must
            # not become "no entry", which would reset the bird's back-off.
            try:
                entry, forced = await movebank_schedule.read_bird(integration_id, ind.id, raise_errors=True)
            except Exception as exc:
                logger.warning(
                    f"Could not read the pull schedule again for {log_reference}; "
                    f"keeping the first reading: {exc!r}")
            if not _bird_is_due(entry, forced, action_config):
                return await _skip_not_due(integration_id, ind.id, log_reference)
        return await _pull_due_individual(integration, action_config, entry=entry, forced=forced)
    finally:
        # Also when the claim failed or was interrupted (None): Redis may have
        # stored the marker all the same, and only this run's own is removed.
        if claimed is not False:
            await _clear_pull_in_flight(integration_id, ind.id, token, log_reference)


def _bird_is_due(entry, forced: bool, action_config: PullEventsForIndividualConfig) -> bool:
    return entry is None or movebank_schedule.is_due(
        entry, now=time.time(), number_of_events=action_config.number_of_events_at_trigger,
        forced=forced, schedule_enabled=settings.PULL_SCHEDULE_ENABLED)


async def _skip_not_due(integration_id: str, individual_id: str, log_reference: str) -> dict:
    logger.info(f"Skipping individual {log_reference}: not due yet.")
    # Not due means it was served recently: it is not waiting for a pull.
    await movebank_schedule.clear_waiting(integration_id, individual_id)
    return {"skipped": "not_due"}


# How much longer than the action time limit the marker lives.
PULL_IN_FLIGHT_TTL_MARGIN_SECONDS = 120


def _pull_in_flight_ttl_seconds() -> int:
    """The marker's lifetime: the action time limit plus a margin (660 s by
    default), so it normally outlives the run that set it. A run that died
    without removing it blocks the bird for no more than this."""
    return settings.MAX_ACTION_EXECUTION_TIME + PULL_IN_FLIGHT_TTL_MARGIN_SECONDS


async def _mark_pull_in_flight(
        integration_id: str, individual_id: str, token: str, log_reference: str) -> Optional[bool]:
    """Claim the bird for the run identified by `token`. True: this run holds
    the marker. False: another run holds it. None: Redis could not say, so the
    pull goes ahead unmarked (the guard must never be why a bird is not pulled)."""
    try:
        # Shielded: a cancelled claim finishes before the caller removes the
        # marker, so the removal cannot reach Redis ahead of the claim.
        return await finish_before_cancel(movebank_schedule.claim_pull(
            integration_id, individual_id, token=token, ttl_seconds=_pull_in_flight_ttl_seconds()))
    except Exception as exc:
        logger.warning(f"Could not set the pull-in-flight marker for {log_reference}; pulling without it: {exc!r}")
        return None


async def _clear_pull_in_flight(integration_id: str, individual_id: str, token: str, log_reference: str) -> None:
    """Remove this run's marker, and only this run's. Never raises: a marker
    that cannot be removed expires on its own, and must not turn a finished
    pull into a failure."""
    try:
        await within_grace(movebank_schedule.release_pull(integration_id, individual_id, token=token))
    except Exception as exc:
        logger.warning(
            f"Could not remove the pull-in-flight marker for {log_reference} "
            f"(it expires after {_pull_in_flight_ttl_seconds()} s): {exc!r}")


async def _pull_due_individual(integration, action_config: PullEventsForIndividualConfig, *, entry, forced):
    """The pull itself, for a bird that is due and that this run has claimed."""
    ind = action_config.individual
    integration_id = str(integration.id)
    log_reference = f"study:{action_config.study_id},individual:{ind.id},local_identifier:{ind.local_identifier}"
    events_at_trigger = action_config.number_of_events_at_trigger

    recorded = False

    async def finish(result, outcome, *, clear_waiting, events_seen=None):
        """Record this run's one schedule outcome, then hand back the result.
        Schedule times are epoch seconds."""
        nonlocal recorded
        recorded = True
        await movebank_schedule.record_outcome(
            integration_id, ind.id, previous=entry, outcome=outcome, now=time.time(),
            events_seen=events_seen, clear_waiting=clear_waiting,
            schedule_enabled=settings.PULL_SCHEDULE_ENABLED,
        )
        return result

    async def not_pullable(result, reason):
        """A bird that cannot be pulled cannot be re-read either: drop any queued
        re-read and its forced flag, or it would be triggered on every tick."""
        reread_raw, readable = await _reread_for_pull(integration_id, ind.id, log_reference)
        if reread_raw:
            logger.warning(f"Dropped the queued re-read for {log_reference} ({reread_raw}): {reason}.")
            await _settle_reread(integration_id, ind.id, expected=reread_raw, log_reference=log_reference)
        elif forced and readable:
            await _settle_reread(integration_id, ind.id, expected=None, log_reference=log_reference)
        # The listing count is stored so an unchanged count does not read as due.
        return await finish(result, movebank_schedule.NOT_PULLABLE, clear_waiting=True,
                            events_seen=events_at_trigger)

    # Every exit below records exactly one outcome; an unexpected error records
    # ERROR and propagates. Cancellation (BaseException) records nothing.
    try:
        if ind.timestamp_start is None:
            logger.info(f"Skip Movebank {log_reference} for no timestamp_start.")
            return await not_pullable({"skipped": "no_timestamp_start"}, "no timestamp_start")

        now = datetime.now(tz=timezone.utc)
        # Fetch up to NOW, NOT the individual's timestamp_end. Movebank's per-individual
        # timestamp_end is derived study metadata that often lags the live event
        # stream, so capping here froze collection once a cursor caught up to a stale
        # value ("no new data" forever). The per-sensor cursor + event-id filter dedup,
        # and the per-bird schedule idles genuinely dormant individuals.
        highest_date = now

        sensor_type_ids = _supported_sensor_type_ids(ind)
        if not sensor_type_ids:
            logger.info(f"Skip Movebank {log_reference} — no supported sensor types in '{ind.sensor_type_ids}'.")
            return await not_pullable({"skipped": "no_supported_sensors"},
                                      f"no supported sensor types in '{ind.sensor_type_ids}'")

        # One allowance for the whole run: every query of this run (the re-read's
        # or the pull's) waits for its connection slot out of the same budget, so a
        # run with many queries cannot hold a request open waiting again and again.
        slot_budget = SlotWaitBudget(settings.PULL_SLOT_WAIT_SECONDS)

        # An operator-queued re-read takes this whole run (a forced bird is always due).
        reread_raw, readable = await _reread_for_pull(integration_id, ind.id, log_reference)
        if reread_raw:
            # A re-read waits much longer for a slot than a pull does: with the
            # pull's short wait it can lose the slot on every run for days,
            # and the bird gets no regular pull while it is pending.
            reread_result = await _run_reread(
                integration, action_config, reread_raw,
                sensor_type_ids=sensor_type_ids, finish=finish, log_reference=log_reference,
                slot_budget=SlotWaitBudget(_reread_slot_wait_seconds()))
            if reread_result is not None:
                return reread_result
        elif forced and readable:
            # Forced due with no request left (e.g. it was dropped): un-force, pull as usual.
            await _settle_reread(integration_id, ind.id, expected=None, log_reference=log_reference)

        saved_state = await state_manager.get_state(integration_id, CURSOR_STATE_ACTION_ID, source_id=ind.id)
        try:
            individual_state = IndividualState.parse_obj(saved_state) if saved_state else None
        except pydantic.ValidationError:
            logger.exception(f"Failed parsing saved state for {log_reference}; starting fresh.")
            individual_state = None
        was_fresh = individual_state is None
        if individual_state is None:
            individual_state = IndividualState(
                individual_id=ind.id, study_id=action_config.study_id, local_identifier=ind.local_identifier
            )

        # Build per-sensor cursors from state; new sensors start at the lookback
        # window measured from NOW (not timestamp_end, which can be stale) so a fresh
        # individual's first run stays bounded to the recent window — history is the
        # backfill's job.
        default_start = now - timedelta(hours=action_config.maximum_lookback_hours)
        if was_fresh:
            # First-ever cursor for this individual: record the oldest point the pull
            # will cover, so a later backfill knows where to stop (fills [start, this)).
            individual_state.coverage_start = default_start
        sensor_type_timestamps = {}
        minimum_event_ids = {}
        for sensor_type_id in sensor_type_ids:
            sensor_state = individual_state.get_sensor_state(sensor_type_id)
            sensor_type_timestamps[sensor_type_id] = sensor_state.latest_timestamp or default_start
            minimum_event_ids[sensor_type_id] = (sensor_state.highest_event_id or 0) + 1

        earliest_start = min(sensor_type_timestamps.values())
        if earliest_start >= now:
            # Cursor has reached the present — nothing to fetch. (Idle individuals
            # whose cursor is behind `now` are spaced out by the per-bird schedule,
            # not by the stale timestamp_end metadata.)
            logger.info(f"Skip Movebank {log_reference} for no new data.")
            return await finish({"skipped": "no_new_data"}, movebank_schedule.NOTHING_NEW,
                                clear_waiting=True, events_seen=events_at_trigger)

        # Size the fetch window by event density (shared with backfill via
        # _compute_batch_window): high-frequency individuals get a window that
        # should hold roughly HIGH_FREQUENCY_INDIVIDUAL_THRESHOLD events, assuming
        # an even distribution over the individual's active range. Size against `now`,
        # not timestamp_end: a stale timestamp_end would shrink the span and produce
        # needlessly small windows (extra Movebank calls) for high-frequency tags.
        total_seconds = (now - ind.timestamp_start).total_seconds()
        batch_window_size = _compute_batch_window(ind.number_of_events, total_seconds)
        events_per_hour = (ind.number_of_events or 0) / max(total_seconds / 3600, 1)
        if individual_state.window_seconds:
            # A previous run found the density-based window too dense to send; keep
            # the smaller size it settled on.
            batch_window_size = min(batch_window_size, timedelta(seconds=individual_state.window_seconds))
        # The GPS settling margin is sized from the GPS rate recently measured
        # from the windows read. The lifetime average counts every sensor type
        # (a tag with dense accessory data and hourly fixes would get a margin
        # of minutes), so it only stands in until a GPS rate has been measured.
        # A window reduced only because a fetch was slow does not count.
        events_per_hour = _recent_events_per_hour(individual_state, now) or events_per_hour
        min_window = timedelta(seconds=settings.MIN_BACKFILL_WINDOW_SECONDS)

        logger.info(
            f"For individual {ind.id} ({ind.nick_name}), using a window size of {batch_window_size} "
            f"({ind.number_of_events} events on record)."
        )

        device_name = _display_name(ind)
        auth_config = client.get_auth_config(integration)
        total_observations_sent = 0
        current_window_start = earliest_start
        if individual_state.scan_from and earliest_start < individual_state.scan_from <= highest_date:
            # A previous run ran out of time in an empty stretch: resume after it.
            current_window_start = individual_state.scan_from
        else:
            individual_state.scan_from = None
        saved_scan_from = individual_state.scan_from
        # Only a stretch scanned by an EARLIER run is skipped; within this run each
        # window still queries from the sensor cursors (keeping the accessory settling
        # re-read on every window, GPS on the first), as before.
        resume_from = individual_state.scan_from
        # GPS re-reads its settling margin with the first query of a run. A later
        # window queries from the cursor first, so a dormant dense tag does not
        # re-download the margin on every (often empty, small) window; only when
        # that window returns GPS events, and is therefore about to move the
        # cursors, is it read again as one query that starts at the margin. A
        # late fix that reached Movebank since the previous query would otherwise
        # fall below the id cursor and never be picked up.
        gps_id = MovebankClient.MOVEBANK_SENSOR_TYPE_LABEL_TO_ID["gps"]
        gps_margin_read = False
        fetched_any = False  # a window this run returned events and was sent

        async def send_late_fixes(events, late_flags):
            """Before a fetched window is discarded for being too dense: send the
            late fixes it brought from the settling margin and move the event-id
            cursors past them. They do not depend on the window's size, and the
            retry may not see them again: the denser rate just measured shortens
            the margin. The timestamp cursors do not move (late fixes are at or
            before them); newer records are kept whatever their id, so raising the
            id cursors hides nothing that is still unsent."""
            nonlocal total_observations_sent, fetched_any
            late_events = [event for event, is_late in zip(events, late_flags) if is_late]
            if not late_events:
                return
            late_observations = [
                obs for event in late_events
                if (obs := build_observation(
                    event=event, device_name=device_name, subject_type=action_config.subject_type)) is not None
            ]
            for batch in chunks(late_observations, settings.OBSERVATIONS_BATCH_SIZE):
                await send_observations_to_gundi(observations=batch, integration_id=integration_id)
            _advance_watermarks(
                individual_state, late_events, sensor_type_ids, sensor_type_timestamps, minimum_event_ids)
            total_observations_sent += len(late_observations)
            fetched_any = True
            logger.info(
                f"Sent {len(late_observations)} late records for {log_reference} ahead of an over-cap window.")

        async def save_cursor_state():
            nonlocal saved_scan_from
            _pin_unset_sensor_cursors(individual_state, sensor_type_ids, sensor_type_timestamps, minimum_event_ids)
            await state_manager.set_state(
                integration_id,
                CURSOR_STATE_ACTION_ID,
                json.loads(individual_state.json()),
                source_id=ind.id,
            )
            saved_scan_from = individual_state.scan_from

        # Stop taking new windows well before the runner's hard limit: a window is
        # fetched and sent as a whole, so it must have time to finish once started.
        deadline = time.monotonic() + 0.5 * settings.MAX_ACTION_EXECUTION_TIME

        mb_client = client.MovebankClient(
            base_url=integration.base_url,
            username=auth_config.username,
            password=auth_config.password.get_secret_value(),
        )
        async with mb_client as mb:
            while (current_window_start <= highest_date
                   and total_observations_sent < MAXIMUM_RECORDS_PER_INDIVIDUAL
                   and time.monotonic() < deadline):
                end_at = min(highest_date, current_window_start + batch_window_size)

                # One request per sensor type, each from its own cursor.
                # _advance_watermarks regroups the combined events by each event's
                # own sensor_type_id field; since every request here already filters
                # to a single sensor_type_id, Movebank reliably echoes that same id
                # back on every event it returns.
                events = []
                late_flags = []  # parallel to events: True for a late arrival from a settling margin
                sensor_event_counts = {}  # per-sensor counts for logging + the fetched-any check
                window_interrupted = False
                window_reads_gps_margin = False
                gps_range = (0, 0)  # where the GPS records sit in `events`
                window_started_at = now = None
                waited_before_window = slot_budget.spent
                for sensor_type_id in sensor_type_ids:
                    now = time.monotonic()
                    if window_started_at is None:
                        window_started_at = now
                    if now >= deadline:
                        window_interrupted = True
                        break
                    sensor_start = sensor_type_timestamps[sensor_type_id]
                    if sensor_start > end_at:
                        continue  # this sensor is already past the window
                    margin_start = _query_start_for_sensor(
                        sensor_type_id, sensor_start, minimum_event_ids[sensor_type_id], events_per_hour)
                    margin_deferred = sensor_type_id == gps_id and gps_margin_read
                    if margin_deferred:
                        query_start = sensor_start
                    else:
                        query_start = margin_start
                        if sensor_type_id == gps_id:
                            # Counted as read only once this window is sent (below):
                            # a discarded window must leave it for the retry.
                            window_reads_gps_margin = True
                    if resume_from and query_start == sensor_start:
                        # A sensor that re-reads a settling margin keeps its full query,
                        # so late records below the resume point are still fetched
                        # before its event-id cursor moves past them.
                        query_start = max(query_start, resume_from)
                    count = 0
                    first_index = len(events)  # where this sensor's records start
                    queries = [(query_start, end_at)]
                    try:
                        while queries:
                            range_start, range_end = queries.pop(0)
                            async with wait_for_movebank_slot(
                                    auth_config.username, budget=slot_budget,
                                    ceiling=settings.MOVEBANK_PULL_MAX_CONNECTIONS):
                                # The client's own event-id filter is off (0): the id rule
                                # applies only at or before the timestamp cursor.
                                async for event in mb.get_individual_events_by_time(
                                    study_id=action_config.study_id,
                                    individual_id=ind.id,
                                    timestamp_start=range_start,
                                    timestamp_end=range_end,
                                    sensor_type_ids=[sensor_type_id],
                                    minimum_event_id=0,
                                ):
                                    if not _keep_pulled_event(event, sensor_start, minimum_event_ids[sensor_type_id]):
                                        continue
                                    events.append(event)  # single combined list; no per-sensor copy
                                    # Late only where a margin was re-read: a sensor with
                                    # no earlier records has none, and its first records
                                    # sit exactly at the cursor.
                                    late_flags.append(margin_start < sensor_start
                                                      and not _is_newer_than_cursor(event, sensor_start))
                                    count += 1
                            if margin_deferred and count and margin_start < sensor_start:
                                # This window will move the GPS cursors. Read it again
                                # as one query from the start of the settling margin
                                # through the end of the window, and use only that
                                # answer. One query is one moment in Movebank: anything
                                # that reaches Movebank after it gets a higher event id
                                # than everything in it, so the next query's id rule
                                # still lets it through. Two queries (the window, then
                                # the margin) would leave a gap: a fix arriving between
                                # them with a timestamp inside the window is in neither.
                                margin_deferred = False
                                del events[first_index:], late_flags[first_index:]
                                count = 0
                                queries.append((margin_start, end_at))
                    except NoConnectionSlot:
                        # No slot came free within the run's wait (e.g. a backfill is
                        # saturating the connection budget). Prior
                        # windows already persisted their cursors, so skip cleanly and
                        # resume from the saved cursor on the next scheduled tick —
                        # rather than raising a noisy action failure. This window's
                        # partial fetch is discarded (not yet sent) and re-fetched next
                        # tick; the event-id filter dedups.
                        logger.warning(f"Pull skipped for {log_reference}: no Movebank connection slot")
                        if individual_state.scan_from != saved_scan_from:
                            await save_cursor_state()  # keep this run's empty-stretch progress
                        return await finish(
                            {"skipped": "no_connection_slot", "observations_sent": total_observations_sent},
                            movebank_schedule.NO_SLOT, clear_waiting=False)
                    except MBRateLimitError:
                        # Movebank's 429 retries are exhausted: the same clean skip as
                        # a missing slot (the slot is released on the way out).
                        logger.warning(f"Pull skipped for {log_reference}: rate limited by Movebank")
                        if individual_state.scan_from != saved_scan_from:
                            await save_cursor_state()  # keep this run's empty-stretch progress
                        return await finish(
                            {"skipped": "rate_limited", "observations_sent": total_observations_sent},
                            movebank_schedule.RATE_LIMITED, clear_waiting=False)
                    sensor_event_counts[sensor_type_id] = count
                    if sensor_type_id == gps_id:
                        gps_range = (first_index, first_index + count)

                if window_interrupted:
                    # Out of time mid-window: nothing from it was sent, so drop the
                    # partial fetch and resume from the saved cursor next tick.
                    if (sensor_event_counts and batch_window_size > min_window
                            and _window_fetch_outran_budget(
                                window_started_at, 0.5 * settings.MAX_ACTION_EXECUTION_TIME, now=now,
                                slot_wait_seconds=slot_budget.spent - waited_before_window)):
                        # The fetch itself was too slow for the budget: retry a
                        # smaller window next time so a repeat can still make progress.
                        batch_window_size = max(min_window, batch_window_size / 2)
                        individual_state.window_seconds = batch_window_size.total_seconds()
                        await save_cursor_state()
                    logger.info(f"Stopping {log_reference}: time budget used; resuming from the saved cursor.")
                    break

                if not sensor_event_counts:
                    # Every sensor was already past this window: advance without
                    # touching the saved cursor (v1 behavior).
                    current_window_start = current_window_start + batch_window_size
                    continue

                observations = []
                forward_count = 0  # observations newer than their sensor's cursor
                for event, is_late in zip(events, late_flags):
                    obs = build_observation(
                        event=event, device_name=device_name, subject_type=action_config.subject_type)
                    if obs is not None:
                        observations.append(obs)
                        forward_count += not is_late
                # The margin is a GPS margin: its rate counts GPS records only.
                gps_forward_count = sum(1 for is_late in late_flags[gps_range[0]:gps_range[1]] if not is_late)

                # Overflow guard (as in the backfill): a window too dense to send in
                # one run is discarded, shrunk, and re-fetched; the cursor stays put.
                # Only records newer than the cursor count. Late arrivals from a
                # settling margin are not this window's density: shrinking the
                # window does not reduce them, and the smaller window would then be
                # read as a denser tag and cut the margin short of those very records.
                if forward_count > settings.MAX_RECORDS_PER_PULL_WINDOW and resume_from:
                    # This run resumed after a stretch an earlier run found empty.
                    # A sensor that re-reads its settling margin queries from behind
                    # its cursor, so that query spans the whole stretch, and the
                    # stretch now holds data (a tag back in coverage uploading its
                    # backlog). Shrinking the window only moves the end of that
                    # query. Give up the resume point and walk the stretch again
                    # from the cursors, in windows the guard below can shrink.
                    logger.info(
                        f"Window for {log_reference} over cap ({forward_count} > "
                        f"{settings.MAX_RECORDS_PER_PULL_WINDOW}) on a resumed scan: the skipped stretch now "
                        "holds data; scanning it again from the cursor")
                    await send_late_fixes(events, late_flags)
                    resume_from = None
                    individual_state.scan_from = None
                    current_window_start = earliest_start
                    await save_cursor_state()
                    continue
                if forward_count > settings.MAX_RECORDS_PER_PULL_WINDOW and batch_window_size > min_window:
                    await send_late_fixes(events, late_flags)
                    if gps_forward_count:
                        _note_observed_rate(
                            individual_state,
                            _observed_events_per_hour(gps_forward_count, end_at - current_window_start),
                            datetime.now(tz=timezone.utc))
                        events_per_hour = individual_state.dense_events_per_hour or events_per_hour
                    shrunk = (batch_window_size.total_seconds()
                              * settings.MAX_RECORDS_PER_PULL_WINDOW / forward_count
                              * settings.BACKFILL_WINDOW_SHRINK_SAFETY)
                    batch_window_size = max(min_window, timedelta(seconds=shrunk))
                    individual_state.window_seconds = batch_window_size.total_seconds()
                    await save_cursor_state()
                    logger.info(
                        f"Window for {log_reference} over cap ({forward_count} > "
                        f"{settings.MAX_RECORDS_PER_PULL_WINDOW}); shrunk to {batch_window_size.total_seconds():.0f}s, retrying"
                    )
                    continue
                if forward_count > settings.MAX_RECORDS_PER_PULL_WINDOW:
                    logger.warning(
                        f"Window for {log_reference} at floor ({settings.MIN_BACKFILL_WINDOW_SECONDS}s) still over cap "
                        f"({forward_count} observations); sending anyway"
                    )
                elif len(observations) > settings.MAX_RECORDS_PER_PULL_WINDOW:
                    logger.info(
                        f"Window for {log_reference} carries {len(observations) - forward_count} late records from "
                        f"the settling margin ({len(observations)} observations in all); sending them together"
                    )

                for batch in chunks(observations, settings.OBSERVATIONS_BATCH_SIZE):
                    await send_observations_to_gundi(observations=batch, integration_id=integration_id)

                # Advance per-sensor cursors from what actually came back.
                _advance_watermarks(individual_state, events, sensor_type_ids, sensor_type_timestamps, minimum_event_ids)
                if window_reads_gps_margin:
                    gps_margin_read = True
                if gps_forward_count and not resume_from:
                    # Saved with the cursors below (events were processed). The rest of
                    # this run sizes its margin from it too. Not on a resumed scan: a
                    # sensor that re-reads its margin queries from behind its cursor
                    # there, so these records can span the whole skipped stretch and
                    # would read as a far denser tag than one window's worth.
                    _note_observed_rate(
                        individual_state,
                        _observed_events_per_hour(gps_forward_count, end_at - current_window_start),
                        datetime.now(tz=timezone.utc))
                    events_per_hour = individual_state.dense_events_per_hour or events_per_hour

                logger.info(
                    f"Processed Movebank data for {log_reference}: {len(observations)} observations, "
                    f"events by sensor: {sensor_event_counts}"
                )

                if events:
                    fetched_any = True
                    # Persist cursors whenever events were processed — sends happened
                    # above, and even if the transform dropped every record, advancing
                    # keeps unusable events from being refetched on the next run.
                    individual_state.scan_from = None
                    resume_from = None
                    await state_manager.set_state(
                        integration_id,
                        CURSOR_STATE_ACTION_ID,
                        json.loads(individual_state.json()),
                        source_id=ind.id,
                    )
                    saved_scan_from = None
                else:
                    # Remember how far the empty stretch has been scanned, in case
                    # the run stops before reaching the present.
                    individual_state.scan_from = current_window_start + batch_window_size

                total_observations_sent += len(observations)
                current_window_start = current_window_start + batch_window_size

            reached_now = current_window_start > highest_date
            if reached_now:
                # Scanned up to the present: the next run starts from the sensor cursors again.
                individual_state.scan_from = None
            if individual_state.scan_from != saved_scan_from:
                await save_cursor_state()

        result = {"observations_sent": total_observations_sent}
        if reached_now:
            outcome = movebank_schedule.FETCHED if fetched_any else movebank_schedule.NOTHING_NEW
            return await finish(result, outcome, clear_waiting=True, events_seen=events_at_trigger)
        if total_observations_sent >= MAXIMUM_RECORDS_PER_INDIVIDUAL:
            # Record cap reached before the present: more is waiting, but this
            # bird was served.
            return await finish(result, movebank_schedule.TIME_BUDGET, clear_waiting=True)
        # Out of time before the present (a window was interrupted, or the deadline
        # passed between windows).
        return await finish(result, movebank_schedule.TIME_BUDGET, clear_waiting=fetched_any)
    except Exception:
        if not recorded:
            await finish(None, movebank_schedule.ERROR, clear_waiting=False)
        raise


def _parse_utc(value) -> Optional[datetime]:
    """A UTC datetime from a stored or typed date, or None when it does not parse."""
    try:
        return _ensure_utc(parse_date(value))
    except (TypeError, ValueError, OverflowError):
        return None


async def _reread_for_pull(integration_id: str, individual_id: str, log_reference: str) -> tuple:
    """The bird's stored re-read request for a pull: (request text or None,
    whether it could be read). A Redis error must not fail the pull, so it reads
    as "no request, not readable": the pull carries on as usual and leaves the
    request and the forced flag alone for the next run."""
    try:
        return await movebank_schedule.read_reread(integration_id, individual_id), True
    except Exception as exc:
        logger.warning(f"Could not read the re-read request for {log_reference}; pulling as usual: {exc!r}")
        return None, False


async def _settle_reread(integration_id: str, individual_id: str, *, expected: Optional[str],
                         log_reference: str) -> None:
    """From a pull: remove the request if it is still `expected` and un-force the
    bird, in one atomic step. With `expected` None the flag is removed only if
    there is still no request, so a request queued at this moment keeps its
    flag. A Redis error is logged, not raised; the next run tries again."""
    try:
        await movebank_schedule.swap_reread(integration_id, individual_id, expected=expected, new=None)
    except Exception as exc:
        logger.warning(f"Could not clear the re-read state for {log_reference}: {exc!r}")


def _is_before(event: dict, moment: datetime) -> bool:
    """True when the event's timestamp is strictly before `moment` (False when
    it does not parse)."""
    try:
        return _ensure_utc(parse_date(event.get("timestamp"))) < moment
    except Exception:
        return False


def _reread_request(raw: Optional[str]) -> dict:
    """A stored re-read request as a dict ({} when it is not one)."""
    try:
        request = json.loads(raw) if raw else None
    except ValueError:
        request = None
    return request if isinstance(request, dict) else {}


def _reread_json(request: dict) -> str:
    return json.dumps(request, sort_keys=True)


# Left of the execution limit after a re-read's slot wait and fetching time, for
# sending the last window and saving progress.
REREAD_FINISHING_MARGIN_SECONDS = 30


def _reread_slot_wait_seconds() -> float:
    """REREAD_SLOT_WAIT_SECONDS, cut down so that the wait plus the re-read's
    fetching time (half the execution limit) leaves the finishing margin."""
    longest = 0.5 * settings.MAX_ACTION_EXECUTION_TIME - REREAD_FINISHING_MARGIN_SECONDS
    return max(0.0, min(float(settings.REREAD_SLOT_WAIT_SECONDS), longest))


async def _run_reread(integration, action_config: PullEventsForIndividualConfig, request_raw: str, *,
                      sensor_type_ids: list, finish, log_reference: str,
                      slot_budget: SlotWaitBudget) -> Optional[dict]:
    """Carry out an operator-queued re-read for one individual: fetch each sensor
    again from `from` up to that sensor's own saved cursor (or now, when it has
    none), with no event-id filter, and send it. A sensor whose cursor is at or
    before `from` has nothing to re-read and is skipped. Records already delivered
    are re-sent on purpose; Gundi drops them as duplicates. Progress is saved in
    the request after every window, together with a window size that had to be
    reduced, so a later run does not start again from a window that is too big.
    Every write to the request is a compare-and-swap against the request this
    run last saw (movebank_schedule.swap_reread), so a request the operator
    replaced while this run was working is never overwritten or deleted; the
    next run picks it up. A sensor fetch is cut off at the time budget, and a
    window whose fetch alone used up the budget is halved for the next run.

    The pull cursors do not move. The one write to IndividualState is at the
    end, for a sensor that had no cursor: its cursor is set to where the re-read
    stopped, so the pull that follows carries on from there. Every exit
    records its outcome through `finish`; an unexpected error propagates to the
    caller, which records ERROR. Returns None when there is nothing to re-read
    (the request is dropped and the caller continues with the normal pull)."""
    ind = action_config.individual
    integration_id = str(integration.id)
    now = datetime.now(tz=timezone.utc)
    request = _reread_request(request_raw)

    saved_state = await state_manager.get_state(integration_id, CURSOR_STATE_ACTION_ID, source_id=ind.id)
    try:
        cursor_state = IndividualState.parse_obj(saved_state) if saved_state else None
    except pydantic.ValidationError:
        logger.warning(f"Unreadable cursor state for {log_reference}; re-reading up to now.")
        cursor_state = None
    # Each sensor stops at its own cursor: one stale or pinned cursor must not cut
    # the others' range short. A sensor with no cursor stops at "now" as it was
    # when the re-read first ran, kept in the request: the regular pull is paused
    # meanwhile, so a stop that moved to the present on every run could stay ahead
    # of the re-read for good on a tag that reports faster than it can be re-sent.
    saved_stops = request.get("stops") if isinstance(request.get("stops"), dict) else {}
    sensor_stop, fixed_stops = {}, {}
    for stid in sensor_type_ids:
        ts = cursor_state.get_sensor_state(stid).latest_timestamp if cursor_state is not None else None
        if ts is not None:
            sensor_stop[stid] = _ensure_utc(ts)
            continue
        stop = _parse_utc(saved_stops.get(str(stid))) or now
        sensor_stop[stid] = stop
        fixed_stops[str(stid)] = stop.isoformat()

    window_start = _parse_utc(request.get("from"))
    if window_start is not None:
        # Nothing exists before the bird's first record: a start years earlier
        # would walk every empty window from there while live pulling waits.
        window_start = _clamp_start_to_first_record(window_start, ind)
    if window_start is not None:
        sensor_stop = {stid: stop for stid, stop in sensor_stop.items() if stop > window_start}
    if window_start is None or not sensor_stop:
        logger.warning(
            f"Nothing to re-read for {log_reference} from {request.get('from')!r}: no sensor's cursor is past "
            "the requested start (or it is not a date); the re-read is dropped and the pull continues.")
        # Dropped only if it is still this request; one queued meanwhile stays.
        await _settle_reread(integration_id, ind.id, expected=request_raw, log_reference=log_reference)
        return None
    stop_at = max(sensor_stop.values())
    first_window_start = window_start

    # The bird's usual window size, as in the steady-state pull.
    window = _compute_batch_window(ind.number_of_events, (now - ind.timestamp_start).total_seconds())
    if cursor_state is not None and cursor_state.window_seconds:
        window = min(window, timedelta(seconds=cursor_state.window_seconds))
    min_window = timedelta(seconds=settings.MIN_BACKFILL_WINDOW_SECONDS)
    # A window an earlier run of this re-read had to reduce.
    reduced_seconds = request.get("window_seconds")
    if isinstance(reduced_seconds, (int, float)) and not isinstance(reduced_seconds, bool) and reduced_seconds > 0:
        window = max(min_window, min(window, timedelta(seconds=reduced_seconds)))
    else:
        reduced_seconds = None
    windows_sent = 0
    replaced = False  # also set when progress could not be stored (store_failed)
    store_failed = False

    async def seed_missing_cursors() -> None:
        """A sensor with no cursor was re-read up to a fixed moment, possibly days
        ago. Left without a cursor, the pull would start from its lookback before
        now and skip everything in between, so the sensor gets a cursor.

        The cursor is set one settling margin before that moment (not earlier
        than the re-read's start), with no event id: records with timestamps
        before the stop can still reach Movebank after the re-read looked, and a
        cursor at the stop itself would leave them behind for good. The pull
        sends that stretch again; Gundi drops the duplicates.

        Called before the request is deleted: if this write fails the request is
        still there and the next run does it again. The state is read again here
        and only missing cursors are filled in, so what a backfill wrote during
        this run is kept."""
        if not fixed_stops:
            return
        floor = _parse_utc(request.get("start")) or first_window_start
        saved = await state_manager.get_state(integration_id, CURSOR_STATE_ACTION_ID, source_id=ind.id)
        try:
            state = IndividualState.parse_obj(saved) if saved else None
        except pydantic.ValidationError:
            state = None
        if state is None:
            state = IndividualState(
                individual_id=ind.id, study_id=action_config.study_id, local_identifier=ind.local_identifier)
            # The pull now owns everything from the re-read's start (just sent);
            # a later backfill needs this floor to know what is left to fill.
            state.coverage_start = floor
        for stid, stop in fixed_stops.items():
            if state.get_sensor_state(int(stid)).latest_timestamp is None:
                seed = datetime.fromisoformat(stop) - timedelta(hours=settings.GPS_SETTLING_HOURS)
                state.update_sensor_state(int(stid), max(seed, floor), 0)
        await state_manager.set_state(
            integration_id, CURSOR_STATE_ACTION_ID, json.loads(state.json()), source_id=ind.id)

    async def save_progress(new_request: Optional[dict]) -> bool:
        """Store progress (None: the re-read is finished) unless the request is
        no longer the one this run last saw. False when it was replaced."""
        nonlocal request_raw, store_failed
        new_raw = _reread_json(new_request) if new_request is not None else None
        try:
            swapped = await movebank_schedule.swap_reread(
                integration_id, ind.id, expected=request_raw, new=new_raw)
        except Exception as exc:
            # A Redis error must not fail the pull. The run ends as in progress;
            # the next one starts from the last progress that was stored, so a
            # window sent just before this may be sent again.
            logger.warning(f"Could not save re-read progress for {log_reference}: {exc!r}")
            store_failed = True
            return False
        if not swapped:
            return False
        request_raw = new_raw
        return True

    def progress_request() -> dict:
        saved = {"from": window_start.isoformat()}
        if request.get("start"):
            saved["start"] = request["start"]  # the operator's date; `from` is progress
        if reduced_seconds is not None:
            saved["window_seconds"] = reduced_seconds
        if fixed_stops:
            saved["stops"] = fixed_stops
        return saved

    logger.info(
        f"Re-reading {log_reference} from {window_start.isoformat()} to "
        + ", ".join(f"{stop.isoformat()} (sensor {stid})" for stid, stop in sensor_stop.items()) + ".")

    device_name = _display_name(ind)
    auth_config = client.get_auth_config(integration)
    observations_sent = 0
    fetching_started_at = time.monotonic()

    def time_left() -> float:
        """Of the re-read's time for fetching. Time spent waiting for a
        connection slot is not fetching and is given back."""
        return (fetching_started_at + 0.5 * settings.MAX_ACTION_EXECUTION_TIME
                + slot_budget.spent - time.monotonic())

    mb_client = client.MovebankClient(
        base_url=integration.base_url,
        username=auth_config.username,
        password=auth_config.password.get_secret_value(),
    )
    async with mb_client as mb:
        while (window_start < stop_at
               and observations_sent < MAXIMUM_RECORDS_PER_INDIVIDUAL
               and time_left() > 0):
            window_end = min(window_start + window, stop_at)
            events = []
            window_started_at = time.monotonic()
            waited_before_window = slot_budget.spent
            window_interrupted = False
            try:
                for sensor_type_id, sensor_stop_at in sensor_stop.items():
                    if window_start >= sensor_stop_at:
                        continue  # this sensor's range is already read
                    remaining = time_left()
                    if remaining <= 0:
                        window_interrupted = True
                        break
                    # The fetch below waits for its slot first, so its cut-off
                    # allows for the longest wait still open to this run.
                    remaining += slot_budget.remaining

                    async def _fetch_sensor(sensor_type_id=sensor_type_id, sensor_stop_at=sensor_stop_at):
                        async with wait_for_movebank_slot(
                                auth_config.username, budget=slot_budget,
                                ceiling=settings.MOVEBANK_PULL_MAX_CONNECTIONS):
                            async for event in mb.get_individual_events_by_time(
                                study_id=action_config.study_id,
                                individual_id=ind.id,
                                timestamp_start=window_start,
                                timestamp_end=min(window_end, sensor_stop_at),
                                sensor_type_ids=[sensor_type_id],
                                minimum_event_id=1,
                            ):
                                events.append(event)

                    # The fetch itself is cut off at the time budget (as in the
                    # backfill): unbounded, a slow fetch would run into the
                    # runner's hard timeout with no progress saved, and the same
                    # window would be tried again on every run.
                    fetch_task = asyncio.ensure_future(_fetch_sensor())
                    try:
                        done, _ = await asyncio.wait({fetch_task}, timeout=remaining)
                    except asyncio.CancelledError:
                        await _cancel_fetch(fetch_task)
                        raise
                    if done:
                        fetch_task.result()  # re-raises the fetch's own error unchanged
                    else:
                        await _cancel_fetch(fetch_task)
                        window_interrupted = True
                        break
            except NoConnectionSlot:
                # The partial window is dropped; the request keeps the progress saved so far.
                logger.warning(f"Re-read paused for {log_reference}: no Movebank connection slot")
                return await finish(
                    {"skipped": "no_connection_slot", "reread": "in_progress", "observations_sent": observations_sent},
                    movebank_schedule.NO_SLOT, clear_waiting=False)
            except MBRateLimitError:
                logger.warning(f"Re-read paused for {log_reference}: rate limited by Movebank")
                return await finish(
                    {"skipped": "rate_limited", "reread": "in_progress", "observations_sent": observations_sent},
                    movebank_schedule.RATE_LIMITED, clear_waiting=False)

            if window_interrupted:
                # Out of time mid-window: nothing from it was sent, so the partial
                # fetch is dropped. If fetching this window alone used up the
                # budget, the next run must try a smaller one or it would stall
                # here on every run.
                if window > min_window and _window_fetch_outran_budget(
                        window_started_at, 0.5 * settings.MAX_ACTION_EXECUTION_TIME,
                        slot_wait_seconds=slot_budget.spent - waited_before_window):
                    window = max(min_window, window / 2)
                    reduced_seconds = window.total_seconds()
                    logger.info(
                        f"Re-read window for {log_reference} outran the time budget; "
                        f"halved to {reduced_seconds:.0f}s for the next run")
                    if not await save_progress(progress_request()):
                        replaced = True
                break

            # The Movebank client reads accessory data from an hour before the start
            # it is given. Those records belong to the window before this one (or
            # lie before the requested start): counting them would keep every
            # window of a dense tag over the cap however small it gets.
            events = [event for event in events if not _is_before(event, window_start)]
            observations = [
                obs for event in events
                if (obs := build_observation(
                    event=event, device_name=device_name, subject_type=action_config.subject_type
                )) is not None
            ]
            if len(observations) > settings.MAX_RECORDS_PER_PULL_WINDOW and window > min_window:
                window = max(min_window, window / 2)
                reduced_seconds = window.total_seconds()
                logger.info(
                    f"Re-read window for {log_reference} over cap ({len(observations)} > "
                    f"{settings.MAX_RECORDS_PER_PULL_WINDOW}); halved to {window.total_seconds():.0f}s, retrying"
                )
                # Saved now: if the time budget ends before a window is sent, the
                # next run must not start again from the window that was too big.
                if not await save_progress(progress_request()):
                    replaced = True
                    break
                continue

            for batch in chunks(observations, settings.OBSERVATIONS_BATCH_SIZE):
                await send_observations_to_gundi(observations=batch, integration_id=integration_id)
            observations_sent += len(observations)
            windows_sent += 1
            window_start = window_end
            done = window_start >= stop_at
            if done:
                await seed_missing_cursors()
            if not await save_progress(None if done else progress_request()):
                replaced = True
                break

    if replaced:
        if not store_failed:
            # The operator queued another start (or cancelled) while this run was
            # working. Their request and the forced flag are untouched.
            logger.info(
                f"Re-read request for {log_reference} changed during the run; "
                f"the next run follows it ({observations_sent} observations sent this run).")
        return await finish({"reread": "in_progress", "observations_sent": observations_sent},
                            movebank_schedule.REREAD, clear_waiting=windows_sent > 0)
    if window_start >= stop_at:
        logger.info(f"Re-read finished for {log_reference}: {observations_sent} observations sent.")
        # Recorded as due now, not as a successful pull: the regular pull has not
        # run since the re-read began, so it must not wait out a recheck interval.
        return await finish({"reread": "done", "observations_sent": observations_sent},
                            movebank_schedule.REREAD, clear_waiting=True, events_seen=None)
    logger.info(
        f"Re-read of {log_reference} continues next run from {window_start.isoformat()} "
        f"({observations_sent} observations sent this run)."
    )
    # The waiting mark is cleared only when a window went out: a re-read that
    # keeps running out of time without sending anything must show up as overdue.
    return await finish({"reread": "in_progress", "observations_sent": observations_sent},
                        movebank_schedule.REREAD, clear_waiting=windows_sent > 0)


def _reread_start(value: str) -> datetime:
    """The operator's re-read start as a UTC datetime; it must be a date in the past."""
    start = _parse_utc(value)
    if start is None:
        raise ValueError(f"start must be a date such as 2026-12-01, got {value!r}")
    if start >= datetime.now(tz=timezone.utc):
        raise ValueError(f"start must be in the past, got {value!r}")
    return start


async def _cancel_rereads(integration_id: str, individual_ids) -> dict:
    """Remove the queued re-read of each listed individual and un-force it. A
    re-read that is running stops after the window it is sending, and the bird
    goes back to its normal pull. Needs no Movebank call, and works whatever
    the connection's pull settings are."""
    cancelled, not_queued = [], []
    for individual_id in dict.fromkeys(individual_ids):
        for _ in range(5):
            existing_raw = await movebank_schedule.read_reread(integration_id, individual_id)
            if existing_raw is None:
                not_queued.append(individual_id)
                break
            if await movebank_schedule.swap_reread(integration_id, individual_id, expected=existing_raw, new=None):
                cancelled.append(individual_id)
                break
        else:
            raise IntegrationRateLimitError(
                f"The re-read request for individual {individual_id} kept changing; try again.")
    logger.info(f"Re-read cancelled for {cancelled}; nothing queued for {not_queued}")
    return {"cancelled": cancelled, "not_queued": not_queued}


@action_title("(4) Re-read Movebank Data for Individuals")
@activity_logger()
async def action_reread_individuals(integration, action_config: RereadIndividualsConfig):
    """Queue a re-read from `start` for each listed individual and force it due.
    Nothing is fetched here: each individual's next pull carries out its re-read
    (see _run_reread). A queued request is only replaced by an earlier start.
    With `cancel` set it removes the listed individuals' queued requests instead.
    The request and the forced flag are written in one atomic step; a Redis
    failure fails the action."""
    integration_id = str(integration.id)
    if action_config.cancel:
        return await _cancel_rereads(integration_id, action_config.individual_ids)
    start = _reread_start(action_config.start)
    # A re-read is carried out by this connection's own pull, which only ever
    # pulls its configured study. A request for another study would be stored
    # and reported as queued but never run.
    pull_config = find_config_for_action(configurations=integration.configurations, action_id="pull_observations")
    pulled_study = str((pull_config.data or {}).get("study_id") or "") if pull_config else ""
    if not pulled_study:
        raise ValueError(
            "This connection has no Pull Observations configuration with a study, so a re-read would never run.")
    if str(action_config.study_id) != pulled_study:
        raise ValueError(
            f"This connection pulls study {pulled_study}; a re-read for study {action_config.study_id} "
            "would never run. Use the connection that pulls that study.")
    if not (pull_config.data or {}).get("run_on_schedule", True):
        raise ValueError(
            "Scheduled pulling is turned off for this connection (Pull Observations, 'run on schedule'), "
            "so a re-read would not run. Turn it on first.")

    auth_config = client.get_auth_config(integration)
    mb_client = client.MovebankClient(
        base_url=integration.base_url,
        username=auth_config.username,
        password=auth_config.password.get_secret_value(),
    )
    try:
        async with mb_client as mb:
            async with wait_for_movebank_slot(
                    auth_config.username, wait_seconds=settings.STUDY_LISTING_SLOT_WAIT_SECONDS):
                individual_rows = await mb.get_individuals_by_study(study_id=action_config.study_id)
    except NoConnectionSlot:
        # Retryable provider capacity: the operator tries again shortly.
        raise IntegrationRateLimitError(BUSY_MESSAGE) from None
    listed = {ind.id for ind in generate_individuals(individual_rows)}

    queued, unchanged, unknown = [], [], []
    for individual_id in dict.fromkeys(action_config.individual_ids):
        if individual_id not in listed:
            unknown.append(individual_id)
            continue
        # Compare-and-swap, so a pull saving its re-read progress at this moment
        # cannot overwrite this request, nor this one a request just queued.
        for _ in range(5):
            existing_raw = await movebank_schedule.read_reread(integration_id, individual_id)
            existing = _reread_request(existing_raw)
            # Compared with the date the operator first asked for, not with
            # `from`, which a running re-read moves forward as it progresses:
            # asking again for the same date must not start it over.
            existing_start = _parse_utc(existing.get("start") or existing.get("from"))
            if existing_start is not None and existing_start <= start:
                unchanged.append(individual_id)
                break
            new_request = {"from": start.isoformat(), "start": start.isoformat()}
            if existing.get("window_seconds"):
                # Keep a window size a running re-read already had to reduce for this bird.
                new_request["window_seconds"] = existing["window_seconds"]
            if existing.get("stops"):
                new_request["stops"] = existing["stops"]  # and where it was going to stop
            if await movebank_schedule.swap_reread(
                    integration_id, individual_id, expected=existing_raw, new=_reread_json(new_request)):
                queued.append(individual_id)  # the swap also forces the bird due
                break
        else:
            raise IntegrationRateLimitError(
                f"The re-read request for individual {individual_id} kept changing; try again.")
    # A request that was already queued is forced again: if forcing failed when
    # it was first queued, running the action again repairs it. A Redis failure
    # here fails the action, so "unchanged" is never reported without the flag.
    if unchanged:
        await movebank_schedule.force_due(integration_id, unchanged, raise_errors=True)

    logger.info(
        f"Re-read from {start.isoformat()} for study {action_config.study_id}: queued {queued}, "
        f"unchanged {unchanged}, unknown {unknown}"
    )
    return {"queued": queued, "unchanged": unchanged, "unknown_individual_ids": unknown}


def _backfill_dry_run_report(job_id, action_config, individuals, ranges, queued, skipped_existing, now) -> dict:
    """What a backfill with this config would do, without doing it. One row per
    individual: its first Movebank record, the coverage floor recorded so far
    (None when it has never been pulled), the start the backfill would use, and
    the span still missing. Sorted so the largest gaps come first."""
    queued_ids = {i.id for i in queued}
    skipped = set(skipped_existing)
    rows = []
    for i in individuals:
        ts = i.timestamp_start
        first = _ensure_utc(ts if isinstance(ts, datetime) else parse_date(ts)) if ts else None
        if i.id in skipped:
            rows.append({"individual_id": i.id, "local_identifier": i.local_identifier,
                         "first_record": first.isoformat() if first else None, "coverage_floor": None,
                         "status": "skipped_existing", "days_missing": None})
            continue
        start_dt, end_dt = ranges[i.id]
        never_pulled = end_dt == now
        missing = max(0, (end_dt - start_dt).days) if i.id in queued_ids else 0
        rows.append({
            "individual_id": i.id, "local_identifier": i.local_identifier,
            "first_record": first.isoformat() if first else None,
            "coverage_floor": None if never_pulled else end_dt.isoformat(),
            "would_start": start_dt.isoformat(),
            "status": "needs_backfill" if i.id in queued_ids else "covered",
            "days_missing": missing,
        })
    rows.sort(key=lambda r: (-(r["days_missing"] or 0), r["local_identifier"] or ""))
    needs = sum(1 for r in rows if r["status"] == "needs_backfill")
    covered = sum(1 for r in rows if r["status"] == "covered")
    logger.info(
        f"Backfill {job_id} dry run for study {action_config.study_id}: {needs} of {len(rows)} individuals "
        f"need a backfill ({sum(r['days_missing'] or 0 for r in rows)} individual-days missing), "
        f"{covered} covered, {len(skipped)} skipped (history but no coverage floor)"
    )
    return {"job_id": job_id, "dry_run": True, "individuals": len(rows), "needs_backfill": needs,
            "covered": covered, "skipped_existing": len(skipped), "report": rows}


def _resolve_start(start, ind) -> datetime:
    """A concrete datetime for this individual: the operator's date, or for
    'all' the individual's earliest record (falling back to the lookback floor).

    `start` is the validated config value — the literal "all", or a date string
    (BackfillConfig.start). A datetime is also accepted for programmatic callers.
    """
    if isinstance(start, datetime):
        return _clamp_start_to_first_record(_ensure_utc(start), ind)
    if isinstance(start, str) and start.strip().lower() != "all":
        return _clamp_start_to_first_record(_ensure_utc(parse_date(start)), ind)
    # "all": the individual's first record itself. Deliberately NOT the clamp
    # margin: completed "all" runs recorded coverage_start == timestamp_start,
    # and a margin here would re-queue a one-day sliver for every such
    # individual on each re-run.
    if ind.timestamp_start:
        return ind.timestamp_start
    return datetime.now(tz=timezone.utc) - timedelta(days=3650)  # ~10y floor


def _clamp_start_to_first_record(start: datetime, ind) -> datetime:
    """Pull an operator's start up to the individual's first Movebank record
    (minus BACKFILL_START_CLAMP_MARGIN_SECONDS) when it lies earlier.

    Movebank reports `timestamp_start` per individual; nothing exists before
    it, so a 2016 start on a tag deployed in 2021 would otherwise send the
    cascade through five years of empty windows after the real data is done.
    The margin covers the row's second-level truncation and any event that
    predates the deployment summary.
    """
    if not ind.timestamp_start:
        return start
    floor = ind.timestamp_start - timedelta(seconds=settings.BACKFILL_START_CLAMP_MARGIN_SECONDS)
    if start < floor:
        logger.debug(
            f"Backfill start {start.isoformat()} for individual {ind.id} precedes its first "
            f"Movebank record {ind.timestamp_start.isoformat()}; clamped to {floor.isoformat()}"
        )
        return floor
    return start


async def _seed_pull_cursor_at_end(integration_id: str, study_id: str, ind, end: datetime) -> None:
    """Claim [end, +inf) for the steady-state pull cursor before backfill starts.

    Without this, an individual with no existing pull cursor lets the */10
    pull compute its own lookback-based start and reach back into the range
    backfill is about to cover — shipping duplicate observations, since
    loaded_at doesn't dedup them.
    """
    state = IndividualState(individual_id=ind.id, study_id=study_id, local_identifier=ind.local_identifier)
    state.coverage_start = end  # pull owns [end, +inf); everything before is backfill's to fill
    for stid in _supported_sensor_type_ids(ind):
        state.update_sensor_state(stid, end, 0)
    await state_manager.set_state(integration_id, CURSOR_STATE_ACTION_ID, json.loads(state.json()), source_id=ind.id)


@action_title("(3) Backfill Movebank Data for a Study")
@activity_logger()
async def action_backfill(integration, action_config: BackfillConfig):
    integration_id = str(integration.id)
    now = datetime.now(tz=timezone.utc)

    # Deterministic job id from the USER-SUPPLIED parameters only: a redelivered
    # backfill command resumes the same job, and a later cancel/restart with the
    # same parameters targets it. Deliberately NOT derived from the fetched
    # study membership — that can drift while a whole-study job runs, which
    # would hash a cancel to a different id than the job it's aimed at.
    # individual_ids arrives deduped and sorted (BackfillConfig canonicalises it),
    # so equivalent spellings of the same request hash to the same job.
    ids_repr = action_config.individual_ids or "all"
    job_seed = f"{action_config.study_id}:{ids_repr}:{action_config.start}"
    job_id = "job-" + hashlib.sha256(job_seed.encode()).hexdigest()[:12]
    job = BackfillJob(integration_id, job_id)

    if action_config.cancel:
        # Operator stop: flag the job so nothing new dispatches and every
        # in-flight individual unwinds at its next step (they carry their
        # config in the PubSub message, so Redis cleanup alone can't stop
        # them — see action_backfill_events_for_individual's entry check).
        # Handled before any Movebank traffic: cancel stays usable even when
        # Movebank itself is down or saturated.
        if not await job.exists():
            logger.info(f"Backfill {job_id}: cancel requested but no active job")
            return {"job_id": job_id, "cancelled": False, "active": False}
        snap = await job.snapshot()
        await job.cancel()
        if snap["in_flight"] > 0:
            logger.warning(
                f"Backfill {job_id}: cancelled — dropped {snap['pending_remaining']} pending "
                f"individuals; {snap['in_flight']} in flight will stop at their next step"
            )
        else:
            # Nothing in flight to observe the flag and retire the job, so do it
            # here. Still a TTL'd tombstone rather than an outright delete: a
            # duplicate delivery of an already-finalized step can arrive after
            # in_flight has hit 0, and must not restart the cascade.
            await job.retire_cancelled(ttl_seconds=settings.CANCELLED_JOB_TOMBSTONE_SECONDS)
            logger.warning(f"Backfill {job_id}: cancelled idle job — retired with a tombstone")
        return {"job_id": job_id, "cancelled": True,
                "pending_cleared": snap["pending_remaining"], "in_flight": snap["in_flight"]}

    auth_config = client.get_auth_config(integration)
    mb_client = client.MovebankClient(
        base_url=integration.base_url,
        username=auth_config.username,
        password=auth_config.password.get_secret_value(),
    )
    async with mb_client as mb:
        async with movebank_slot(auth_config.username):
            rows = await mb.get_individuals_by_study(study_id=action_config.study_id)
    individuals = list(generate_individuals(rows))
    if action_config.individual_ids:
        wanted = set(action_config.individual_ids)
        individuals = [i for i in individuals if i.id in wanted]

    if action_config.restart:
        # Operator recovery: wipe the deterministic job's state and its
        # per-individual backfill watermarks so it re-seeds and re-runs from
        # `start`, instead of returning already_active forever on a wedged job.
        await job.clear()
        for i in individuals:
            await state_manager.delete_state(
                integration_id, BACKFILL_WATERMARK_ACTION_ID, source_id=f"{job_id}.{i.id}"
            )
        await state_manager.delete_state(integration_id, f"backfill_progress.{job_id}")
        logger.warning(
            f"Backfill {job_id}: restart requested — cleared prior job state and watermarks"
        )

    # Idempotent seed: a redelivered/double-clicked backfill command hashes to
    # the SAME job_id. If that job is already active, re-seeding would
    # re-zero its counters and re-RPUSH individuals that are already in
    # flight or already dispatched — double-dispatching them. Bail out early.
    if not action_config.dry_run and await job.exists():
        snap = await job.snapshot()
        if await job.is_cancelled():
            # A cancelled job (possibly just its TTL'd tombstone) occupies this
            # job_id. While its in-flight steps are still unwinding, re-seeding
            # would double-dispatch exactly those individuals — refuse.
            if snap["in_flight"] > 0:
                logger.info(
                    f"Backfill {job_id}: cancelled job still draining "
                    f"({snap['in_flight']} in flight); not re-seeding"
                )
                return {"job_id": job_id, "cancelled_draining": True, "in_flight": snap["in_flight"]}
            # Fully drained: this run is an intentional re-start of the same
            # backfill, so drop the tombstone and seed fresh below. Retained
            # watermarks make each individual resume where cancel stopped it.
            await job.clear()
            logger.info(f"Backfill {job_id}: prior run was cancelled and has drained; seeding fresh")
        elif snap["in_flight"] == 0 and snap["pending_remaining"] > 0:
            # A prior invocation seeded the job (meta + pending) but crashed
            # before/while dispatching — nothing is in flight yet work is still
            # queued. There's no PubSub redelivery to restart it, so a re-run
            # would otherwise return already_active forever. Resume instead:
            # dispatch up to K from the pending queue (configs were stored at
            # seed time; _dispatch_backfill_individual skips any that are missing).
            logger.info(
                f"Backfill {job_id}: resuming stalled job "
                f"({snap['pending_remaining']} pending, none in flight)"
            )
            k = action_config.backfill_max_concurrency or settings.BACKFILL_MAX_CONCURRENCY
            dispatched = 0
            while dispatched < k:
                next_id = await job.next_individual()
                if next_id is None:
                    break
                await _dispatch_backfill_individual(integration_id, job, next_id)
                dispatched += 1
            return {"job_id": job_id, "resumed": True, "dispatched": dispatched}
        else:
            logger.info(f"Backfill {job_id}: job already active, skipping re-seed")
            return {"job_id": job_id, "already_active": True}

    # Resolve each individual's backfill end from its steady-state coverage
    # floor. Backfill fills [start, end); the pull owns [end, +inf).
    #   - no cursor            -> end = now, and seed the pull cursor at now
    #   - coverage_start set   -> end = coverage_start (fill history behind the pull)
    #   - legacy seed (all event_id 0, no coverage_start) -> end = its timestamp
    #   - legacy real cursor (event_id > 0, no coverage_start) -> skip (unknown floor)
    # Parse the operator's start once; "all" stays the literal and resolves
    # per individual to its first record.
    operator_start = action_config.start
    if isinstance(operator_start, str) and operator_start.strip().lower() != "all":
        operator_start = _ensure_utc(parse_date(operator_start))
    ranges = {}
    seed_needed = set()
    skipped_existing = []
    for i in individuals:
        saved = await state_manager.get_state(integration_id, CURSOR_STATE_ACTION_ID, source_id=i.id)
        if not saved:
            end_dt = now
            seed_needed.add(i.id)
        else:
            state = IndividualState.parse_obj(saved)
            if state.coverage_start is not None:
                end_dt = state.coverage_start
            elif all((ss.highest_event_id or 0) == 0 for ss in state.sensor_states.values()):
                stamps = [ss.latest_timestamp for ss in state.sensor_states.values() if ss.latest_timestamp]
                end_dt = min(stamps) if stamps else now
            else:
                skipped_existing.append(i.id)
                continue
            latest = max((ss.latest_timestamp for ss in state.sensor_states.values() if ss.latest_timestamp), default=None)
            has_real_coverage = any((ss.highest_event_id or 0) > 0 for ss in state.sensor_states.values())
            if has_real_coverage and latest and end_dt > latest - timedelta(hours=settings.ACCESSORY_SETTLING_HOURS):
                logger.warning(
                    f"Backfill {job_id}/{i.id}: coverage span is below the accessory settling "
                    "margin; accessory rows near the boundary may duplicate."
                )
        ranges[i.id] = (_resolve_start(operator_start, i), end_dt)
    if skipped_existing:
        logger.warning(
            f"Backfill {job_id}: skipped {len(skipped_existing)} individuals with existing collection "
            "history but no recorded coverage floor; clear their cursor to force a full backfill."
        )

    # Only individuals with a non-empty range are worth queuing.
    queued = [i for i in individuals if i.id in ranges and ranges[i.id][0] < ranges[i.id][1]]
    if isinstance(operator_start, datetime):
        range_repr = f"[{action_config.start} (clamped to each individual's first record) .. per-individual coverage floor)"
        clamped = [i for i in queued if ranges[i.id][0] > operator_start]
        if clamped:
            logger.info(
                f"Backfill {job_id}: start {operator_start.date()} precedes the first Movebank record of "
                f"{len(clamped)} of {len(queued)} individuals; their start was clamped to that record "
                f"(earliest {min(ranges[i.id][0] for i in clamped).date()})"
            )
    else:
        range_repr = "[each individual's first record .. per-individual coverage floor)"
    if action_config.dry_run:
        # Audit only: report the plan the seed below would act on, per
        # individual, and touch nothing (no job, no cursors, no dispatch).
        return _backfill_dry_run_report(job_id, action_config, individuals, ranges, queued, skipped_existing, now)

    await job.seed([i.id for i in queued], total=len(queued), range_repr=range_repr)

    logger.info(f"Backfill {job_id} for study {action_config.study_id}: {len(queued)} individuals, range {range_repr}")

    # Store each queued individual's sub-action config up front, so the rolling
    # dispatch (here and from the sub-action's finalize step) always reads
    # from the same place regardless of when an individual is popped. Also
    # claim the pull cursor's floor for individuals that don't have one yet,
    # so a concurrent steady-state pull run can't reach back into the range
    # backfill is about to cover (see _seed_pull_cursor_at_end).
    for i in queued:
        start_dt, end_dt = ranges[i.id]
        # Only fresh individuals need a boundary-claim seed; an already-cursored
        # individual's cursor already owns [coverage_start, +inf).
        if i.id in seed_needed:
            await _seed_pull_cursor_at_end(integration_id, action_config.study_id, i, end_dt)
        await job.put_individual_config(
            i.id,
            BackfillEventsForIndividualConfig(
                study_id=action_config.study_id, individual=i,
                job_id=job_id, start=start_dt, end=end_dt,
            ).json(),
        )

    k = action_config.backfill_max_concurrency or settings.BACKFILL_MAX_CONCURRENCY
    dispatched = 0
    while dispatched < k:
        next_id = await job.next_individual()
        if next_id is None:
            break
        await _dispatch_backfill_individual(integration_id, job, next_id)
        dispatched += 1

    return {
        "job_id": job_id, "individuals": len(queued), "dispatched": dispatched,
        "skipped_existing": len(skipped_existing),
    }


def _next_step(action_config: BackfillEventsForIndividualConfig) -> BackfillEventsForIndividualConfig:
    """The config to publish for this individual's next step (step_seq + 1)."""
    return action_config.copy(update={"step_seq": action_config.step_seq + 1})


async def _delay_before_retrigger(base_seconds: int) -> None:
    """Wait inside the step before re-publishing it, +/-50% jitter, capped at 60s
    so a late refusal still finishes under the step's hard cancel."""
    if base_seconds <= 0:
        return
    await asyncio.sleep(min(60.0, base_seconds * random.uniform(0.5, 1.5)))


async def _dispatch_backfill_individual(integration_id, job, individual_id):
    """Read the stored per-individual config and trigger the sub-action.

    Single dispatch path used both for the backfill action's first wave and
    for the sub-action's rolling dispatch-next on completion. If an
    individual's config is missing (e.g. a lost/evicted Redis entry), this
    advances to the next pending individual instead of stalling the driver
    chain — bounded by the queue's length at call time so a fully-missing
    configs hash can't loop forever.
    """
    snap = await job.snapshot()
    max_attempts = snap["pending_remaining"] + 1  # +1 for the individual_id passed in
    for _ in range(max_attempts):
        if individual_id is None:
            return
        blob = await job.get_individual_config(individual_id)
        if blob is not None:
            cfg = BackfillEventsForIndividualConfig.parse_raw(blob).copy(
                update={"step_seq": 0, "run_id": await job.run_id()}
            )
            await job.reset_steps(individual_id)
            await job.incr_in_flight()
            try:
                await trigger_action(integration_id=integration_id, action_id=BACKFILL_ACTION_ID, config=cfg)
            except Exception:
                # Publish failed (e.g. commands topic unset, transient PubSub
                # error). Roll back the increment and return the individual to
                # the queue so it isn't lost — an inflated in_flight would also
                # block the resume path (which keys on in_flight == 0). Re-raise
                # so a persistent failure stays visible; state is now consistent
                # for a later resume.
                await job.decr_in_flight()
                await job.requeue(individual_id)
                raise
            return
        logger.warning(f"Backfill {job.job_id}: no stored config for individual {individual_id}; skipping")
        individual_id = await job.next_individual()
    logger.warning(f"Backfill {job.job_id}: exhausted pending queue looking for a valid config to dispatch")


async def _merge_backfill_into_pull_cursor(
        integration_id, ind, action_config, state, *, coverage_start, lower_only=False, create_if_missing=True
):
    """Merge the backfill watermark FORWARD into the steady-state pull cursor and
    set its coverage floor.

    Per sensor, take max(existing, backfill) on both the timestamp and the
    highest event id. This carries backfill's event-ids forward — so the pull's
    accessory settling re-read dedups against them — without ever moving a
    running pull's cursor backward (action_backfill may already have claimed a
    forward cursor at job start via _seed_pull_cursor_at_end, and a live pull may
    have advanced it further while backfill ran). In reverse backfill the sent
    windows are processed newest-first, so `state` holds the most-recent
    event-ids (see _advance_watermarks' cumulative-max) — exactly what the
    settling re-read needs to filter the seam.

    coverage_start handling:
      - lower_only=False (success finalize): set coverage_start = coverage_start
        (the backfill's `start` — full coverage claimed down to there).
      - lower_only=True (abandon): only lower coverage_start toward the reached
        floor; never raise it, so a prior deeper backfill's floor is preserved.

    create_if_missing=False (abandon) skips writing entirely when no pull cursor
    exists yet — in production the seed always ran first, and we don't want a
    caller that skipped the seed to materialise a cursor here.
    """
    existing_raw = await state_manager.get_state(integration_id, CURSOR_STATE_ACTION_ID, source_id=ind.id)
    if not existing_raw and not create_if_missing:
        return
    existed = bool(existing_raw)
    existing_state = IndividualState.parse_obj(existing_raw) if existing_raw else IndividualState(
        individual_id=ind.id, study_id=action_config.study_id, local_identifier=ind.local_identifier
    )
    # Track whether anything actually changes: this key is also written by the
    # scheduled pull, so every needless get/merge/set is another chance to
    # clobber a concurrent pull-cursor advance (TOCTOU). Only write when a field
    # really moves — or when we just created the cursor.
    changed = not existed
    for stid_str, backfill_ss in state.sensor_states.items():
        stid = int(stid_str)
        existing_ss = existing_state.get_sensor_state(stid)
        candidate_stamps = [t for t in (existing_ss.latest_timestamp, backfill_ss.latest_timestamp) if t]
        if candidate_stamps:
            new_ts = max(candidate_stamps)
            new_event_id = max(existing_ss.highest_event_id or 0, backfill_ss.highest_event_id or 0)
            if new_ts != existing_ss.latest_timestamp or new_event_id != (existing_ss.highest_event_id or 0):
                existing_state.update_sensor_state(stid, new_ts, new_event_id)
                changed = True
    if lower_only:
        if (existing_state.coverage_start is None or coverage_start < existing_state.coverage_start) \
                and existing_state.coverage_start != coverage_start:
            existing_state.coverage_start = coverage_start
            changed = True
    elif existing_state.coverage_start != coverage_start:
        existing_state.coverage_start = coverage_start
        changed = True
    if changed:
        await state_manager.set_state(integration_id, CURSOR_STATE_ACTION_ID,
                                      json.loads(existing_state.json()), source_id=ind.id)


async def _finalize_backfill_individual(integration_id, job, ind, action_config, *, observations, state=None):
    if state is not None:
        # Success: carry backfill's per-sensor maxima forward and claim coverage
        # down to action_config.start.
        await _merge_backfill_into_pull_cursor(
            integration_id, ind, action_config, state, coverage_start=action_config.start
        )
    await job.record_completion(observations)
    await job.decr_in_flight()

    if state is not None:
        # Best-effort watermark cleanup, AFTER the job counters are updated:
        # the watermark has served its purpose (merged into the pull cursor
        # above), but a Redis hiccup here must not leave in_flight un-decremented
        # and the job stuck. A leftover watermark is harmless (this individual
        # is done; a re-run is refused by the idempotent-seed guard). NOT deleted
        # on the abandon path (state is None) so a re-run resumes from it.
        try:
            await state_manager.delete_state(
                integration_id, BACKFILL_WATERMARK_ACTION_ID, source_id=f"{action_config.job_id}.{ind.id}"
            )
        except Exception as exc:
            logger.warning(f"Backfill {action_config.job_id}/{ind.id}: watermark cleanup failed (harmless): {exc}")

    if await job.is_done():
        snap = await job.snapshot()
        logger.info(f"Backfill {action_config.job_id} finished: {snap['completed']}/{snap['total']} "
                    f"individuals, {snap['observations_sent']} observations")
    else:
        if await state_manager.set_if_absent(
            integration_id, f"backfill_progress.{action_config.job_id}", ttl_seconds=BACKFILL_PROGRESS_THROTTLE_SECONDS
        ):
            snap = await job.snapshot()
            logger.info(f"Backfill {action_config.job_id} progress: {snap['completed']}/{snap['total']} "
                        f"individuals, ~{snap['observations_sent']} observations")
        next_id = await job.next_individual()
        if next_id is not None:
            await _dispatch_backfill_individual(integration_id, job, next_id)

    return {"status": "completed", "observations_sent": observations}


def _saved_scan_from(saved) -> Optional[datetime]:
    """Parse the persisted descent position out of a backfill watermark blob."""
    if saved and saved.get("scan_from"):
        try:
            return _ensure_utc(parse_date(saved["scan_from"]))
        except Exception:
            return None
    return None


@dataclass
class _StepLease:
    """What the step holds while it runs: its lease token and sequence number,
    whether it already handed the chain to its successor (sync mode), and
    whether the lease was lost to a newer delivery (the heartbeat then cancels
    the step task so two workers never run the same individual for long)."""
    token: str
    seq: int
    handed_off: bool = False
    # lost: Redis said the lease is someone else's (a redelivery took it over).
    # unconfirmed: Redis stopped answering and the last confirmed expiry has
    # passed; nobody is known to hold the step, so it must be re-published.
    lost: bool = False
    unconfirmed: bool = False
    task: Optional[asyncio.Task] = None
    heartbeat: Optional[asyncio.Task] = None
    # Monotonic time until which Redis last confirmed the lease is ours. Set on
    # claim and on every successful renewal; renewals that error cannot move it.
    expires_at: float = 0.0


@activity_logger()
async def action_backfill_events_for_individual(integration, action_config: BackfillEventsForIndividualConfig):
    step_started = time.monotonic()
    ind = action_config.individual
    job = BackfillJob(str(integration.id), action_config.job_id)
    log_reference = f"job:{action_config.job_id},individual:{ind.id}"
    seq = action_config.step_seq

    # Pub/Sub is at-least-once. A second delivery of a step must not start a
    # second chain: every chain is self-perpetuating, so one duplicate becomes a
    # permanent parallel worker fetching and sending the same windows. Take this
    # step's lease first; it is renewed while the step runs, advanced when the
    # step hands off, and released (or left to lapse) when the step dies, so an
    # unfinished step can still be redelivered and run. A step dispatched under
    # an earlier run of this job (before a cancel+resume or a restart) is dropped.
    lease = _StepLease(token=uuid.uuid4().hex, seq=seq, task=asyncio.current_task())
    claim = await _claim_backfill_step(job, ind.id, seq, lease.token, action_config.run_id)
    if claim != STEP_ACQUIRED:
        logger.info(f"Backfill {log_reference}: duplicate delivery of step {seq} ({claim}); skipped")
        return {"status": "duplicate", "step_seq": seq}
    lease.expires_at = time.monotonic() + settings.BACKFILL_STEP_LEASE_SECONDS

    lease.heartbeat = asyncio.create_task(_hold_backfill_step_lease(job, ind.id, lease, log_reference))
    try:
        result = await _run_backfill_step(integration, action_config, job, step_started, lease)
    except asyncio.CancelledError:
        lease.heartbeat.cancel()
        if lease.lost:
            # A newer delivery took the lease (ours lapsed, e.g. a stalled
            # renewal) and is running this step; we stopped so the two never
            # overlap for more than one heartbeat. Nothing to hand off.
            logger.info(f"Backfill {log_reference}: step {seq} superseded by a newer delivery; stopped")
            return {"status": "superseded", "step_seq": seq}
        await _release_backfill_step(job, ind.id, lease.token, log_reference)
        if lease.unconfirmed:
            # Redis went quiet past our lease and nobody is known to hold the
            # step. Acking here would end the chain (main.py acks every result),
            # so re-publish THIS step unchanged: the redelivery claims the same
            # number once the lease is released or lapsed and resumes from the
            # persisted cursor. Pub/Sub does not depend on Redis, and the wait
            # gives Redis time to come back before the step is delivered again.
            await _delay_before_retrigger(settings.BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS)
            await trigger_action(integration_id=str(integration.id), action_id=BACKFILL_ACTION_ID, config=action_config)
            logger.warning(f"Backfill {log_reference}: step {seq} stopped with its lease unconfirmed; re-published")
            return {"status": "retry", "reason": "lease_unconfirmed", "step_seq": seq}
        raise
    except BaseException:
        lease.heartbeat.cancel()
        await _release_backfill_step(job, ind.id, lease.token, log_reference)
        raise
    lease.heartbeat.cancel()
    if not lease.handed_off:
        try:
            if not await job.finish_step(ind.id, seq, lease.token):
                logger.warning(f"Backfill {log_reference}: step {seq} lease lapsed before hand-off")
        except Exception as exc:
            # The successor is already published (or the individual finalized).
            # Raising would only invite a redelivery that re-runs this step.
            logger.warning(f"Backfill {log_reference}: step {seq} hand-off failed: {exc}")
    return result


async def _release_backfill_step(job: BackfillJob, individual_id: str, token: str, log_reference: str) -> None:
    try:
        await job.release_step(individual_id, token)
    except Exception as exc:
        # The lease lapses on its own once the heartbeat stops.
        logger.warning(f"Backfill {log_reference}: step lease release failed (lapses in "
                       f"{settings.BACKFILL_STEP_LEASE_SECONDS}s): {exc}")


async def _claim_backfill_step(job: BackfillJob, individual_id: str, seq: int, token: str, run_id: str = "") -> str:
    """Claim the step, waiting while another worker holds the lease. A live
    holder renews its lease, so still BUSY after one full lease period means a
    concurrent duplicate (drop it); a dead holder's lease lapses inside the wait
    and this delivery takes the step over. The successor of a step also waits
    here for the few milliseconds between its publish and the hand-off."""
    lease = settings.BACKFILL_STEP_LEASE_SECONDS
    give_up_at = time.monotonic() + 1.5 * lease
    while True:
        claim = await job.claim_step(individual_id, seq, token, ttl_seconds=lease, run_id=run_id)
        if claim != STEP_BUSY or time.monotonic() >= give_up_at:
            return claim
        await asyncio.sleep(settings.BACKFILL_STEP_CLAIM_POLL_SECONDS)


async def _hold_backfill_step_lease(job: BackfillJob, individual_id: str, lease: _StepLease, log_reference: str) -> None:
    """Renew the step lease every third of its TTL until cancelled. If the
    lease is lost (lapsed and taken by a redelivery), cancel the step task:
    the other worker owns the individual now, and letting both run would send
    the same windows twice and move the shared cursors from two places."""
    ttl = settings.BACKFILL_STEP_LEASE_SECONDS
    while True:
        await asyncio.sleep(ttl / 3)
        try:
            # Bounded: a renewal that hangs (Redis not answering at all) must
            # not keep this loop from noticing that the lease has expired.
            renewed = await asyncio.wait_for(
                job.renew_step_lease(individual_id, lease.token, ttl_seconds=ttl), timeout=ttl / 3
            )
        except Exception as exc:
            # Redis did not answer. The lease is still ours until the last
            # confirmed expiry; past that, a redelivery may already hold it, so
            # stop exactly as if the renewal had said so.
            if time.monotonic() < lease.expires_at:
                logger.warning(f"Backfill {log_reference}: step lease renewal failed; "
                               f"{lease.expires_at - time.monotonic():.0f}s of lease left: {exc}")
                continue
            logger.warning(f"Backfill {log_reference}: step lease renewal failed and the lease has "
                           f"expired unconfirmed; stopping to re-publish the step: {exc}")
            lease.unconfirmed = True
            if lease.task is not None:
                lease.task.cancel()
            return
        if not renewed:
            logger.warning(f"Backfill {log_reference}: step lease lost; stopping in favour of the newer delivery")
            lease.lost = True
            if lease.task is not None:
                lease.task.cancel()
            return
        lease.expires_at = time.monotonic() + ttl


async def _publish_next_step(job: BackfillJob, integration_id: str,
                             action_config: BackfillEventsForIndividualConfig, lease: _StepLease) -> None:
    """Publish this individual's next step. Normally the successor is published
    first and the chain advanced after (so a failed publish leaves this step
    redeliverable); with TRIGGER_ACTIONS_ALWAYS_SYNC the successor runs inline
    inside trigger_action, so hand off first or it would wait on our own lease."""
    successor = _next_step(action_config)
    if settings.TRIGGER_ACTIONS_ALWAYS_SYNC and not lease.handed_off:
        if lease.heartbeat is not None:
            lease.heartbeat.cancel()
        lease.handed_off = await job.finish_step(action_config.individual.id, action_config.step_seq, lease.token)
    await trigger_action(integration_id=integration_id, action_id=BACKFILL_ACTION_ID, config=successor)


async def _run_backfill_step(integration, action_config: BackfillEventsForIndividualConfig,
                             job: BackfillJob, step_started: float, lease: _StepLease):
    ind = action_config.individual
    integration_id = str(integration.id)
    watermark_source = f"{action_config.job_id}.{ind.id}"
    log_reference = f"job:{action_config.job_id},individual:{ind.id}"

    if await job.is_cancelled():
        # Every continuation path (dispatch, continued, retry, backoff) re-enters
        # here, so this single check stops the whole cascade within one step.
        # Carry whatever WAS sent (recent windows first) into the pull cursor so
        # its settling re-read dedups the seam, and lower coverage_start to the
        # reached floor — same bookkeeping as the abandon path. The watermark is
        # kept, so re-running the same backfill resumes this individual.
        saved = await state_manager.get_state(integration_id, BACKFILL_WATERMARK_ACTION_ID, source_id=watermark_source)
        if saved:
            state = IndividualState.parse_obj(saved)
            reached = _saved_scan_from(saved) or action_config.end
            await _merge_backfill_into_pull_cursor(
                integration_id, ind, action_config, state,
                coverage_start=reached, lower_only=True, create_if_missing=False,
            )
        remaining = await job.decr_in_flight()
        if remaining == 0:
            # Last in-flight unit: drop the working state, but keep the cancelled
            # flag as a TTL'd tombstone. A duplicate delivery of an
            # already-processed step can still arrive (at-least-once), and
            # without the flag it would read "not cancelled" and resume the
            # backfill from this individual's retained watermark.
            await job.retire_cancelled(ttl_seconds=settings.CANCELLED_JOB_TOMBSTONE_SECONDS)
            logger.info(f"Backfill {log_reference}: job cancelled; last in-flight individual "
                        "stopped — job retired with a tombstone")
        else:
            logger.info(f"Backfill {log_reference}: job cancelled; stopping "
                        f"({remaining} still in flight)")
        return {"status": "cancelled"}

    sensor_type_ids = _supported_sensor_type_ids(ind)
    if not sensor_type_ids:
        return await _finalize_backfill_individual(integration_id, job, ind, action_config, observations=0)

    saved = await state_manager.get_state(integration_id, BACKFILL_WATERMARK_ACTION_ID, source_id=watermark_source)
    state = IndividualState.parse_obj(saved) if saved else IndividualState(
        individual_id=ind.id, study_id=action_config.study_id, local_identifier=ind.local_identifier
    )
    sensor_type_timestamps, minimum_event_ids = {}, {}
    for stid in sensor_type_ids:
        ss = state.get_sensor_state(stid)
        sensor_type_timestamps[stid] = ss.latest_timestamp or action_config.start
        minimum_event_ids[stid] = (ss.highest_event_id or 0) + 1

    # The scan position is a DURABLE cursor, persisted every window regardless
    # of whether events came back. Windows are anchored to it (below), not to
    # the per-sensor event cursor above — otherwise a sensor that returns
    # nothing for the whole range would never move its own cursor, and a
    # re-trigger after a budget-exhausted step would recompute the cursor from
    # that unmoved cursor and rescan the same empty span forever (livelock).
    # It descends from `end` toward `start`; at any point we have covered
    # `[scan_from, end)` and still owe `[start, scan_from)`.
    persisted_scan_from = _saved_scan_from(saved)

    auth_config = client.get_auth_config(integration)
    # Measured from the start of the request, so time spent waiting on the
    # step lease comes out of this step's budget, not on top of it.
    deadline = step_started + 0.8 * settings.MAX_ACTION_EXECUTION_TIME
    span_seconds = (action_config.end - action_config.start).total_seconds()
    window = _compute_batch_window(ind.number_of_events, span_seconds)
    if saved and saved.get("window_seconds"):
        try:
            window = timedelta(seconds=float(saved["window_seconds"]))
        except (TypeError, ValueError):
            pass
    min_window = timedelta(seconds=settings.MIN_BACKFILL_WINDOW_SECONDS)
    # Ceiling for empty-window growth: the absolute cap, but never more than a
    # few density-sized windows, so the first fetch that lands on data again
    # after a gap is bounded by a known multiple of the per-window record cap.
    density_window = max(min_window, _compute_batch_window(ind.number_of_events, span_seconds))
    max_window = max(min_window, min(
        timedelta(seconds=settings.MAX_BACKFILL_WINDOW_SECONDS),
        density_window * settings.BACKFILL_EMPTY_WINDOW_MAX_MULTIPLE,
    ))
    window = max(window, min_window)
    observations_sent = 0
    # Reverse (recent-first): `cursor` is the LOWER edge of coverage so far — we
    # have covered [cursor, end) and still owe [start, cursor). It begins at
    # `end` (= coverage_start) and descends toward `start`; a persisted position
    # resumes the descent. (The backfill watermark's scan_from stores it.)
    cursor = persisted_scan_from if persisted_scan_from is not None else action_config.end

    mb_client = client.MovebankClient(
        base_url=integration.base_url, username=auth_config.username,
        password=auth_config.password.get_secret_value(),
    )
    # Only the fetch/send cascade (and its pre-finalize watermark bookkeeping) is
    # guarded here: NoConnectionSlot and Movebank/transform errors originate in
    # this loop. The completion decision below (continue vs. finalize) must stay
    # OUTSIDE the try — if finalize's own post-processing (dispatch-next PubSub
    # publish, is_done, snapshot) raised while wrapped in this try, an already
    # -completed individual would be retried/abandoned and _finalize would run a
    # second time, double-counting record_completion/decr_in_flight.
    # Set only where a Movebank fetch itself could not connect. The Gundi send
    # raises the same httpx errors when its retries run out, and that can
    # happen late in the step, so the type alone must not choose the wait.
    movebank_unreachable = False
    try:
        async with mb_client as mb:
            while cursor > action_config.start and time.monotonic() < deadline:
                window_lower = max(action_config.start, cursor - window)
                window_upper = cursor
                window_clipped = window_lower > cursor - window  # shortened by `start`
                events = []
                window_interrupted = False
                window_started_at = time.monotonic()
                for stid in sensor_type_ids:
                    # Check BETWEEN per-sensor fetches too, not just between
                    # windows: a dense window's fetches alone can exceed the
                    # budget, and an uncaught CancelledError from a killed
                    # task would leak in_flight and leave a permanent data gap
                    # (main.py's PubSub endpoint always acks — there is no
                    # redelivery to recover a killed step).
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        window_interrupted = True
                        break

                    async def _fetch_sensor(sensor_type_id=stid):
                        async with movebank_slot(auth_config.username):
                            async for event in mb.get_individual_events_by_time(
                                study_id=action_config.study_id, individual_id=ind.id,
                                timestamp_start=window_lower, timestamp_end=window_upper,
                                sensor_type_ids=[sensor_type_id], minimum_event_id=0,
                            ):
                                events.append(event)

                    # Bound the fetch itself by the remaining soft budget. A single
                    # slow fetch (a grown window landing on dense data, or a slow
                    # Movebank) must not run past the budget: unbounded, it would
                    # either finish late and proceed to sending, or reach the
                    # runner's hard cancellation with the enlarged window
                    # persisted and no continuation scheduled. Our own deadline
                    # routes it through the whole-window discard below (halve and
                    # re-trigger). Deliberately asyncio.wait + task.result() rather
                    # than wait_for: a timeout raised BY the fetch (the provider
                    # client's own TimeoutError) is the fetch failing, not budget
                    # exhaustion, and must reach the attempt-counted handler
                    # below like any other provider error (same split as
                    # action_runner's handler deadline).
                    fetch_task = asyncio.ensure_future(_fetch_sensor())
                    try:
                        done, _ = await asyncio.wait({fetch_task}, timeout=remaining)
                    except asyncio.CancelledError:
                        await _cancel_fetch(fetch_task)
                        raise
                    if done:
                        try:
                            fetch_task.result()  # re-raises the fetch's own exception unchanged
                        except (httpx.ConnectTimeout, httpx.ConnectError):
                            movebank_unreachable = True
                            raise
                    else:
                        await _cancel_fetch(fetch_task)
                        window_interrupted = True
                        break

                if window_interrupted:
                    # Deadline hit mid-window (between sensors): discard the
                    # partial fetch — we only ever send a WHOLE window
                    # (atomicity). Cursor/scan_from stay put; the whole window is
                    # re-fetched next step. Nothing was sent, so there is no
                    # dedup floor to maintain and no duplicate on retry.
                    if _window_fetch_outran_budget(window_started_at, 0.8 * settings.MAX_ACTION_EXECUTION_TIME):
                        # THIS window's fetching ate most of the budget (a grown
                        # window landing on dense data, or a slow Movebank).
                        if window > min_window:
                            # Halve it so the retry can make progress instead
                            # of re-running the identical fetch.
                            window = max(min_window, window / 2)
                            blob = json.loads(state.json())
                            blob["scan_from"] = cursor.isoformat()
                            blob["window_seconds"] = window.total_seconds()
                            await state_manager.set_state(integration_id, BACKFILL_WATERMARK_ACTION_ID,
                                                          blob, source_id=watermark_source)
                            logger.info(
                                f"Backfill {log_reference}: window fetch outran the step budget; "
                                f"shrunk to {window.total_seconds():.0f}s for the next step"
                            )
                        else:
                            # Already at the floor: nothing smaller to try.
                            # Fail the step so the attempt counter bounds the
                            # retries (BACKFILL_MAX_ATTEMPTS) instead of
                            # re-triggering the identical fetch forever.
                            raise RuntimeError(
                                f"window fetch at the {settings.MIN_BACKFILL_WINDOW_SECONDS}s floor "
                                f"outran the step budget"
                            )
                    # Otherwise this is just the normal end of a step: the
                    # window is fine, the budget was spent on earlier windows.
                    break

                # Timestamp-range ownership: keep only events whose timestamp is
                # in this window's half-open [lower, upper). Discards the client's
                # accessory 60-min pre-roll and the whole-second timestamp_end
                # truncation, so each event belongs to exactly one window and no
                # cross-window event-id dedup is needed. Unparseable timestamps
                # are dropped (build_observation would drop them anyway).
                kept = []
                for e in events:
                    try:
                        ts = _ensure_utc(parse_date(e.get("timestamp")))
                    except Exception:
                        continue
                    if window_lower <= ts < window_upper:
                        kept.append(e)

                # Overflow guard on KEPT (send) volume — see step-budget design.
                if (len(kept) > settings.MAX_RECORDS_PER_BACKFILL_WINDOW
                        and window > min_window):
                    shrunk = (window.total_seconds()
                              * settings.MAX_RECORDS_PER_BACKFILL_WINDOW / len(kept)
                              * settings.BACKFILL_WINDOW_SHRINK_SAFETY)
                    window = max(min_window, timedelta(seconds=shrunk))
                    blob = json.loads(state.json())
                    blob["scan_from"] = cursor.isoformat()           # unchanged (cursor not advanced)
                    blob["window_seconds"] = window.total_seconds()
                    await state_manager.set_state(integration_id, BACKFILL_WATERMARK_ACTION_ID,
                                                  blob, source_id=watermark_source)
                    logger.info(
                        f"Backfill {log_reference}: window over cap "
                        f"({len(kept)} > {settings.MAX_RECORDS_PER_BACKFILL_WINDOW}); "
                        f"shrunk to {window.total_seconds():.0f}s, retrying"
                    )
                    continue
                if len(kept) > settings.MAX_RECORDS_PER_BACKFILL_WINDOW:
                    logger.warning(
                        f"Backfill {log_reference}: window at floor "
                        f"({settings.MIN_BACKFILL_WINDOW_SECONDS}s) still over cap "
                        f"({len(kept)} events); sending anyway"
                    )

                device_name = _display_name(ind)
                observations = [o for e in kept if (o := build_observation(event=e, device_name=device_name)) is not None]
                for batch in chunks(observations, settings.OBSERVATIONS_BATCH_SIZE):
                    await send_observations_to_gundi(observations=batch, integration_id=integration_id)

                # Advances per-sensor state from the kept events, cumulative-max
                # (see _advance_watermarks). In this REVERSE descent, windows are
                # visited recent-first, so `state` ends up holding the MOST
                # RECENT window's per-sensor timestamp/event-id — exactly what
                # _finalize_backfill_individual needs to merge forward into the
                # pull cursor. (An overwrite here would instead finalize with the
                # OLDEST window's values, handing the pull cursor a too-low
                # accessory event-id floor and letting its settling re-read
                # re-emit already-sent seam events as duplicates.)
                _advance_watermarks(state, kept, sensor_type_ids, sensor_type_timestamps, minimum_event_ids)
                observations_sent += len(observations)
                cursor = window_lower       # descend

                # An empty window means a data gap or the span before the tag's
                # first record: widen the next query (bounded) so the gap is
                # crossed in a handful of fetches. The overflow guard above
                # shrinks the window again the moment data reappears, at the
                # cost of one discarded fetch.
                if not events and not window_clipped and window < max_window:
                    growth = max(1.0, settings.BACKFILL_EMPTY_WINDOW_GROWTH)
                    window = max(min_window, min(max_window, window * growth))

                blob = json.loads(state.json())
                blob["scan_from"] = cursor.isoformat()
                blob["window_seconds"] = window.total_seconds()
                await state_manager.set_state(integration_id, BACKFILL_WATERMARK_ACTION_ID,
                                              blob, source_id=watermark_source)

                # Per-step backstop: a dense window can return far more than
                # expected even with density-based sizing. Stop taking more
                # windows once this step's total crosses the cap, rather than
                # risking the invocation running past its execution budget.
                if observations_sent >= MAX_RECORDS_PER_BACKFILL_STEP:
                    break
    except asyncio.CancelledError:
        # Hard execution-timeout: asyncio.wait_for in the action runner cancels
        # this task, raising CancelledError (a BaseException — the handlers below
        # do NOT catch it). scan_from + window_seconds are persisted every
        # window, so no data is lost; a later trigger resumes from the last
        # completed window. We do not attempt async recovery here (re-trigger /
        # in_flight unwind): awaits during cancellation are themselves cancelled
        # and unreliable. Recover a job wedged by a timeout with restart=true.
        if lease.lost:
            logger.info(f"Backfill {log_reference}: stopping at scan_from={cursor.isoformat()}; "
                        "a newer delivery holds this step")
        else:
            logger.warning(
                f"Backfill {log_reference}: step hard-cancelled at scan_from={cursor.isoformat()}; "
                "resume on next trigger or re-run with restart=true"
            )
        raise
    except NoConnectionSlot:
        # No connection slot available: re-trigger THIS individual (same in-flight
        # unit continues) rather than losing the step or double-counting in-flight.
        # Wait first: an immediate re-publish loops hundreds of times per pull
        # tick while the slots are busy, and every push is a duplicate-delivery risk.
        await _delay_before_retrigger(settings.BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS)
        await _publish_next_step(job, integration_id, action_config, lease)
        logger.info(f"Backfill {action_config.job_id}/{ind.id}: no connection slot, backing off")
        return {"status": "backoff"}
    except MBRateLimitError as exc:
        # Movebank asked us to slow down. Not a failed attempt: wait, then resume
        # from the persisted cursor without touching the attempts counter.
        await _delay_before_retrigger(settings.BACKFILL_RATE_LIMIT_RETRY_DELAY_SECONDS)
        await _publish_next_step(job, integration_id, action_config, lease)
        logger.info(f"Backfill {action_config.job_id}/{ind.id}: Movebank rate limited ({exc}); resuming after a pause")
        return {"status": "rate_limited"}
    except Exception as exc:
        attempts = await job.incr_attempts(ind.id)
        if attempts <= BACKFILL_MAX_ATTEMPTS:
            # A call that could not connect fails within seconds when
            # MOVEBANK_CONNECT_FAIL_FAST is on, so the wait has to supply the
            # spacing the client's own retries used to: otherwise an outage of
            # a minute or two would use up every attempt.
            await _delay_before_retrigger(
                settings.BACKFILL_UNREACHABLE_RETRY_DELAY_SECONDS if movebank_unreachable
                else settings.BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS
            )
            await _publish_next_step(job, integration_id, action_config, lease)
            logger.info(f"Backfill {action_config.job_id}/{ind.id}: attempt {attempts} failed ({exc}); retrying")
            return {"status": "retry", "attempts": attempts}
        logger.warning(f"Backfill {action_config.job_id}/{ind.id}: abandoned after {attempts} attempts: {exc}")
        # Carry whatever backfill DID send (recent windows, processed first)
        # forward into the pull cursor so its accessory settling re-read dedups
        # the seam, and lower coverage_start to the reached floor — WITHOUT
        # claiming full completion. Then finalize with state=None so it doesn't
        # merge again or move coverage_start to `start`.
        await _merge_backfill_into_pull_cursor(
            integration_id, ind, action_config, state,
            coverage_start=cursor, lower_only=True, create_if_missing=False,
        )
        result = await _finalize_backfill_individual(integration_id, job, ind, action_config, observations=0)
        return {"status": "abandoned", **{k: v for k, v in result.items() if k != "status"}}

    # A successful step (fetch/send loop completed without raising) resets the
    # attempts counter — so transient errors spread thinly across a long
    # cascade don't accumulate toward abandonment; only CONSECUTIVE failures
    # count against BACKFILL_MAX_ATTEMPTS.
    await job.reset_attempts(ind.id)

    if cursor > action_config.start:
        # Budget exhausted mid-range: continue THIS individual on the next step
        # (descending from the persisted cursor).
        await _publish_next_step(job, integration_id, action_config, lease)
        logger.info(f"Backfill {log_reference} continued at {cursor.isoformat()} ({observations_sent} obs this step)")
        return {"status": "continued", "observations_sent": observations_sent}

    return await _finalize_backfill_individual(
        integration_id, job, ind, action_config, observations=observations_sent, state=state
    )
