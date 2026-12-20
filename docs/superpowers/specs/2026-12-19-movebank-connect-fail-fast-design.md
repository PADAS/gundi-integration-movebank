# Movebank client: fail fast when a connection cannot be opened

Date: 2026-12-19. Status: proposed, not approved.

## Why

Since release-20261219 went to production (19 Dec, 19:53 UTC) some runner
instances cannot open a TCP connection to Movebank at all. Of 44 instances
seen since 19:00 UTC, 34 never had a connection timeout and 10 never had one
successful Movebank call; none was mixed. About 2 of the 8 instances are bad
at any time. The cause is not established. The pattern fits connections being
dropped by source address, and infra PR 171 (NAT egress, one shared address)
tests that.

Whatever the cause, the client makes a call that cannot connect expensive.
The runner takes a Movebank connection slot (20 for pulls, 25 in total on the
shared account) before the call, and the client then:

- tries the connection up to 6 times (`AsyncHTTPTransport(retries=5)`), 3.1 s
  each, with pauses of 0, 0.5, 1, 2 and 4 s between them: about 26 s;
- repeats that up to 3 times with a 10 s pause (`backoff.on_exception`, capped
  at 60 s in total).

So one doomed call holds a slot for roughly a minute (estimated from the
client's settings, not measured). With a quarter of the instances bad, a large
share of the slots is held by calls that cannot succeed.

## Goal

A call that cannot open a connection gives up in about 6 seconds and releases
its slot. The work is retried on the next 10-minute cycle, as it is today.

Not goals:

- Curing an instance that cannot reach Movebank. NAT egress is the attempt at
  that. Retiring bad instances was considered and is on hold: under NAT a
  replacement would use the same address.
- Changing how read timeouts, 5xx responses or 429 responses are retried.
- Changing the POST calls (`post_permissions`, `post_tag_data`). They do not go
  through `_call_api` and the runner does not use them.

Must not happen: other users of the client change behaviour without asking for
it. The Movebank dispatcher pins `movebank-client==1.0.0` today and must be able
to move to a later version with the retries it has now.

## Approaches

1. **Opt-in option on the client, set by the runner (chosen).** The client
   gains one constructor option; its defaults stay as they are. The runner's
   own subclass turns the option on and lowers the transport retries.
2. **Change the client's defaults.** Less code, but every user of the client
   gets the new behaviour on upgrade.
3. **Do it in the runner only**, by wrapping each call in a short timeout. No
   client release, but it would cut off slow, healthy downloads as well, and
   the runner builds the client in eight places.

Approach 1 is chosen: it keeps the behaviour change where the problem is and
gives one place to switch it off.

## Design

### movebank-client 1.3.3

- New constructor option `retry_connect_failures` (bool, default `True`).
- In `_call_api`, when the option is `False` and the request raises
  `httpx.ConnectTimeout` or `httpx.ConnectError`, the exception is marked and
  raised again. The `backoff.on_exception` decorator gets a `giveup` function
  that returns true for a marked exception, so it is not retried.
- The exception that reaches the caller is the original httpx exception,
  unchanged in type. The runner classifies `httpx.TransportError` as "could not
  reach the provider" (a recoverable warning); that must keep working.
- `max_http_retries` already exists as a constructor option and is not changed.
- With the default (`True`) the client behaves exactly as 1.3.2 does.

Tests (client repo):

- Default: a connection timeout is retried as today (3 calls).
- Option off: a connection timeout and a connection error each make 1 call and
  raise the httpx exception type unchanged.
- Option off: a read timeout and a 5xx are still retried (3 calls); a 429 still
  follows the rate-limit retries.
- `max_http_retries` reaches the transport.

### Runner

- New setting in `app/settings/integration.py`:
  `MOVEBANK_CONNECT_FAIL_FAST = env.bool("MOVEBANK_CONNECT_FAIL_FAST", True)`.
- `app/actions/client.py`, `MovebankClient.__init__`: when the setting is on,
  default `retry_connect_failures` to `False` and `max_http_retries` to `1`
  (two connection attempts, about 6.2 s). A caller that passes either option
  keeps its own value. When the setting is off, nothing is passed and the
  client's defaults apply.
- All eight places that build the client use this subclass already, so no
  handler changes.
- `requirements.in`: `movebank-client~=1.3.3`, then recompile both locks.
- README: the new setting.

Tests (runner): the subclass passes both options when the setting is on, passes
neither when it is off, and does not override a caller's explicit value.

## Trade-off

On a healthy instance, a brief network blip that today's retries would ride
out (up to a minute) now fails the listing or the bird pull after two attempts.
It is retried on the next cycle. Two attempts, not one, keep some tolerance.

A backfill step counts a connection failure as one of its six consecutive
attempts before abandoning the bird. Failing in 6 seconds instead of a minute
would use those up in under two minutes, so after a connection failure the
step waits `BACKFILL_UNREACHABLE_RETRY_DELAY_SECONDS` (default 60, with the
usual jitter and 60-second cap) before the next attempt instead of 15. That
keeps abandonment at roughly four to six minutes of Movebank being unreachable.

## Rollout and rollback

1. Release movebank-client 1.3.3 (GitHub release publishes to PyPI).
2. Runner PR with the bump and the subclass change; release as usual.
3. Rollback without a release: set `MOVEBANK_CONNECT_FAIL_FAST=false` in the
   infra repo.

No action type changes; no re-registration.

## Not verified

- The one-minute figure for a doomed call today.
- That a bad instance fails only at connect. Every failure seen so far was a
  TCP connect timeout; a bad instance that connects but then stalls would not
  be helped by this change.
- The effect on slot use in production. To be measured after deploy: connection
  timeout give-ups per cycle, and how long a failing call holds its slot.
