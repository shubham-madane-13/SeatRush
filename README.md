# SeatRush

A fair ticket-booking web app: accounts with email OTP, 3 events, a cinema-style seat map
(pick up to 10 seats side by side), 2-minute seat holds, a waiting room and rate limiting.
Built to learn (and *prove*) the core system-design ideas: atomic claiming, hold-with-timeout,
rate limiting and a virtual waiting room.

```
Users → Rate limiter → Waiting queue → API server ─┬─ Redis      (sessions, OTPs, seat holds, queue)
                                                   └─ PostgreSQL (users, bookings = source of truth)
```

## What a user sees

1. **Log in** - or **Create account**: first name, last name, email → a random **6-digit OTP is emailed** →
   enter it → **set a password** (typed twice) → you're logged in.
2. **Home** - 3 hard-coded events (a movie, a concert, a comedy show).
3. **Pick a show time and seats** - same layout as a cinema seat map: price tiers, rows, aisles, wheelchair spaces.
   Select **up to 10 seats, side by side in one row** (not across an aisle).
4. **Book tickets** → seats are held for **2 minutes** → **Pay** (demo payment) → ticket + *My bookings*.

## Run it

You need Python 3.11+, PostgreSQL and Redis (Docker is the easiest way to get the last two).

**Windows (PowerShell) or any OS with Docker:**
```powershell
docker compose up -d                                   # PostgreSQL + Redis
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt     # macOS/Linux: .venv/bin/python
.venv\Scripts\python -m uvicorn app.main:app --port 8000
```
**Linux without Docker:** `scripts/services.sh start` starts a local PostgreSQL + Redis instead.

Open <http://localhost:8000>.

### Email / OTP
With no mail server configured (the default) the OTP email is **printed in the terminal running the server** -
look for `=== EMAIL (console mode) ... your SeatRush OTP is 123456 ===`. To send real emails set SMTP variables, e.g. Gmail
(needs 2-step verification + an [app password](https://myaccount.google.com/apppasswords)):
```powershell
$env:SMTP_HOST="smtp.gmail.com"; $env:SMTP_PORT="587"
$env:SMTP_USER="you@gmail.com";  $env:SMTP_PASSWORD="your-app-password"
$env:SMTP_FROM="SeatRush <you@gmail.com>"
$env:SEATRUSH_SECRET="any-long-random-string"
```
Never commit these; keep them in your shell or a private `.env`.

## The proof: 1,000 users, 243 seats

`SEATRUSH_MODE` switches between three build stages. The load test creates 1,000 logged-in users,
starts them fighting over one show, then asks PostgreSQL what happened.

```bash
scripts/run_loadtest.sh naive    # watch it break  -> double-booked seats
scripts/run_loadtest.sh atomic   # Redis holds     -> exactly 243, zero duplicates
scripts/run_loadtest.sh full     # + rate limit + queue (+ fairness check)
scripts/run_loadtest.sh full --group-max 4    # users buy groups of 1-4 adjacent seats
```

| mode | seats booked | distinct seats | double-booked |
|---|---|---|---|
| naive  | 236 | 224 | **12** ✗ |
| atomic | 243 | 243 | 0 ✓ |
| full   | 243 | 243 | 0 ✓ (and admission order = arrival order) |

## Tests

```bash
.venv/bin/pytest     # needs PostgreSQL + Redis; uses its own DB (seatrush_test) and Redis DB 15
```
32 tests: sign-up/OTP/password/login rules and lockouts, seat-selection rules, all-or-nothing group holds,
expiry, ownership, racing users, the database catching a stale Redis hold, naive mode double-booking, queue order, rate limit.

## API (JSON)

| Endpoint | |
|---|---|
| `POST /auth/signup` `/auth/verify-otp` `/auth/resend-otp` `/auth/set-password` | the 3-step sign-up |
| `POST /auth/login` `/auth/logout`, `GET /auth/me` | session (HttpOnly cookie, or `Authorization: Bearer`) |
| `GET /events`, `GET /hall` | catalogue and seat layout (public) |
| `GET /shows/{show_id}/availability` | sold / held by others / held by me |
| `POST /queue/join`, `GET /queue/status` | waiting room |
| `POST /hold {show_id, seat_ids}` | hold 1-10 adjacent seats for 2 minutes (all-or-nothing) |
| `POST /confirm`, `POST /release` | pay for / give back the held seats |
| `GET /hold/current`, `GET /bookings/mine` | resume a payment / order history |

## Configuration (env vars)

`SEATRUSH_MODE` (naive|atomic|full, default full) · `HOLD_TTL_SECONDS` (120) · `RATE_LIMIT_PER_SECOND` (5) ·
`ADMIT_BATCH` (100) · `ADMIT_INTERVAL_SECONDS` (1) · `DATABASE_URL` · `REDIS_URL` ·
`SEATRUSH_SECRET` · `SMTP_HOST/PORT/USER/PASSWORD/FROM` · `SEATRUSH_COOKIE_SECURE=1` (behind HTTPS) ·
`SEATRUSH_ADMIN=1` (enables `/admin/*`, used by the load test and tests - never in production).

See [docs/DESIGN.md](docs/DESIGN.md) for why each component exists and the trade-offs.
