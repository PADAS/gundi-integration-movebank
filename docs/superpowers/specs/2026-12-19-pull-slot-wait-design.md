# Pull: wait briefly for a Movebank connection slot

Status: draft for approval, 19 December 2026.
Related: ERCS-9185, GUNDI-6103, `ticket-intelligent-scheduling-movebank-case.md`.

## Why

A per-bird pull that finds no free Movebank connection slot skips at once. Every
study listing starts on the ten-minute mark, so about 3,300 bird pulls arrive in
two and a half minutes against 20 pull slots. Measured on production on
19 December, 04:00–16:00 UTC:

- 94.9% of bird pull attempts were skipped for no slot.
- About 170 of 3,300 pulls succeeded per cycle; 254 event queries reached Movebank.
- No slot was in use for the last five and a half minutes of each cycle.
- 418 of 3,551 birds had no successful pull in 12 hours.

The slots are not short; they are idle most of the time. This change makes a
bird pull wait a short time for a slot, so the work that arrives in a burst is
done over a longer stretch of the cycle.

The alignment of every connection on the same cron is a server matter and is
left to the intelligent scheduling story.

## Goals

- Many more bird pulls complete per cycle with the same 20 slots.
- A bird that is due gets a pull within a few cycles, not by lottery.
- One setting returns the runner to today's behaviour.

## Not in this change

- No change to the cron or to when listings start.
- No cap on how many birds a listing triggers, and no longest-waiting-first order.
- No queue or worker chains.
- No change to the backfill, which has its own retry on a missing slot.
- No change to the study listing's own 45-second wait.
- No edits to template-owned files.

## Anti-goal

A pull must never hold a request for minutes waiting. The runner has 32 request
seats in production (4 instances × 8). A long wait would fill them with idle
requests and block the listings.

## Approaches considered

| | Approach | Trade-off |
|---|---|---|
| A | Bird pulls wait briefly for a slot | Small change. Relies on Pub/Sub redelivery to carry the overflow. Order stays random. |
| B | A, plus each listing triggers its longest-waiting birds first, up to a cap | Fairer, smaller burst. The cap is per connection and cannot see the other 172. |
| C | One Redis queue served by a fixed number of worker chains | Strict order, no burst. Large change; chains can die or multiply. |

Chosen: A (Chris, 19 December). B is the follow-up if birds are still starved
after a day of measurements. C belongs with the server scheduling work.

## Design

### 1. The wait

- New setting `PULL_SLOT_WAIT_SECONDS`, default 30. Zero means skip at once, as today.
- The regular pull and the re-read take their slot with `wait_for_movebank_slot`
  in place of `movebank_slot`, with the same pull ceiling
  (`MOVEBANK_PULL_MAX_CONNECTIONS`). That helper already exists and already
  retries every 1–3 seconds until its time is up.
- The wait is one budget for the whole run, not per query. A run that makes
  several queries (two sensors, several windows) can wait 30 seconds in total.
  Each query gets what is left; when nothing is left, a busy slot skips at once.
- When the budget runs out the run ends exactly as a no-slot skip does today:
  same log line, same result, same schedule outcome, progress so far kept.

### 2. One pull per bird at a time (my addition)

Nothing stops two pulls of the same bird running together. Both would read the
same cursor and send the same fixes, and Gundi does not drop the repeat because
each observation carries a fresh `loaded_at`. Today a skipped pull ends in
milliseconds, so an overlap is unlikely. A pull that waits 30 seconds can still
be running when the next cycle's trigger or a Pub/Sub redelivery arrives.

- At the start of a bird pull, after the due check, set a per-bird marker in
  Redis (`movebank_schedule.claim_pull`) holding a token unique to the run. A
  claim repeated with the same token succeeds, so a lost reply is never read as
  another run's marker.
- Once the marker is held, read the schedule again and skip as `not_due` if
  another run pulled the bird in the meantime. The outcome is recorded against
  this second reading.
- If the marker is already there, return `{"skipped": "already_running"}`. Record
  no schedule outcome and leave the waiting mark alone: the running pull records
  its own.
- Remove the marker when the pull ends, on every exit including an error, a
  cancelled task and a claim that was interrupted. Only the run whose token the
  marker holds can remove it.
- The marker expires 120 seconds after the action time limit
  (`MAX_ACTION_EXECUTION_TIME`, 540 by default, so 660 seconds), so it outlives
  any run that set it and a crashed instance cannot block a bird for longer
  than that. Because 660 seconds is longer than the 600-second cycle, a crashed
  run delays its bird by about 20 minutes (accepted).
- If Redis fails when setting the marker, the pull goes ahead. The guard must
  never be the reason a bird is not pulled.

This can be dropped from the change if you would sooner keep it to the wait
alone; the cost is a small chance of repeated observations.

### 3. What carries the overflow

With pulls waiting, the 32 request seats fill. Cloud Run turns away the pushes
it cannot seat, and Pub/Sub redelivers them after 10 to 600 seconds, up to
20 times. That redelivery is what spreads the burst across the cycle. A pull
that arrives late is still safe:

- If the bird was pulled in the meantime, the due check skips it.
- If it is still due, it is pulled, which is the wanted result.
- If it goes to the dead letter topic after 20 attempts, the next listing
  triggers the bird again.

### 4. Documentation

README: the new setting, and the line that says a pull skips when no slot is
free.

## Tests

- A slot freed within the budget is taken and the pull completes.
- The budget running out ends the run as today's no-slot skip, for the regular
  pull and for the re-read.
- `PULL_SLOT_WAIT_SECONDS=0` skips at once without sleeping.
- The budget is shared: a run that waited 20 seconds for its first query has
  10 seconds for its second.
- A second pull of a bird whose marker is set returns `already_running`, records
  no outcome and sends nothing.
- The marker is removed after a completed pull, a skip, an error and a
  cancellation.
- A Redis error when setting the marker does not stop the pull.

## How we will know it worked

Compare 12 hours after deploy with the 19 December baseline, from the runner
logs:

| Measure | Baseline | Want |
|---|---|---|
| Successful bird pulls per hour | about 1,100 | several times higher at first, then falling as birds stop being due |
| Share of attempts skipped for no slot | 94.9% | well under half |
| Birds with no successful pull in 12 hours | 418 | close to zero |
| Event queries in the last five minutes of a cycle | almost none | spread across the cycle |
| Listings lost to no slot or to Cloud Run refusals | to be measured before deploy | no worse |

## Risks

- **Listings are delayed.** Waiting pulls can hold all 32 seats when a cycle
  starts, so a listing push may be turned away and redelivered 10 seconds or more
  later. Five connection slots stay reserved for listings (25 against 20), but
  seats are not reserved. Raising the Cloud Run instance limit alongside this
  change (an infra change, offered by Chris on 19 December) removes most of this
  risk. If listings still suffer, lower the wait.
- **Redeliveries pile up.** If a cycle's pulls are not served before the next
  cycle, redelivered pushes add to the next burst. I expect the burst to shrink
  once birds are actually pulled, because a pulled bird is no longer due, but
  that is an estimate from the schedule's rules, not a measurement.
- **Order is still random.** Waiters retry at random intervals, so a bird can
  still lose several cycles in a row. That is what approach B would address.
- **Movebank rate limits.** More queries per cycle reach Movebank. The slot
  count is unchanged, so concurrency does not rise, but the request rate does.

## Rollback

Set `PULL_SLOT_WAIT_SECONDS=0` in the service's environment. No data or state
migration is involved. The per-bird marker is harmless when pulls do not wait.

## Left to the builder

- Whether the budget is tracked with a deadline passed to the helper or by
  measuring each wait.
- The exact name and placement of the marker helpers.
