# SeatRush design doc

**Problem.** 10,000 people want 500 seats, all at once. Requirements: never sell a seat twice,
hold a seat for 2 minutes while the user pays, free it if they don't, and be fair about who gets in.

## Components and why each exists

| Component | Why it exists | What goes wrong without it |
|---|---|---|
| **Rate limiter** (Redis counter per user/IP per second, 5 rps) | Stops one client (bot) from hogging capacity | A script hammering `/hold` crowds out humans |
| **Waiting queue** (Redis sorted set, ticket = arrival order, admitted 100/s) | Turns a stampede into a steady flow and replaces "fastest connection wins" with "first come, first served" | Server melts under 10k simultaneous requests; fast connections beat early arrivals |
| **API server** (FastAPI, stateless) | Business logic. Holds no data itself, so you can run N copies | A single stateful server is a single point of failure and can't scale out |
| **Redis holds** (`SET seat:A12 user NX EX 120`) | Cheap, atomic, self-expiring claims | Without expiry, abandoned carts lock seats forever; without NX, two users both "get" the seat |
| **PostgreSQL** (`UPDATE … WHERE status='available'`, unique index on `bookings.seat_id`) | Durable source of truth that can *guarantee* correctness | If Redis is flushed or a hold expires mid-payment, nothing stops a double sale |

## How a seat is never sold twice (two independent locks)

1. **Claim (Redis, atomic).** `SET NX` succeeds for exactly one user. A Lua script also enforces
   "one hold per user" in the same indivisible step.
2. **Commit (PostgreSQL, atomic).** `UPDATE seats SET status='booked' WHERE id=… AND status='available'`:
   0 rows updated ⇒ you lost. Backed by `UNIQUE(bookings.seat_id)`.

Redis makes the common case fast; the database makes the worst case safe. Either layer alone would
be enough in the happy path, but together they survive: holds expiring mid-confirm, Redis restarts,
and bugs in the hold logic (tested by `test_db_is_final_judge_even_if_redis_hold_is_lost`).

*Deviation from the sketch in the original plan:* a seat is `available` in PostgreSQL for the whole
time it is held (holds live only in Redis), so the commit condition is `status='available'` rather than
`'held_by_me'`. Ownership of the hold is checked in Redis before the DB is touched.

Two subtle races handled on purpose:
* **Confirm deletes the Redis key**, so a late `SET NX` could "hold" an already-sold seat. `/hold` re-checks
  the DB after claiming and backs out (compare-and-delete) if the seat is booked.
* **Release is compare-and-delete**, so an expired client can never delete someone else's hold.

## Trade-offs

* **Fixed-window rate limiter** is simplest but allows a 2× burst across a window boundary. A sliding
  window / token bucket is smoother, at more Redis work. The caller key is `X-User-Id` or IP; an `X-User-Id`
  is spoofable, so real deployments key on IP/session/account (or both).
* **Admission is time-based** (100 per second), not capacity-based (e.g. "keep ≤100 people shopping").
  Simple and predictable, but if admitted users dawdle the room can fill with browsers. Next step: admit
  as holds/confirms free up.
* **Redis is single-instance.** If it dies, holds are lost (the DB still prevents double sales; users must
  re-pick). Persistence/replication would shrink that window but add complexity and *still* can't make the
  hold itself the source of truth, which is why PostgreSQL stays the judge.
* **`GET /seats` overlays holds with one `MGET`** per request. Cheap at 500 seats; at scale you'd cache the
  seat map for ~1 s (stale reads are harmless because `/hold` is the authority).
* **Redis TTL vs. wall-clock.** The user sees a 2-minute countdown computed from the response; the server's
  clock is Redis's. A confirm in the last milliseconds can be rejected (HTTP 410) – acceptable and safe.
* **One hold per user** keeps a single buyer from sweeping the room while others wait.

## Scaling out

The API server is stateless (all state is in Redis/PostgreSQL), so run several behind a load balancer.
The queue's admitter uses a short Redis lock so N servers still admit one batch per interval. Admission is
a single Lua script, so a crash can't lose people between "left the queue" and "marked admitted".

## Evidence

`scripts/run_loadtest.sh {naive|atomic|full}` – 1,000 users, 500 seats:

* naive: double bookings (the bug is real, caused by check-then-write across an `await`).
* atomic / full: exactly 500 bookings, 0 duplicates; queue admitted strictly in ticket order.

## Out of scope

Real payments, accounts, multiple events, fancy UI.
