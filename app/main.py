import contextlib
from pathlib import Path

import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from . import db, ratelimit
from .booking import Booking, BookingError
from .config import get_settings
from .queue import WaitingRoom

STATIC = Path(__file__).parent / "static"


class SeatReq(BaseModel):
    seat_id: str


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    app.state.s = s
    app.state.pool = await db.create_pool(s)
    app.state.redis = aioredis.from_url(s.redis_url, decode_responses=True)
    await db.init_schema(app.state.pool, s)
    app.state.booking = Booking(app.state.pool, app.state.redis, s)
    app.state.room = WaitingRoom(app.state.redis, s)
    if s.queue_enabled:
        app.state.room.start()
    yield
    await app.state.room.stop()
    await app.state.redis.aclose()
    await app.state.pool.close()


app = FastAPI(title="SeatRush", lifespan=lifespan)


# --- identity ("user accounts beyond a simple ID" are out of scope) ----------
def user_id(x_user_id: str | None = Header(default=None)) -> str:
    if not x_user_id or len(x_user_id) > 64:
        raise HTTPException(400, "X-User-Id header required (any string up to 64 chars)")
    return x_user_id


# --- 1st line of defence: rate limiter --------------------------------------
@app.middleware("http")
async def rate_limit(request: Request, call_next):
    s = request.app.state.s
    if s.rate_limit_enabled and not request.url.path.startswith(("/health", "/admin", "/static")) \
            and request.url.path != "/":
        caller = request.headers.get("x-user-id") or (request.client.host if request.client else "?")
        if not await ratelimit.allow(request.app.state.redis, caller, s.rate_limit_per_second):
            return JSONResponse({"detail": "rate limited"}, status_code=429, headers={"Retry-After": "1"})
    return await call_next(request)


@app.exception_handler(BookingError)
async def booking_error(_: Request, e: BookingError):
    return JSONResponse({"detail": e.detail}, status_code=e.status)


# --- 2nd line of defence: waiting room --------------------------------------
async def admitted(request: Request, user: str = Depends(user_id)) -> str:
    if request.app.state.s.queue_enabled and not await request.app.state.room.is_admitted(user):
        raise HTTPException(403, "not admitted yet - join the queue via POST /queue/join")
    return user


# ------------------------------------------------------------------ endpoints
@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/config")
def config(request: Request):
    s = request.app.state.s
    return {"mode": s.mode, "hold_ttl_seconds": s.hold_ttl_seconds, "queue_enabled": s.queue_enabled,
            "rate_limit_per_second": s.rate_limit_per_second if s.rate_limit_enabled else None}


@app.get("/seats")
async def seats(request: Request):
    items = await request.app.state.booking.list_seats()
    counts = {k: sum(1 for x in items if x["status"] == k) for k in ("available", "held", "booked")}
    return {"seats": items, "counts": counts}


@app.post("/queue/join")
async def queue_join(request: Request, user: str = Depends(user_id)):
    if not request.app.state.s.queue_enabled:
        return {"state": "admitted", "batch": 0}
    return await request.app.state.room.join(user)


@app.get("/queue/status")
async def queue_status(request: Request, user: str = Depends(user_id)):
    if not request.app.state.s.queue_enabled:
        return {"state": "admitted", "batch": 0}
    return await request.app.state.room.status(user)


@app.post("/hold")
async def hold(req: SeatReq, request: Request, user: str = Depends(admitted)):
    ttl = await request.app.state.booking.hold(req.seat_id, user)
    return {"seat_id": req.seat_id, "expires_in": ttl}


@app.post("/confirm")
async def confirm(req: SeatReq, request: Request, user: str = Depends(user_id)):
    booking_id = await request.app.state.booking.confirm(req.seat_id, user)
    return {"booking_id": booking_id, "seat_id": req.seat_id}


@app.post("/release")
async def release(req: SeatReq, request: Request, user: str = Depends(user_id)):
    await request.app.state.booking.release(req.seat_id, user)
    return {"released": req.seat_id}


# ------------------------------------------------------- admin / test helpers
def _admin(request: Request):
    if not request.app.state.s.admin_enabled:
        raise HTTPException(404)


@app.get("/admin/stats")
async def stats(request: Request):
    """Ground truth straight from PostgreSQL - used by the load test."""
    _admin(request)
    pool = request.app.state.pool
    dupes = await pool.fetch(
        "SELECT seat_id, count(*) AS n FROM bookings GROUP BY seat_id HAVING count(*) > 1 ORDER BY seat_id"
    )
    return {
        "total_seats": await pool.fetchval("SELECT count(*) FROM seats"),
        "bookings": await pool.fetchval("SELECT count(*) FROM bookings"),
        "distinct_seats_booked": await pool.fetchval("SELECT count(DISTINCT seat_id) FROM bookings"),
        "double_booked": [{"seat_id": r["seat_id"], "times": r["n"]} for r in dupes],
    }


@app.post("/admin/reset")
async def reset(request: Request):
    _admin(request)
    r = request.app.state.redis
    await db.reset_data(request.app.state.pool, request.app.state.s)
    async for key in r.scan_iter(match="*"):
        await r.delete(key)
    return {"reset": True}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
