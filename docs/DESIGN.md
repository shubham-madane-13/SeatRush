# SeatRush design doc

**Problem.** 10,000 people want a few hundred seats, all at once. Requirements: never sell a seat twice,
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

A purchase is a **group of 1-10 seats, side by side in one row, not split by an aisle** (validated on the
server, not just in the browser).

1. **Claim (Redis, atomic, all-or-nothing).** One Lua script checks *every* seat key, and only if all are
   free sets them all (`seat:<show>:<id>` = user, 2-minute expiry) and records the user's single active hold.
   Redis runs a script as one step, so two people with overlapping groups can never each get half
   (`test_hold_is_all_or_nothing`).
2. **Commit (PostgreSQL, atomic).** In one transaction:
   `UPDATE seats SET status='booked' WHERE show_id=… AND id = ANY(…) AND status='available'`. If fewer rows
   change than seats requested, the whole transaction rolls back and the buyer loses. Backed by
   `UNIQUE(show_id, seat_id)` on bookings.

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

## Accounts

Sign-up is three steps, each guarded by a short-lived Redis record:

| Step | What is stored | Protections |
|---|---|---|
| 1. name + email | `signup:<email>` = names + **HMAC of the OTP** (never the OTP itself), 10 min | OTP from `secrets.randbelow` (CSPRNG), always 6 digits; 30 s resend cooldown |
| 2. OTP | `setpw:<token>` (random, one-time, 15 min) | max 5 wrong tries then the code is dead; constant-time compare; a code works once |
| 3. password ×2 | row in `users` | ≥8 chars, a letter and a number; must match; hashed with **scrypt** + random salt (stdlib) |

Login uses the same generic error for "no such email" and "wrong password" and does equal work for both
(dummy hash), and locks an email after 5 failures for 15 minutes. A session is a random token in Redis,
sent as an **HttpOnly, SameSite=Lax cookie** (scripts may use `Authorization: Bearer`). The rate limiter and the
waiting room are keyed by *session*, not a client-supplied header, so identity can't be spoofed.

### Email OTP service (sign-up, login by code, password reset)

All three flows share one engine (`Auth._issue_otp` / `_consume_otp`), so the protections are identical:
a code is a CSPRNG 6-digit number, stored as an HMAC keyed by `SEATRUSH_SECRET` (a Redis leak doesn't reveal
codes), valid 10 minutes, consumed atomically (`DEL` returns 1 for exactly one of two simultaneous requests),
dead after 5 wrong tries, and **scoped by purpose** (`otp:<purpose>:<email>`) so a login code can't reset a
password. Sending is limited by a 30 s cooldown and by hourly caps per email and per IP, so the form can't be used
to flood someone's inbox. For *login* and *reset*, unknown emails go through the same limits and return the same
response (no mail is sent), so the endpoints can't be used to discover who has an account. A successful password
reset revokes every session of that user (`usersessions:<id>` index); a successful login-by-code also clears a
password lockout, since it proves control of the inbox.

Trade-offs: sign-up reveals whether an email is already registered (needed for a helpful message; a
production system might email instead). There is no password reset or "log out everywhere" yet. The OTP is
emailed in plaintext over whatever SMTP you configure - use TLS (the mailer does STARTTLS/SSL).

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
* **One hold per user** (of up to 10 seats) keeps a single buyer from sweeping the room while others wait.
* **Each show has its own inventory** (`seats` is keyed by `(show_id, seat)`), so selling out the 10:05 show
  never affects the 1:15 show. The waiting room is global, which is simple but means one queue for all shows.

## Scaling out

The API server is stateless (all state is in Redis/PostgreSQL), so run several behind a load balancer.
The queue's admitter uses a short Redis lock so N servers still admit one batch per interval. Admission is
a single Lua script, so a crash can't lose people between "left the queue" and "marked admitted".

## Evidence

`scripts/run_loadtest.sh {naive|atomic|full}` – 1,000 logged-in users, 243 seats (one show):

* naive: double bookings (the bug is real, caused by check-then-write across an `await`).
* atomic / full: exactly 243 seats booked, 0 duplicates; queue admitted strictly in ticket order.
* `--group-max 4`: users buy adjacent groups; the receipts users were given always equal what PostgreSQL holds.

## Out of scope

Real payments, password reset, per-show waiting rooms, admin UI for creating events.
