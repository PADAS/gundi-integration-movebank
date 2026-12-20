# Add your integration-specific settings here
from app.settings.base import env

# Movebank connection budget, shared across all integrations using the same
# Movebank username (Movebank documents ~31 simultaneous connections per user).
MOVEBANK_MAX_CONNECTIONS = env.int("MOVEBANK_MAX_CONNECTIONS", 25)
# Ceiling for per-bird pulls, below MOVEBANK_MAX_CONNECTIONS so study listings
# (which use the full budget) always have headroom. Never above
# MOVEBANK_MAX_CONNECTIONS: lowering the shared budget lowers this one too.
MOVEBANK_PULL_MAX_CONNECTIONS = min(env.int("MOVEBANK_PULL_MAX_CONNECTIONS", 20), MOVEBANK_MAX_CONNECTIONS)
# How long a study-level listing waits for a free connection slot before giving up.
STUDY_LISTING_SLOT_WAIT_SECONDS = env.int("STUDY_LISTING_SLOT_WAIT_SECONDS", 45)
# How long one per-bird pull (or re-read) run may wait, in total across all its
# queries, for a free connection slot before it skips. 0 skips at once.
PULL_SLOT_WAIT_SECONDS = env.int("PULL_SLOT_WAIT_SECONDS", 30)
# How long a run that carries out an operator-queued re-read waits, in total,
# for a free connection slot. Much longer than a regular pull's wait: re-reads
# are rare, and with the short wait one can lose the slot on every run for
# days, which also holds back the bird's regular pulls. The time spent waiting
# is added to the re-read's time for fetching, so the two together must stay
# under MAX_ACTION_EXECUTION_TIME (240 + 270 with the default 540).
REREAD_SLOT_WAIT_SECONDS = env.int("REREAD_SLOT_WAIT_SECONDS", 240)
# When on, a Movebank call that cannot open a connection (connect timeout or
# connect error) gives up after one retry of the connection itself, about 6
# seconds, instead of being tried again by the client's retry loop. A call that
# cannot connect holds a connection slot and a request seat the whole time, so
# giving up early returns both. Read timeouts, 5xx and 429 answers are retried
# as before. false restores the client's own retries (about a minute per call
# that cannot connect).
MOVEBANK_CONNECT_FAIL_FAST = env.bool("MOVEBANK_CONNECT_FAIL_FAST", True)
# When on, an instance that has never had an answer from Movebank, has had at
# least 5 calls fail to connect over at least 30 seconds, and can see in Redis
# that another instance reached Movebank since it began failing, shuts itself
# down so Cloud Run replaces it. During a real Movebank outage nobody retires.
MOVEBANK_RETIRE_UNREACHABLE_INSTANCES = env.bool("MOVEBANK_RETIRE_UNREACHABLE_INSTANCES", True)
# Where an instance asks what address its outbound traffic comes from: once
# when it first gets an answer from Movebank, and when it retires, for the log. A plain-text "what is my IP" service; the request
# carries no data. Empty turns the lookup off.
OUTBOUND_ADDRESS_LOOKUP_URL = env.str("OUTBOUND_ADDRESS_LOOKUP_URL", "https://checkip.amazonaws.com")
# How long a study's attribute list is cached in Redis. This list is study
# configuration (which fields the study advertises for a sensor type), so it
# changes only when a study owner reconfigures. Caching it shared-per-study
# removes the largest source of redundant Movebank traffic: without it every
# individual re-fetches it on every tick, because movebank-client's own cache
# lives on the client instance and each sub-action builds a fresh client.
MOVEBANK_STUDY_ATTRIBUTES_TTL_SECONDS = env.int("MOVEBANK_STUDY_ATTRIBUTES_TTL_SECONDS", 21600)  # 6h
# How long the study and individual lists behind the portal's pickers are
# cached in Redis, per Movebank account. The portal queries on every keystroke
# and Movebank has no name search, so without this each keystroke would
# download the full list and take a connection slot.
REFERENCE_CACHE_TTL_SECONDS = env.int("REFERENCE_CACHE_TTL_SECONDS", 600)  # 10 min
# Accessory-measurements records can arrive at Movebank hours after their
# timestamp; the accessory query re-reads this many hours so late arrivals are
# caught (the event-id filter drops already-sent events, so no duplicates).
ACCESSORY_SETTLING_HOURS = env.int("ACCESSORY_SETTLING_HOURS", 12)
# GPS fixes can also reach Movebank late, carrying earlier timestamps than the
# saved cursor; the GPS query re-reads this many hours behind its cursor. The
# margin shrinks for dense tags so it never spans more than SETTLING_MAX_EVENTS
# events at the tag's average rate.
GPS_SETTLING_HOURS = env.int("GPS_SETTLING_HOURS", 72)
SETTLING_MAX_EVENTS = env.int("SETTLING_MAX_EVENTS", 5000)
# Per-bird pull schedule. After a pull with data a bird is checked again after
# PULL_RECHECK_INTERVAL_SECONDS; each consecutive empty pull doubles that wait,
# capped at PULL_SAFETY_INTERVAL_SECONDS. A changed Movebank event count also
# makes a bird due. Set both equal for a flat check.
PULL_RECHECK_INTERVAL_SECONDS = env.int("PULL_RECHECK_INTERVAL_SECONDS", 3600)
PULL_SAFETY_INTERVAL_SECONDS = env.int("PULL_SAFETY_INTERVAL_SECONDS", 21600)
# Off restores the old behaviour: every bird is tried on every tick.
PULL_SCHEDULE_ENABLED = env.bool("PULL_SCHEDULE_ENABLED", True)
# Warn when a listed bird has been due and waiting longer than this many hours.
OVERDUE_WARNING_HOURS = env.float("OVERDUE_WARNING_HOURS", 3)
# Rolling-queue width for a backfill job: how many individuals are in flight at
# once. Deliberately below MOVEBANK_MAX_CONNECTIONS so backfill never starves
# the steady-state pull or other integrations on the same username.
BACKFILL_MAX_CONCURRENCY = env.int("BACKFILL_MAX_CONCURRENCY", 8)

# Backfill step budgeting. A cascade step sends one window at a time and never a
# window larger than this many events, bounding the send loop so a step always
# finishes inside MAX_ACTION_EXECUTION_TIME. A fully-fetched window over the cap
# is discarded and the window shrunk (see below), then retried.
MAX_RECORDS_PER_BACKFILL_WINDOW = env.int("MAX_RECORDS_PER_BACKFILL_WINDOW", 5000)
# Steady-state pull counterpart: a window holding more than this many
# observations is discarded and shrunk (same floor and safety factor as the
# backfill), so one window is always small enough to send inside the run.
MAX_RECORDS_PER_PULL_WINDOW = env.int("MAX_RECORDS_PER_PULL_WINDOW", 2000)
# Floor for the adaptive backfill window (seconds): it shrinks on overflow but
# never below this. At the floor an over-cap window is sent anyway (a burst
# denser than the floor window can hold).
MIN_BACKFILL_WINDOW_SECONDS = env.int("MIN_BACKFILL_WINDOW_SECONDS", 300)
# Safety factor when proportionally shrinking the window on overflow, so the
# resized window aims comfortably below the cap rather than exactly at it.
BACKFILL_WINDOW_SHRINK_SAFETY = env.float("BACKFILL_WINDOW_SHRINK_SAFETY", 0.8)
# Growth factor applied to the backfill window after a window that held no
# events, so an empty stretch (data gap, or the span before the tag's first
# record) is crossed in a few queries instead of one per floor-sized window.
# The overflow guard shrinks it again as soon as data reappears.
BACKFILL_EMPTY_WINDOW_GROWTH = env.float("BACKFILL_EMPTY_WINDOW_GROWTH", 2.0)
# Ceiling for that growth (seconds). 90 days keeps a single Movebank query
# bounded even when nothing comes back.
MAX_BACKFILL_WINDOW_SECONDS = env.int("MAX_BACKFILL_WINDOW_SECONDS", 90 * 86400)
# Second ceiling on that growth, relative to the individual's density-sized
# window: the window never grows past this many density windows, so the first
# fetch that lands on real data again is bounded by about this many times
# MAX_RECORDS_PER_BACKFILL_WINDOW rows rather than 90 days of a dense tag.
BACKFILL_EMPTY_WINDOW_MAX_MULTIPLE = env.float("BACKFILL_EMPTY_WINDOW_MAX_MULTIPLE", 8.0)
# An operator's backfill start earlier than the individual's first Movebank
# record is pulled up to that record minus this margin, so the cascade stops
# when it reaches the tag's real history instead of scanning empty years.
BACKFILL_START_CLAMP_MARGIN_SECONDS = env.int("BACKFILL_START_CLAMP_MARGIN_SECONDS", 86400)
# A window whose fetching consumed at least this fraction of the step budget
# before the budget ran out is "too slow" and is retried with a halved
# window. Below it, running out of budget is just the normal end of a step
# (the last window of every step straddles the deadline) and the window is
# left alone, so it does not ratchet down to the floor step after step.
SLOW_WINDOW_BUDGET_FRACTION = env.float("SLOW_WINDOW_BUDGET_FRACTION", 0.5)
# How long a cancelled backfill job's tombstone lives after the job has drained.
# PubSub is at-least-once, so a duplicate delivery of an already-processed step
# can arrive after the job's working state is gone; the tombstone is what makes
# that late step short-circuit instead of resuming a cancelled backfill. Keep it
# comfortably above the commands subscription's message-retention window. It is
# one small key per cancelled job, and an intentional re-run drops it up front.
CANCELLED_JOB_TOMBSTONE_SECONDS = env.int("CANCELLED_JOB_TOMBSTONE_SECONDS", 86400)

# Observations per POST to the Gundi Sensors API. Both the steady-state pull
# and the backfill chunk each window by this before sending. The API accepts
# or rejects a batch as a whole and the send helper retries a whole batch, so
# a larger value trades fewer round trips for more work lost per rejection.
OBSERVATIONS_BATCH_SIZE = env.int("OBSERVATIONS_BATCH_SIZE", 200)


# How long a backfill step waits inside its request before re-publishing itself
# after a transient refusal, with +/-50% jitter. An immediate re-publish turns a
# busy pull tick into thousands of pushes per minute (Cloud Run 429s, and every
# extra push is another chance for an at-least-once duplicate delivery). A
# Movebank 429 gets the longer wait and does not count toward BACKFILL_MAX_ATTEMPTS.
# Both stay well inside the 540s step cancel even when raised late in a step.
BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS = env.int("BACKFILL_NO_SLOT_RETRY_DELAY_SECONDS", 15)
BACKFILL_RATE_LIMIT_RETRY_DELAY_SECONDS = env.int("BACKFILL_RATE_LIMIT_RETRY_DELAY_SECONDS", 45)
# The wait after a backfill step could not open a connection to Movebank. The
# attempt counts toward BACKFILL_MAX_ATTEMPTS; with MOVEBANK_CONNECT_FAIL_FAST
# on, the failure itself takes seconds, so this wait is what keeps a bird from
# being abandoned in under two minutes of Movebank being unreachable (with 60
# it takes roughly four to six minutes, as it did before failing fast).
BACKFILL_UNREACHABLE_RETRY_DELAY_SECONDS = env.int("BACKFILL_UNREACHABLE_RETRY_DELAY_SECONDS", 60)

# Lease on a running backfill step (one per individual). The step renews it every
# third of this period; a step that dies without handing off loses it after one
# period, and a redelivery of that step then takes over. A delivery that finds
# the lease held waits up to 1.5 periods, polling, before treating itself as a
# duplicate; that wait counts against the step's own time budget.
BACKFILL_STEP_LEASE_SECONDS = env.int("BACKFILL_STEP_LEASE_SECONDS", 30)
BACKFILL_STEP_CLAIM_POLL_SECONDS = env.float("BACKFILL_STEP_CLAIM_POLL_SECONDS", 3.0)
