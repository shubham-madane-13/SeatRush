# SeatRush

A fair ticket-booking system for one event with limited seats. Built to learn (and *prove*)
the core system-design ideas: atomic claiming, hold-with-timeout, rate limiting and a
virtual waiting room.

```
Users → Rate limiter → Waiting queue → API server ─┬─ Redis      (seat holds, 2-min timer)
                                                   └─ PostgreSQL (bookings, source of truth)
```

## Quick start

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
scripts/services.sh start          # local PostgreSQL + Redis (or: docker compose up -d)
SEATRUSH_ADMIN=1 .venv/bin/uvicorn app.main:app --port 8000
```

Open <http://localhost:8000> for the web page, or use the API:

| Endpoint | What it does |
|---|---|
| `GET /seats` | all seats: `available` / `held` / `booked` |
| `POST /queue/join`, `GET /queue/status` | waiting room (ticket, position, admitted?) |
| `POST /hold {"seat_id":"A12"}` | hold a seat for 2 minutes (must be admitted) |
| `POST /confirm {"seat_id":"A12"}` | "pay": turns your hold into a booking |
| `POST /release {"seat_id":"A12"}` | give the hold back early |

Identify yourself with an `X-User-Id: <anything>` header (accounts are out of scope).

## The proof: 1,000 users, 500 seats

`SEATRUSH_MODE` switches between the three build stages from the design doc. The load
test starts the server in a mode, unleashes 1,000 users, then asks PostgreSQL what happened.

```bash
scripts/run_loadtest.sh naive    # Week 1: watch it break  -> double-booked seats
scripts/run_loadtest.sh atomic   # Week 2: Redis holds     -> exactly 500, zero duplicates
scripts/run_loadtest.sh full     # Week 3: + rate limit + queue (+ fairness check)
```

Typical results on a laptop-class machine:

| mode | bookings | distinct seats | double-booked |
|---|---|---|---|
| naive  | 475 | 461 | **12** ✗ |
| atomic | 500 | 500 | 0 ✓ |
| full   | 500 | 500 | 0 ✓ (and admission order = arrival order) |

## Tests

```bash
.venv/bin/pytest        # needs PostgreSQL + Redis running; uses its own DB (seatrush_test) and Redis DB 15
```

Covers: hold/confirm/expiry, ownership, one-hold-per-user, 200 simultaneous racers → one winner,
a crowd that never oversells, the DB catching a stale Redis hold, naive mode really double-booking,
queue order + batching, rate limit.

## Configuration (env vars)

`SEATRUSH_MODE` (naive|atomic|full, default full) · `HOLD_TTL_SECONDS` (120) · `RATE_LIMIT_PER_SECOND` (5) ·
`ADMIT_BATCH` (100) · `ADMIT_INTERVAL_SECONDS` (1) · `SEATRUSH_ROWS`/`SEATRUSH_SEATS_PER_ROW` (20×25=500) ·
`DATABASE_URL` · `REDIS_URL` · `SEATRUSH_ADMIN=1` (enables `/admin/*`, used by the load test).

See [docs/DESIGN.md](docs/DESIGN.md) for why each component exists and the trade-offs.
