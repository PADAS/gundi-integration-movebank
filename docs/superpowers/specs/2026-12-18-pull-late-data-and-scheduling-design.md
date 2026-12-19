# Movebank pull: late data, per-bird scheduling, visibility

Date: 2026-12-18
Tickets: GUNDI-6103 (escalated from ERCS-9185)
Status: draft for approval

## Intent

Birds pulled from Movebank lose data and lag by days. ERCS-9185 is one bird
(A234562, individual 2382023694, study 103394406, site ncz-vultures) but the
causes are fleet-wide:

1. **Late fixes are dropped for good.** The GPS query starts at the newest
   timestamp already seen. A fix that reaches Movebank later with an earlier
   timestamp is never requested. Tags that upload in batches (Argos, Microwave
   Telemetry) do this routinely.
2. **Most pulls never run.** Every bird is tried on every 10-minute tick, all
   within the first ~80 seconds. Only 25 Movebank connections are allowed per
   account and a pull that finds none free skips the whole tick. A bird that
   skips gets no back-off, so it returns next tick and crowds it again.
3. **Nobody can see it.** Skips log at INFO and the action reports success, so
   the portal shows a healthy connection.

Chris's decisions (2026-12-18): data within about an hour of reaching Movebank
is fresh enough; back off birds whose tags upload in batches; use a "next due"
time per bird, checked before triggering.

## Measurements this design rests on

Prod runner logs, 17–18 Dec 2026, release-20261215:

| Measure | Value |
|---|---|
| Studies listed in 24 h | 122 |
| Birds across those studies | about 3,710 |
| Successful bird pulls in 24 h | 14,769 (about 615 an hour, 4 per bird per day) |
| Study pulls skipped for no slot in 24 h | 20,135 |
| One tick (16:10 UTC): bird pulls that reached the runner | about 590, all within 80 s |
| Same tick: Movebank event requests answered 429 | 108 of 175 |
| A234562 over 20 days | 388 runs reached the runner, 350 skipped for no slot, 33 fetched |

Consequence: polling every bird hourly would need about 3,710 bird pulls an
hour, six times what gets through today, and each pull is two Movebank requests
(GPS and accessory). Movebank already refuses most of the burst. A fixed hourly
poll is therefore not enough on its own; the design needs a way to skip birds
with nothing new without asking Movebank about each one.

## Goals

- A fix that reaches Movebank up to `GPS_SETTLING_HOURS` late still reaches ER.
- New data at Movebank reaches ER within about an hour, for the whole fleet.
- Movebank request volume drops well below today's, and 429s become rare.
- A bird that has not been pulled successfully for hours is visible in the
  portal, by name.
- A234562's December gaps are refilled, with a tool support can reuse.

## Non-goals

- Changing the template-owned runner (`app/services/action_runner.py`,
  `state.py`, `action_scheduler.py`).
- Changing the 10-minute schedule of the study-level action.
- Merging GPS and accessory into one Movebank request (a later lever if volume
  is still too high).
- Backfill behaviour, other than what part 4 adds.
- Infra changes (Cloud Run concurrency, Cloud Tasks).

## Anti-goals

- Duplicate observations in ER.
- A bird silently unscheduled: every bird must be pulled at least every
  `PULL_SAFETY_INTERVAL_SECONDS` even if every signal says "nothing new".
- More Movebank requests per tick than today.

## Approaches considered (starvation)

- **A. Next-due time per bird, checked before triggering (chosen by Chris).**
  Only due birds are triggered; outcomes set the next due time. Cuts volume and
  makes the freshness rule explicit.
- **B. Wait for a slot instead of skipping.** Smallest change, same request
  volume, and waiting pulls tie up the runner's request capacity (the cause of
  earlier dead-lettering).
- **C. Per-account requests-per-minute limiter with delayed re-queue.** Most
  precise, but Movebank's limit is unknown and delayed re-queueing produced
  duplicate chains in the November backfill.

Within A, the design adds a change signal (part 2) because of the sizing above.
That addition is Claude's call, not something Chris chose.

## Design

### Part 1: GPS settling re-read

`_query_start_for_sensor` (`app/actions/handlers.py`) re-reads a margin behind
the cursor for accessory data only. Extend it to GPS.

- New setting `GPS_SETTLING_HOURS` (env, default 72). Accessory keeps
  `ACCESSORY_SETTLING_HOURS` (12).
- Same guard as today: no re-read until the sensor has a real cursor
  (`minimum_event_id > 1`).
- Dedup is the event-id filter (`minimum_event_id`), applied only to events
  at or before the sensor's timestamp cursor at query time; an event newer than
  that cursor has never been sent and is always kept, whatever its id (an
  unparseable timestamp falls back to the id filter). A filter on every event
  would drop unsent newer fixes once a late fix with a higher id lifts the id
  cursor. The handler applies the rule (`_keep_pulled_event`) and turns
  movebank-client's own filter off. Cursors never move backward (already true
  in `_advance_watermarks`).
- **Density bound.** The filter is client-side, so the re-read downloads every
  row in the margin. For dense tags that is too much. Bound the margin per bird:
  `margin = min(GPS_SETTLING_HOURS, hours expected to hold
  SETTLING_MAX_EVENTS events)`, using the density the handler already computes
  (`number_of_events` over the bird's lifetime). `SETTLING_MAX_EVENTS` default
  5,000. A234562 (about 50 events a day) gets the full 72 h; a 1 Hz tag gets
  about 80 minutes.
- Applies to the steady-state pull only.

**Must verify before building (V1):** late-arriving fixes carry event ids
higher than fixes already seen. Check against Movebank for A234562: the fixes
at 7 Dec 07:00–12:00 UTC arrived after those at 13:00–16:00; their event ids
should be higher. The check must also confirm that this always holds: a fix
that reaches Movebank later always gets a higher event id than every fix
already present. The dedup rule above rests on that alone. If it does not
hold, the event-id filter would still drop them
and part 1 needs a different dedup: a per-bird, per-sensor set of seen event
ids covering the margin (Redis, TTL of the margin). Stop and report in that
case rather than choosing silently.

### Part 2: next-due time per bird

**Storage.** New fork-owned module `app/services/movebank_schedule.py`, next to
`movebank_connections.py`, same Redis. One hash per integration,
`movebank:schedule:{integration_id}`, field = individual id, value = JSON:

```
{"due_at": <epoch>, "last_success_at": <epoch|null>,
 "waiting_since": <epoch|null>, "events_seen": <int|null>,
 "last_outcome": "<str>"}
```

Revised after PR review (2026-12-18): the entry also carries `rev`, which goes
up with every recorded outcome. A run that did not succeed stores its outcome
only if `rev` is still the value it read at its start, so of two overlapping
deliveries a late failure cannot replace the other's success.

Layout refined in the implementation plan (2026-12-18): `waiting_since` is kept
in a sibling hash written with `HSETNX`, and operator "due now" requests in a
sibling set, so the study-level action and a running pull never overwrite each
other's writes. The logical model above is unchanged.

One pipelined read gives the study-level action every bird's entry. Hash TTL 30
days, refreshed on write. A Redis failure must not stop pulls: treat every bird
as due and log a warning.

**Study-level action (`action_pull_observations`).** After listing individuals:

1. Read the schedule hash.
2. A bird is due when any of:
   - it has no entry;
   - `now >= due_at`;
   - Movebank's `number_of_events` for it differs from `events_seen` (the
     change signal; it also catches late fixes).
3. For each due bird whose `waiting_since` is empty, set it to now (one
   pipelined write for the study). It records when the bird first became due
   without a completed pull since.
4. Trigger all due birds with `trigger_actions` (one batched publish). No
   ordering and no per-tick cap: Pub/Sub does not preserve order, and a fair
   cap would have to be per Movebank account across studies (Claude's call).
5. Return counts: found, due, triggered, not due.

On first deploy every bird is due at once, which is what happens every tick
today. Each completed pull moves a bird out of the crowd, so at today's rate
(about 600 completed pulls an hour) the fleet should settle within several
hours. Rollout step 3 watches for this.

The sub-action config gains `number_of_events_at_trigger` so the sub-action can
store it as `events_seen` after a successful pull. Store the value from the
listing, not a later one: if more events arrive mid-pull the next tick sees a
difference and pulls again.

**Sub-action (`action_pull_events_for_individual`)** sets the next due time on
every exit:

| Outcome | Next due | `waiting_since` |
|---|---|---|
| Events fetched | `PULL_RECHECK_INTERVAL_SECONDS` (default 3600), minus up to 20% jitter | cleared |
| Nothing new up to now | the recheck interval doubled for each consecutive empty pull, capped at `PULL_SAFETY_INTERVAL_SECONDS` (default 21600): 2 h, 4 h, 6 h; minus up to 20% jitter | cleared |
| Record cap reached before the scan reached now | now | cleared |
| No connection slot | now | kept |
| Movebank 429 after retries (`MBRateLimitError`) | now | kept |
| Time budget used mid-scan | now | cleared if any window was sent, else kept |
| No `timestamp_start`, or no supported sensors | 3600 | cleared |
| Any other exception (Movebank error, failed send to Gundi) | now | kept; record the outcome, then re-raise |
| Cancelled by the runner at its time limit | unchanged | kept (no write is attempted) |
| Trigger never delivered | unchanged | kept |

Only the first two rows set `last_success_at`. The last three rows need no
special handling: because the study-level action set `waiting_since` when it
triggered the bird, a pull that fails, is cancelled or never arrives leaves the
bird marked as waiting, and part 3 reports it.

The one-hour quiet flag (`QUIET_STATE_ACTION_ID`) is replaced by this table and
removed; leftover flags expire within an hour of deploy. The sub-action keeps a
guard at its start: if the bird's entry says it is not due and the event count
at trigger equals `events_seen`, return `{"skipped": "not_due"}` (covers
duplicate deliveries). A pending re-read request (part 4) overrides the guard.

**Revised 2026-12-18 after V2 failed.** For 6 of 10 birds sampled, Movebank's
event count updated about once a day, so it cannot be the main signal. It stays
as a bonus trigger. Chris asked for the hourly check to be configurable: both
intervals are settings, and setting them equal gives a flat check.

The freshness rule in one line: a bird that had data is checked again within an
hour; each empty check doubles the wait up to 6 hours; new data or a change in
its Movebank event count brings it back at once.

Revised after code review (2026-12-18): a count change does not bring a bird
back sooner than `PULL_RECHECK_INTERVAL_SECONDS` after a pull that found
nothing. The count may cover sensor types this integration does not read, and
a bird whose count moves on every listing would otherwise be pulled every tick
for no data. Also from that review: the re-read action rejects a study other
than the one the connection pulls, and a re-read start is moved up to the
bird's first Movebank record.

PR review, fourth round (2026-12-19), both about the GPS settling re-read:
- The margin is read with the first GPS query of a run and again before any
  later window that returned GPS records is sent (one extra query for such a
  window; empty windows cost nothing). Reading it only once per run lost a
  late fix that reached Movebank between two windows: the later window lifted
  the event-id cursor past it.
- Late fixes kept from the margin do not count towards the per-window record
  cap. Counting them shrank the pull window, which was then read as a denser
  tag and cut the margin short of those same fixes.

PR review, fifth round (2026-12-19):
- A later window that returned GPS records is read again as one query from
  the start of the settling margin through the end of the window, and only
  that answer is used. Reading the window and the margin as two queries left a
  gap: a fix arriving between them with a timestamp inside the window was in
  neither, and the cursors then moved past it.
- Before an over-cap window is discarded, the late fixes it fetched from the
  margin are sent and the event-id cursors moved past them. The denser rate
  measured from that window shortens the margin, so the retry might not see
  them again.

Fourth code review (2026-12-19):
- The tag's recent rate is measured from every window sent (and from one that
  overflows), kept current while the tag stays about as dense, and ignored once
  it is older than `GPS_SETTLING_HOURS`. Keeping the highest rate ever seen
  left a tag that was dense once with a very short margin for good.
- A run that resumes after an empty stretch and finds its first window over
  the cap drops the resume point and reads the stretch again from the cursors
  in ordinary windows. The margin query of a resumed run spans the whole
  stretch, so a backlog uploaded into it came back in one request that no
  window size could reduce.
- Left as they are, by decision: every run re-reads the margin (reading it
  less often is unsound with an event-id cursor; it would need delivered-id
  tracking), and a bird that just fetched data waits the recheck interval
  unless its event count changes.

Third code review (2026-12-19):
- The rate used to size the GPS margin for a tag that sped up is measured
  when a window overflows and stored on its own (`dense_events_per_hour`). It
  is no longer inferred from the window size, which is also reduced when a
  fetch was merely slow.
- A re-read request keeps the operator's date in `start`; `from` is progress.
  Asking again for the same date leaves a running re-read alone.
- A re-read drops records dated before its window start (the Movebank client
  reads accessory data from an hour earlier than asked).
- A Redis error while a re-read saves progress ends the run as in progress
  without failing the pull.
- A finished re-read is recorded as due now, so the regular pull runs on the
  next tick.

Second code review (2026-12-18):
- The re-read action has a `cancel` option that removes queued requests, and
  it rejects a connection whose scheduled pulling is turned off.
- A Redis error reading the re-read request does not fail a pull; the pull
  carries on and leaves the request and forced flag for the next run.
- Un-forcing a bird that has no request is the same atomic swap as every other
  request write, so a request queued at that moment keeps its flag.
- The GPS settling margin is sized from the GPS rate measured from the tag's
  pull windows (GPS records only, not on a resumed scan's windows). The
  lifetime rate counts every sensor type, so it is used only until a GPS rate
  has been measured.
- A changed event count does not bring a bird back before the recheck interval
  once two pulls in a row have found nothing. One empty pull is not enough: a
  pull that fetched data stores the count listed before it ran.
- A re-read that finishes for a sensor with no cursor gives that sensor a pull
  cursor one settling margin (`GPS_SETTLING_HOURS`) before where the re-read
  stopped, not earlier than the re-read's start, with no event id. Records
  from before the stop can still reach Movebank afterwards; the pull sends
  that stretch again and Gundi drops the duplicates. The cursor is written
  before the request is deleted. For a bird with no saved state the coverage
  floor is the re-read's start.

**Must verify before building (V2):** Movebank's per-individual
`number_of_events` moves promptly when events arrive. The code comments say
`timestamp_end` lags; the count may too. Check from runner logs (the count is
logged on every run as "N events on record") against fetch results for several
birds. If the count lags by more than about an hour, stop and report: the
fallback is a shorter safety interval, which the sizing says may not fit under
Movebank's limit.

**Connection slots.**

- `movebank_slot` gains an optional `ceiling` argument. Bird pulls use
  `MOVEBANK_PULL_MAX_CONNECTIONS` (default 20); the study-level listing keeps
  the full 25, so listings are not starved by bird pulls.
- The study-level listing waits for a slot, polling with jitter, up to
  `STUDY_LISTING_SLOT_WAIT_SECONDS` (default 45), instead of skipping at once.
  There are only about 170 of these per tick and each holds a slot for a second
  or two.
- A bird pull must not hold its slot while waiting out a 429. Catch
  `MBRateLimitError` in the sub-action (so the retry wait inside
  movebank-client is the only time held), record the miss and return
  `{"skipped": "rate_limited"}` rather than letting the runner report an
  anonymous rate-limit failure. If the builder can release the slot during
  movebank-client's own retry sleeps without forking that library, do so;
  otherwise leave it.

**Kill switch.** `PULL_SCHEDULE_ENABLED` (env, default true). When false the
pull behaves as it does today, using the same storage: the study-level action
triggers every bird every tick and ignores the change signal, the "nothing new"
interval becomes 3600 s (today's quiet period), and the sub-action's guard
skips a bird only while `now < due_at`. Schedule entries are still written and
overdue warnings still fire. Request volume with the switch off therefore
matches today's, so it is safe to use during a 429 incident. The old quiet-flag
code is not kept.

### Part 3: visibility

- **Overdue warning.** In the study-level action, any bird whose
  `waiting_since` is older than `OVERDUE_WARNING_HOURS` (default 3) is overdue:
  it has been due that long without a completed pull, whatever the reason
  (no slot, 429, error, cancelled, never delivered). Emit one WARNING activity
  log per integration via `log_action_activity`, titled with the count, listing
  up to 20 birds (local identifier and id) with hours waiting and last outcome.
  Throttle to one per integration per hour (`set_if_absent` with expiry).
- **Study listing skipped.** If the listing still gets no slot after waiting,
  emit a WARNING activity log, same throttle, and return the skip as today.
- **Runner logs.** No-slot and rate-limited bird skips log at WARNING with the
  study, individual id and local identifier.
- **Accessory-only arrivals.** For A234562 the Movebank count tracked GPS fixes
  only (it rose by 27 between two pulls; the second fetched 27 GPS and 8
  accessory events). Accessory data that arrives without new GPS waits for the
  safety interval. Accepted (Claude's call).
- Results of both actions carry the outcome so the portal's log detail shows
  it.

### Part 4: re-read a date range (remediation)

Backfill cannot refill A234562's December gaps: it only fills the range before
the pull's coverage floor. Add a small operator action.

- New executable action "Re-read Movebank Data for Individuals"
  (`action_reread_individuals`), config: `study_id`, `individual_ids`
  (required, at most 50), `start` (date).
- It writes a re-read request (`{"from": start}`) under its own per-bird
  entry, not inside `IndividualState`: a running pull saves that whole object
  minutes after reading it and would overwrite a request written in between.
  It also marks the bird due now. It does no fetching itself.
- Revised after PR review (2026-12-18): requests live in a hash in the
  schedule's Redis, `movebank:schedule:reread:{integration_id}`, not in the
  template's state store, which has no compare-and-set. Every write, by the
  action or by a running re-read saving progress, is one Redis script that
  replaces the request only if it is still the one the writer last read, and
  sets or clears the forced flag in the same step. A request can also carry
  `window_seconds`, a window size a re-read had to reduce.
- The next pull for that bird, seeing the request, scans from there with
  `minimum_event_id = 1` for every sensor, each sensor up to its own cursor
  (a sensor whose cursor is at or before `from` is skipped; a sensor with no
  cursor stops at the time the re-read first ran, stored in the request as
  `stops` so later runs do not chase the present), window by window
  under the existing per-run caps, advancing the request's `from` as windows
  complete and deleting the request when it passes the sensor cursors. Normal cursors are untouched
  and never move backward.
- A new request for a bird with one in progress replaces it only if its start
  is earlier.
- Records already in ER are re-sent and must be dropped downstream.

**Must verify before building (V3):** Gundi drops re-sent observations
(`is_duplicate_data` in the sensors API path) so a re-read creates no
duplicates in ER. Confirm on stage with a small range first.

The repo guards the shared movebank integration type
(`app/actions/tests/test_shared_type_contract.py`, commit b834402); the new
action must follow that contract.

After release: run it for individual 2382023694 from 2026-12-01, then compare
ER with the client's Movebank export (198 fixes, 1–17 Dec).

## Rollout

1. V1, V2, V3 checks. Each can stop the part that depends on it.
2. Part 1 and part 3's runner-log changes can ship alone.
3. Part 2 behind `PULL_SCHEDULE_ENABLED`; watch for a day: Movebank 429 count,
   no-slot skips, successful pulls, overdue warnings, and that every bird is
   pulled at least every 6 hours.
4. Part 4, then the A234562 re-read, then reply on ERCS-9185.

## Left to the builder

- Module and function names beyond those given; test layout (follow
  `app/services/tests/test_movebank_connections.py` and
  `app/actions/tests/test_handlers.py`).
- Jitter distribution, poll interval while waiting for a slot.
- Exact wording of activity-log titles.

## Open risks

- Movebank's real limit is unknown. If 429s stay common after part 2, the next
  levers are one request per bird instead of two, and a lower
  `MOVEBANK_PULL_MAX_CONNECTIONS`.
- A manual run of "Read Movebank Data" obeys the per-bird schedule: the
  handler cannot tell it from a scheduled run, so a bird that is not due is
  skipped. A larger lookback therefore only reaches birds that are due and
  have no saved state. Older data is loaded with the backfill or re-read action.
