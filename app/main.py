import contextlib
import hashlib
from pathlib import Path

import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, mailer, ratelimit
from .auth import Auth, AuthError
from .booking import Booking, BookingError
from .catalog import EVENTS, HALL, MAX_SEATS_PER_ORDER, SEAT_IDS, SHOWS
from .config import get_settings
from .queue import WaitingRoom

STATIC = Path(__file__).parent / "static"
COOKIE = "seatrush_session"


# ------------------------------------------------------------------ models
class SignupReq(BaseModel):
    first_name: str = Field(max_length=100)
    last_name: str = Field(max_length=100)
    email: str = Field(max_length=300)


class EmailReq(BaseModel):
    email: str = Field(max_length=300)


class OtpReq(BaseModel):
    email: str = Field(max_length=300)
    otp: str = Field(max_length=20)


class SetPasswordReq(BaseModel):
    token: str = Field(max_length=200)
    password: str = Field(max_length=500)
    confirm_password: str = Field(max_length=500)


class LoginReq(BaseModel):
    email: str = Field(max_length=300)
    password: str = Field(max_length=500)


class SeatsReq(BaseModel):
    show_id: str = Field(max_length=100)
    seat_ids: list[str] = Field(max_length=50)


# --------------------------------------------------------------- lifecycle
@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    app.state.s = s
    app.state.pool = await db.create_pool(s)
    app.state.redis = aioredis.from_url(s.redis_url, decode_responses=True)
    await db.init_schema(app.state.pool, s)
    app.state.booking = Booking(app.state.pool, app.state.redis, s)
    app.state.auth = Auth(app.state.pool, app.state.redis, s)
    app.state.room = WaitingRoom(app.state.redis, s)
    if s.queue_enabled:
        app.state.room.start()
    yield
    await app.state.room.stop()
    await app.state.redis.aclose()
    await app.state.pool.close()


app = FastAPI(title="SeatRush", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def session_token(request: Request) -> str | None:
    """Bearer header (scripts, load test) or the HttpOnly cookie (the web page)."""
    h = request.headers.get("authorization", "")
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return request.cookies.get(COOKIE)


# --- 1st line of defence: rate limiter --------------------------------------
@app.middleware("http")
async def rate_limit(request: Request, call_next):
    s, path = request.app.state.s, request.url.path
    if s.rate_limit_enabled and not path.startswith(("/health", "/admin", "/static")) and path != "/":
        tok = session_token(request)
        caller = ("t:" + hashlib.sha1(tok.encode()).hexdigest()[:16]) if tok else \
                 ("ip:" + (request.client.host if request.client else "?"))
        if not await ratelimit.allow(request.app.state.redis, caller, s.rate_limit_per_second):
            return JSONResponse({"detail": "rate limited"}, status_code=429, headers={"Retry-After": "1"})
    return await call_next(request)


@app.exception_handler(BookingError)
async def booking_error(_: Request, e: BookingError):
    return JSONResponse({"detail": e.detail}, status_code=e.status)


@app.exception_handler(AuthError)
async def auth_error(_: Request, e: AuthError):
    return JSONResponse({"detail": e.detail}, status_code=e.status)


# ------------------------------------------------------------ dependencies
async def current_user(request: Request) -> dict:
    user = await request.app.state.auth.user_for(session_token(request))
    if not user:
        raise HTTPException(401, "please log in")
    return user


async def admitted(request: Request, user: dict = Depends(current_user)) -> dict:
    # 2nd line of defence: waiting room
    if request.app.state.s.queue_enabled and not await request.app.state.room.is_admitted(user["id"]):
        raise HTTPException(403, "not admitted yet - join the queue via POST /queue/join")
    return user


def _set_cookie(request: Request, response: Response, token: str):
    s = request.app.state.s
    response.set_cookie(COOKIE, token, max_age=s.session_ttl_seconds, httponly=True, samesite="lax",
                        secure=s.cookie_secure, path="/")


# ----------------------------------------------------------------- public
@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/config")
def config(request: Request):
    s = request.app.state.s
    return {"mode": s.mode, "hold_ttl_seconds": s.hold_ttl_seconds, "queue_enabled": s.queue_enabled,
            "rate_limit_per_second": s.rate_limit_per_second if s.rate_limit_enabled else None,
            "max_seats": MAX_SEATS_PER_ORDER, "mail_mode": mailer.mode(s),
            "otp_resend_cooldown_seconds": s.otp_resend_cooldown_seconds}


@app.get("/events")
def events():
    return {"events": EVENTS}


@app.get("/hall")
def hall():
    return {"tiers": HALL, "capacity": len(SEAT_IDS)}


# --------------------------------------------------------------------- auth
def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@app.post("/auth/signup")
async def signup(req: SignupReq, request: Request):
    return await request.app.state.auth.start_signup(req.first_name, req.last_name, req.email, client_ip(request))


@app.post("/auth/resend-otp")
async def resend_otp(req: EmailReq, request: Request):
    return await request.app.state.auth.resend(req.email, client_ip(request))


@app.post("/auth/verify-otp")
async def verify_otp(req: OtpReq, request: Request):
    return await request.app.state.auth.verify_otp(req.email, req.otp)


@app.post("/auth/set-password")
async def set_password(req: SetPasswordReq, request: Request, response: Response):
    out = await request.app.state.auth.set_password(req.token, req.password, req.confirm_password)
    _set_cookie(request, response, out["session"])
    return {"user": out["user"]}


# --- log in with an emailed code (no password needed)
# Both "request" endpoints answer the same whether or not the email has an account.
@app.post("/auth/login-code/request")
async def login_code_request(req: EmailReq, request: Request):
    return await request.app.state.auth.request_login_code(req.email, client_ip(request))


@app.post("/auth/login-code/verify")
async def login_code_verify(req: OtpReq, request: Request, response: Response):
    out = await request.app.state.auth.verify_login_code(req.email, req.otp)
    _set_cookie(request, response, out["session"])
    return {"user": out["user"]}


# --- forgot password
@app.post("/auth/forgot-password")
async def forgot_password(req: EmailReq, request: Request):
    return await request.app.state.auth.request_reset(req.email, client_ip(request))


@app.post("/auth/reset/verify")
async def reset_verify(req: OtpReq, request: Request):
    return await request.app.state.auth.verify_reset(req.email, req.otp)


@app.post("/auth/reset-password")
async def reset_password(req: SetPasswordReq, request: Request):
    return await request.app.state.auth.reset_password(req.token, req.password, req.confirm_password)


@app.post("/auth/login")
async def login(req: LoginReq, request: Request, response: Response):
    out = await request.app.state.auth.login(req.email, req.password)
    _set_cookie(request, response, out["session"])
    return {"user": out["user"]}


@app.post("/auth/logout")
async def logout(request: Request, response: Response):
    await request.app.state.auth.logout(session_token(request))
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.get("/auth/me")
async def me(user: dict = Depends(current_user)):
    return {"user": user}


# -------------------------------------------------------------- waiting room
@app.post("/queue/join")
async def queue_join(request: Request, user: dict = Depends(current_user)):
    if not request.app.state.s.queue_enabled:
        return {"state": "admitted", "batch": 0}
    return await request.app.state.room.join(user["id"])


@app.get("/queue/status")
async def queue_status(request: Request, user: dict = Depends(current_user)):
    if not request.app.state.s.queue_enabled:
        return {"state": "admitted", "batch": 0}
    return await request.app.state.room.status(user["id"])


# ------------------------------------------------------------------ booking
@app.get("/shows/{show_id}/availability")
async def availability(show_id: str, request: Request, user: dict = Depends(current_user)):
    return await request.app.state.booking.availability(show_id, user["id"])


@app.get("/hold/current")
async def current_hold(request: Request, user: dict = Depends(current_user)):
    return {"hold": await request.app.state.booking.current_hold(user["id"])}


@app.post("/hold")
async def hold(req: SeatsReq, request: Request, user: dict = Depends(admitted)):
    return await request.app.state.booking.hold(req.show_id, req.seat_ids, user["id"])


@app.post("/confirm")
async def confirm(req: SeatsReq, request: Request, user: dict = Depends(current_user)):
    return await request.app.state.booking.confirm(req.show_id, req.seat_ids, user["id"])


@app.post("/release")
async def release(req: SeatsReq, request: Request, user: dict = Depends(current_user)):
    await request.app.state.booking.release(req.show_id, req.seat_ids, user["id"])
    return {"released": req.seat_ids}


@app.get("/bookings/mine")
async def my_bookings(request: Request, user: dict = Depends(current_user)):
    return {"orders": await request.app.state.booking.my_orders(user["id"])}


# ------------------------------------------------------- admin / test helpers
def _admin(request: Request):
    if not request.app.state.s.admin_enabled:
        raise HTTPException(404)


@app.get("/admin/stats")
async def stats(request: Request, show_id: str | None = None):
    """Ground truth straight from PostgreSQL - used by the load test."""
    _admin(request)
    pool = request.app.state.pool
    flt, args = ("WHERE show_id=$1", [show_id]) if show_id else ("", [])
    dupes = await pool.fetch(
        f"SELECT show_id, seat_id, count(*) AS n FROM bookings {flt} GROUP BY show_id, seat_id "
        "HAVING count(*) > 1 ORDER BY show_id, seat_id", *args)
    return {
        "capacity": len(SEAT_IDS),
        "bookings": await pool.fetchval(f"SELECT count(*) FROM bookings {flt}", *args),
        "distinct_seats_booked": await pool.fetchval(
            f"SELECT count(*) FROM (SELECT DISTINCT show_id, seat_id FROM bookings {flt}) x", *args),
        "double_booked": [{"show_id": r["show_id"], "seat_id": r["seat_id"], "times": r["n"]} for r in dupes],
    }


class SessionsReq(BaseModel):
    count: int = Field(ge=1, le=5000)


@app.post("/admin/sessions")
async def admin_sessions(req: SessionsReq, request: Request):
    """Create `count` throw-away users and return a session token for each (load tests)."""
    _admin(request)
    pool, r = request.app.state.pool, request.app.state.redis
    await pool.execute(
        "INSERT INTO users (email, first_name, last_name, password_hash) "
        "SELECT 'lt'||g||'@loadtest.local', 'Load', 'Tester', '!' FROM generate_series(1, $1) g "
        "ON CONFLICT DO NOTHING", req.count)
    rows = await pool.fetch(
        "SELECT id, email, first_name, last_name FROM users WHERE email LIKE 'lt%@loadtest.local' "
        "ORDER BY id LIMIT $1", req.count)
    tokens = []
    async with r.pipeline(transaction=False) as p:
        import json, secrets
        for u in rows:
            t = secrets.token_urlsafe(24)
            tokens.append(t)
            p.set(f"session:{t}", json.dumps({"id": str(u["id"]), "email": u["email"],
                  "first_name": u["first_name"], "last_name": u["last_name"]}), ex=3600)
        await p.execute()
    return {"tokens": tokens}


@app.post("/admin/reset")
async def reset(request: Request):
    """Free every seat and clear holds/queue/rate-limit state. Accounts and sessions are kept."""
    _admin(request)
    r = request.app.state.redis
    await db.reset_data(request.app.state.pool, request.app.state.s)
    for pattern in ("seat:*", "userhold:*", "queue:*", "admitted:*", "rl:*"):
        async for key in r.scan_iter(match=pattern):
            await r.delete(key)
    return {"reset": True}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
