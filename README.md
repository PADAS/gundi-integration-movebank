# gundi-integration-movebank
This is Gundi's integration for pulling data from Movebank Studies.

## Actions

- **auth** — validates Movebank credentials.
- **pull_observations** (scheduled, every 10 min) — lists the configured study's
  individuals and triggers one `pull_events_for_individual` sub-action per individual.
  `maximum_lookback_hours` (default 24) controls how far back a new individual's
  first fetch reaches. A manual run obeys the per-bird schedule like a scheduled
  one: a bird that is not due is skipped (counted under `not_due`), so a larger
  lookback on a manual run only reaches birds that are due and have no saved
  state. To load older data use the backfill or re-read action.
- **pull_events_for_individual** (internal) — fetches events for one individual with
  a separate cursor per sensor type (GPS, accessory-measurements), batches requests in
  adaptive time windows, transforms events into observations, and sends them to Gundi.
  State lives in Redis keyed by integration/action/individual.
  Each Movebank query needs a connection slot. When none is free the pull waits
  for one, up to `PULL_SLOT_WAIT_SECONDS` in total across the run's queries,
  and then skips; the bird stays due and is tried again on a later tick.
  Only one pull per bird runs at a time: a second one that starts while the
  first is still running skips as `already_running`. The marker behind this
  belongs to the run that set it and expires two minutes after the action time
  limit (11 minutes by default). A run that dies without removing its marker
  therefore delays that bird by about 20 minutes, not 10: the marker outlives
  the next 10-minute cycle, whose trigger skips as `already_running`, and the
  bird is pulled on the cycle after.
- **backfill** (executable) — operator-triggered historical load for a study,
  processed **newest-first**: recent history reaches EarthRanger before older
  data. Works on a fresh integration and on one that already has collection
  history: each individual is back-filled down from its recorded coverage
  floor (`coverage_start`) toward `start`, so backfill and the steady-state
  pull partition the timeline with no gap or overlap. Each cascade step
  processes a bounded window descending toward `start`
  (`MAX_RECORDS_PER_BACKFILL_WINDOW`, adaptively shrunk down to
  `MIN_BACKFILL_WINDOW_SECONDS` on dense data); progress is persisted every
  window, so an interrupted job resumes with no rework. Set `restart: true` to
  clear a stuck/previous job for the same parameters and start over. Config:
  `study_id`, optional `individual_ids`, `start` (a date or `"all"`), optional
  `backfill_max_concurrency`, `restart`.
- **backfill_events_for_individual** (internal) — self-cascading worker for one
  individual: fetches `[start, end)` in time-budgeted steps under the shared
  Movebank connection semaphore, sends to Gundi, and on completion hands the
  full `(timestamp, event_id)` cursor to `pull_events_for_individual` so
  steady-state collection continues without a gap or duplicates.
- **reread_individuals** (executable) — operator action to refill gaps that
  neither the regular pull (which moves forward from its cursor) nor the
  backfill (which only fills history before the pull's first coverage) can
  reach. Config: `study_id`, `individual_ids` (1 to 50) and `start` (a past
  date, UTC). `study_id` must be the study this connection's Pull Observations
  action pulls, since that pull carries out the re-read; another study is
  rejected, and so is a connection whose scheduled pulling is turned off. Set
  `cancel` to remove the listed individuals' queued re-reads instead (no
  `start` needed): a running re-read stops after the window it is sending and
  the individual returns to its regular pull. A `start` before an individual's first Movebank record is moved
  up to that record. For each listed individual it queues a re-read request from
  `start` and forces the individual due; individual IDs not in the study come
  back as `unknown_individual_ids`, and an individual that already has a
  request from an earlier or equal date keeps it (running the action again
  with the same date does not start a re-read over). Nothing is fetched by the
  action itself: the individual's next `pull_events_for_individual` run
  re-reads each sensor from `start` up to that sensor's own cursor (or, if
  it has none, the time the re-read first ran, kept in the request; when the
  re-read finishes, that sensor gets a pull cursor 72 hours before that time,
  so the pull carries on from there) with no event-id filter, instead of pulling forward; a sensor
  whose cursor is at or before `start` is skipped, and a request with nothing
  to read is dropped with a warning. Progress is saved after every window, so
  a re-read too big for one run continues on the following runs; the pull
  cursors are never changed, and normal pulling resumes once the re-read is
  done. While a re-read is in progress the individual is not pulled forward,
  so its live data pauses until the re-read finishes. An individual that
  cannot be pulled (no start timestamp or no supported sensor) has its
  request dropped with a warning. Records already delivered in the range are
  sent again on purpose; Gundi is expected to drop them as duplicates.
- **list_studies** and **list_individuals** (reference, called by the portal) —
  feed the searchable pickers on the Study ID and Individual IDs form fields,
  so an operator can search by name instead of typing IDs. `list_studies`
  searches the studies the account can see by name or ID; `list_individuals`
  searches one study's individuals by local identifier, nick name, ring ID or
  ID. Each returns at most 50 options. An empty study search returns nothing
  (the list runs to thousands); an empty individual search lists the study's
  first 50. Typing a raw ID into either field still works. Movebank has no
  name search, so each list is fetched whole and cached in Redis per account.

### Shared integration type

The `movebank` integration type in Gundi is not this runner's alone. Other
services read configurations on the same type, and registering this runner
(`register_integration_in_gundi`) adds or updates only the actions it
defines. It never removes the others.

| Action | Owner | Notes |
|---|---|---|
| `auth` | this runner (registers it) | Also read by `gundi-movebank-dispatcher` for its Movebank credentials, through `gundi-core`'s `MBAuthActionConfig` (`username`, `password`). Renaming or adding a required field here breaks the dispatcher. |
| `pull_observations`, `backfill`, `reread_individuals`, `list_studies`, `list_individuals` | this runner | |
| `push_observations` | `gundi-movebank-dispatcher` | The dispatcher refuses to send without this configuration. |
| `permissions` | `cdip` (portal backend) | Builds the permissions file sent to Movebank. |
| `pull_positions`, `fetch_study_individuals` | none found (stage only) | No service code reads them as of 2026-11-24. Left in place. |

Do not remove an action from the type because this repo does not define it.
`app/actions/tests/test_shared_type_contract.py` fails when a change here
would break the dispatcher's read of `auth`, or would register an action
another service owns.

### Settings

- `MOVEBANK_MAX_CONNECTIONS` (default 25) — shared per-username Movebank
  connection ceiling (Movebank allows ~31).
- `MOVEBANK_PULL_MAX_CONNECTIONS` (default 20) — lower ceiling for per-bird
  pulls, leaving headroom below the shared ceiling for study listings. A value
  above `MOVEBANK_MAX_CONNECTIONS` is cut down to it.
- `STUDY_LISTING_SLOT_WAIT_SECONDS` (default 45) — how long a study listing
  waits for a free connection slot before giving up.
- `PULL_SLOT_WAIT_SECONDS` (default 30) — how long one per-bird pull or re-read
  run waits, in total across all its queries, for a free connection slot
  before it skips. 0 skips at once.
- `REREAD_SLOT_WAIT_SECONDS` (default 240) — the same wait for a run that
  carries out a queued re-read. Longer, because a re-read that keeps losing the
  slot also holds back the bird's regular pulls. Time spent waiting is added
  to the re-read's fetching time; the wait is cut down to leave 30 seconds of
  the execution limit after both.
- `MOVEBANK_CONNECT_FAIL_FAST` (default true) — a Movebank call that cannot
  open a connection gives up after one connection retry (about 6 seconds)
  instead of retrying for about a minute while holding its connection slot.
  Read timeouts, 5xx and 429 answers are retried as before. `false` restores
  the client's own retries.
- `MOVEBANK_RETIRE_UNREACHABLE_INSTANCES` (default true) — an instance that
  has never had an answer from Movebank, after at least 5 calls that could not
  connect over at least 30 seconds, shuts itself down so Cloud Run replaces
  it, provided another instance reached Movebank since it began failing.
  During a real Movebank outage no instance retires.
- `OUTBOUND_ADDRESS_LOOKUP_URL` (default `https://checkip.amazonaws.com`) —
  an instance asks this plain-text service for its outbound address and logs
  it, once when it first gets an answer from Movebank and again if it retires.
  Empty turns the lookup off.
- `ACCESSORY_SETTLING_HOURS` (default 12) — how far back accessory-measurements
  queries re-read, since those records can arrive hours late.
- `GPS_SETTLING_HOURS` (default 72) — how far back GPS queries re-read, so fixes
  that reach Movebank late with earlier timestamps are not skipped. The margin
  is read with the first GPS query of a run, and a later window that returned
  GPS records is read again from the margin before it is sent. Late fixes
  found there do not count towards `MAX_RECORDS_PER_PULL_WINDOW`, never shrink
  the pull window, and are sent even when the window itself is discarded for
  being too dense.
- `SETTLING_MAX_EVENTS` (default 5000) — caps the GPS re-read for dense tags:
  the margin shrinks to the time this many events span at the tag's rate: the
  highest GPS rate measured from its pull windows within the last
  `GPS_SETTLING_HOURS`, or, until one has been measured, its lifetime average
  over all sensor types.
- `PULL_RECHECK_INTERVAL_SECONDS` (default 3600) — how long after a pull that
  found data a bird is checked again. Each consecutive empty pull doubles the
  wait, up to `PULL_SAFETY_INTERVAL_SECONDS`. A change in Movebank's event
  count for a bird brings it back sooner, but never sooner than this interval
  once two pulls in a row have found nothing (the count can change for sensor types this
  integration does not read).
- `PULL_SAFETY_INTERVAL_SECONDS` (default 21600) — longest wait between checks
  of one bird (default sequence 1 h, 2 h, 4 h, 6 h). Set equal to
  `PULL_RECHECK_INTERVAL_SECONDS` for a flat check.
- `PULL_SCHEDULE_ENABLED` (default `true`) — set `false` to try every bird on
  every tick, as before the schedule existed. Turning it off does not shorten
  back-offs already scheduled: a bird keeps its stored next-due time, up to
  `PULL_SAFETY_INTERVAL_SECONDS` away.
- `OVERDUE_WARNING_HOURS` (default 3) — log a warning for a bird that has been
  waiting for a pull longer than this. On first deploy expect overdue warnings
  from this hour on until the fleet settles into its schedule; raise it for the
  first day if they are noise.
- `BACKFILL_MAX_CONCURRENCY` (default 8) — individuals in flight per backfill job.
- `REFERENCE_CACHE_TTL_SECONDS` (default 600) — how long the study and
  individual lists behind the pickers are cached. The portal queries on every
  keystroke; the cache keeps that to one Movebank request per list per TTL, so
  lookups do not compete with pulls and backfills for connection slots.
- `PUBSUB_REDELIVER_TRANSIENT_FAILURES` (default `false`) — answer PubSub with a
  5xx for transient action failures so the message is redelivered. Off because
  `pull_observations` and the backfill cascade are not idempotent; every action
  resumes from persisted state on its next tick.

