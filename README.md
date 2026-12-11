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

### Getting OTP codes in your real inbox

By default (no mail server configured) codes are **printed in the terminal running the server**. To get real emails:

1. **Make the settings file.** In the project folder, copy `.env.example` to `.env`
   (`copy .env.example .env` on Windows) and open `.env` in Notepad. It is git-ignored, so your secrets stay on your PC.
2. **Gmail users:** turn on *2-Step Verification* for your Google account, then create an **App password** at
   <https://myaccount.google.com/apppasswords> (a 16-letter code; your normal password will *not* work).
3. Fill in `.env`:
   ```
   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_USER=your.address@gmail.com
   SMTP_PASSWORD=abcdefghijklmnop
   SMTP_FROM=SeatRush <your.address@gmail.com>
   SEATRUSH_SECRET=some-long-random-text
   ```
   Other providers work the same way - any SMTP service (Outlook/Office 365 `smtp.office365.com:587`,
   Brevo, SendGrid, Mailgun, Amazon SES...) just use their SMTP host, user and password.
4. **Test it before starting the site:**
   ```powershell
   .venv\Scripts\python -m app.mailer your.address@gmail.com
   ```
   It sends a sample email and tells you what's wrong if it can't (bad password, blocked port, ...).
5. Restart the server (`Ctrl+C`, then the `uvicorn` command). Codes now arrive by email - check *Spam* the first time.

Gmail allows roughly 500 emails a day, which is plenty here; for a real launch use a transactional email service
and a sending domain you own.

## Email OTP service

One service sends and checks every emailed code, and three features use it:

| Feature | Where | Flow |
|---|---|---|
| **Sign up** | *Create an account* | name + email → code → verify → set password (twice) |
| **Log in with a code** | *Email me a login code* on the login page | email → code → logged in (no password) |
| **Forgot password** | *Forgot password?* on the login page | email → code → new password (twice); logs you out everywhere |

Rules for every code: 6 random digits (CSPRNG) · stored only as a keyed hash · expires in 10 min · works once ·
5 wrong tries kill it · 30 s between sends · max 5 emails per address and 20 per IP per hour · a code for one purpose
cannot be used for another · "login" and "forgot" answer identically for unknown emails (no account probing).
Tunable with `OTP_TTL_SECONDS`, `OTP_MAX_ATTEMPTS`, `OTP_RESEND_COOLDOWN_SECONDS`, `OTP_MAX_SENDS_PER_HOUR`, `OTP_MAX_SENDS_PER_IP_HOUR`.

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
45 tests: sign-up/OTP/password/login rules and lockouts, real SMTP delivery (against a local mail server), login-by-code, password reset, send limits, seat-selection rules, all-or-nothing group holds,
expiry, ownership, racing users, the database catching a stale Redis hold, naive mode double-booking, queue order, rate limit.

## API (JSON)

| Endpoint | |
|---|---|
| `POST /auth/signup` `/auth/verify-otp` `/auth/resend-otp` `/auth/set-password` | the 3-step sign-up |
| `POST /auth/login-code/request` `/auth/login-code/verify` | log in with an emailed code |
| `POST /auth/forgot-password` `/auth/reset/verify` `/auth/reset-password` | reset a forgotten password |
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
`SEATRUSH_SECRET` · `SMTP_HOST/PORT/USER/PASSWORD/FROM/SECURITY` (all can live in `.env`) · `SEATRUSH_COOKIE_SECURE=1` (behind HTTPS) ·
`SEATRUSH_ADMIN=1` (enables `/admin/*`, used by the load test and tests - never in production).

See [docs/DESIGN.md](docs/DESIGN.md) for why each component exists and the trade-offs.
