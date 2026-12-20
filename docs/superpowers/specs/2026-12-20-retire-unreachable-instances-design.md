# Retire instances that cannot reach Movebank

Date: 2026-12-20. Status: approved by Chris 2026-12-20.

## Why

With direct egress, some Cloud Run instances of `movebank-actions-runner`
cannot open a TCP connection to Movebank for as long as they live. On 19 Dec
it was 10 of 44 instances; on 20 Dec, 7 of 18. None has been mixed: an
instance either always connects or never does. Bad instances still reach
Gundi and Redis.

Routing egress through NAT removed them but put every instance behind one
address, and Movebank then answered about 80% of requests with 429, so NAT
was reverted. Failing fast (`MOVEBANK_CONNECT_FAIL_FAST`) made a bad instance
cheap per call, but it now fails work quickly and takes more of it: bird
pulls lost to connection timeouts went from 59 to 136 in a cycle.

The cause is not known.

## Goal

An instance that cannot reach Movebank, while others can, shuts itself down
within about a minute so Cloud Run replaces it.

## Not goals

- Finding or curing the cause.
- Reducing Movebank's rate limiting.

## Must not happen

- Healthy instances shutting down during a real Movebank outage.
- An instance that has ever reached Movebank shutting itself down.

## Approaches considered

1. Refuse to start when Movebank is unreachable. The startup hook is in the
   template's `app/main.py`, and during a real outage no instance could start.
2. **Retire at runtime from the runner's Movebank client (chosen).** Stays in
   fork-owned code and can tell "this instance is bad" from "Movebank is down".
3. A Cloud Run startup probe that tests Movebank. Needs infra module support
   and a template endpoint, and has the outage problem of the first.

## Design

New module `app/services/movebank_reachability.py`, called from
`MovebankClient._call_api` in `app/actions/client.py`.

- **Fleet signal.** When Movebank answers a call (any HTTP answer, 429 and
  other error statuses included), the instance sets the Redis key
  `movebank:reachable` with a 120-second expiry. At most one write every 10
  seconds per instance.
- **Instance state, in memory.** Whether this instance has ever had an answer
  from Movebank; the number of calls that could not connect
  (`httpx.ConnectTimeout`, `httpx.ConnectError`); when the first of them was.
- **Retire when all hold:** never had an answer; at least 5 calls could not
  connect; at least 30 seconds since the first; the fleet key was written
  after the first of them (read from its remaining expiry). The key outlives
  the last answer by two minutes, so its mere presence would retire instances
  in the first minutes of a real outage.
- **Only the public Movebank host counts.** Calls made with another
  `base_url` (a test server, a mistyped address) are not reported at all.
- **How.** One warning with the counts, then SIGTERM to its own process. The
  container runs a single uvicorn process, which finishes the requests it has
  and exits. Requests routed to it meanwhile fail and Pub/Sub redelivers them.
- **Real outage.** Nobody gets answers, the fleet key expires within two
  minutes, nobody retires.
- **Redis failure.** Reading or writing the key never fails a Movebank call;
  a failed read means no retirement on that call.
- **Other failures** (read timeout, pool timeout) count as neither.
- **Setting.** `MOVEBANK_RETIRE_UNREACHABLE_INSTANCES`, default true.
- **Outbound address.** Before it signals, a retiring instance asks a
  plain-text lookup service (`OUTBOUND_ADDRESS_LOOKUP_URL`, default
  `https://checkip.amazonaws.com`, 3-second limit) for the address its traffic
  comes from and puts it in the warning, to learn whether the instances that
  cannot connect share address ranges. The request carries no data; a failed
  lookup logs "unknown" and does not delay or stop the retirement. Approved by
  Chris 2026-12-20.

## Left to the builder

Names inside the module; log wording.

## Not verified

- That a replacement instance gets a different outbound address.
- How many requests Cloud Run routes to an instance between the signal and
  the process exiting.
