"""Seat hold / confirm / release.

Two implementations live side by side so the difference is easy to study:

* naive_*  - check-then-act. Looks fine, is a race condition.
* atomic   - Redis SET NX claims the seat; PostgreSQL's conditional UPDATE is
             the final judge.
"""
import asyncio
from dataclasses import dataclass

import asyncpg
import redis.asyncio as aioredis

from .config import Settings
from . import redis_scripts as lua


class BookingError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


@dataclass
class Booking:
    pool: asyncpg.Pool
    redis: aioredis.Redis
    s: Settings

    def __post_init__(self):
        self._hold = self.redis.register_script(lua.HOLD)
        self._release = self.redis.register_script(lua.RELEASE)

    # ------------------------------------------------------------------ read
    async def list_seats(self) -> list[dict]:
        rows = await self.pool.fetch("SELECT id, status FROM seats ORDER BY left(id,1), substr(id,2)::int")
        seats = [{"id": r["id"], "status": r["status"]} for r in rows]
        if not self.s.atomic_holds:
            return seats
        # Holds live only in Redis: overlay them on top of what the DB says.
        open_ = [x for x in seats if x["status"] != "booked"]
        if open_:
            owners = await self.redis.mget([f"seat:{x['id']}" for x in open_])
            for x, owner in zip(open_, owners):
                x["status"] = "held" if owner else "available"
        return seats

    async def seat_exists(self, seat_id: str) -> bool:
        return await self.pool.fetchval("SELECT 1 FROM seats WHERE id=$1", seat_id) is not None

    # ------------------------------------------------------------------ hold
    async def hold(self, seat_id: str, user: str) -> int:
        """Returns the number of seconds the hold lasts."""
        if not await self.seat_exists(seat_id):
            raise BookingError(404, "no such seat")
        if self.s.atomic_holds:
            await self._hold_atomic(seat_id, user)
        else:
            await self._hold_naive(seat_id)
        return self.s.hold_ttl_seconds

    async def _hold_atomic(self, seat_id: str, user: str) -> None:
        result = await self._hold(
            keys=[f"seat:{seat_id}", f"userhold:{user}"],
            args=[user, self.s.hold_ttl_seconds, seat_id],
        )
        if result == "ALREADY_HOLDING":
            raise BookingError(409, "you already hold a seat - confirm or release it first")
        if result == "TAKEN":
            raise BookingError(409, "seat taken")
        # A seat that was booked (and its key deleted) a moment ago is still
        # claimable in Redis. Re-check the source of truth and back out.
        booked = await self.pool.fetchval("SELECT status='booked' FROM seats WHERE id=$1", seat_id)
        if booked:
            await self._release(keys=[f"seat:{seat_id}", f"userhold:{user}"], args=[user, seat_id])
            raise BookingError(409, "seat taken")

    async def _hold_naive(self, seat_id: str) -> None:
        # BUG ON PURPOSE: the check and the write are separate steps. Two users
        # can both see 'available' before either writes.
        status = await self.pool.fetchval("SELECT status FROM seats WHERE id=$1", seat_id)
        if status != "available":
            raise BookingError(409, "seat taken")
        await asyncio.sleep(self.s.naive_delay_ms / 1000)
        await self.pool.execute("UPDATE seats SET status='held' WHERE id=$1", seat_id)

    # --------------------------------------------------------------- confirm
    async def confirm(self, seat_id: str, user: str) -> int:
        """Returns the booking id."""
        if not await self.seat_exists(seat_id):
            raise BookingError(404, "no such seat")
        if self.s.atomic_holds:
            return await self._confirm_atomic(seat_id, user)
        return await self._confirm_naive(seat_id, user)

    async def _confirm_atomic(self, seat_id: str, user: str) -> int:
        if await self.redis.get(f"seat:{seat_id}") != user:
            raise BookingError(410, "no active hold on this seat (it may have expired)")
        # Final judge. If another user somehow got here first (e.g. our hold
        # expired mid-request and someone else claimed + confirmed), 0 rows
        # are updated and we lose - the seat is never sold twice.
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "UPDATE seats SET status='booked' WHERE id=$1 AND status='available' RETURNING id",
                seat_id,
            )
            if row is None:
                raise BookingError(409, "seat already sold")
            try:
                booking_id = await c.fetchval(
                    "INSERT INTO bookings (seat_id, user_id) VALUES ($1,$2) RETURNING id",
                    seat_id, user,
                )
            except asyncpg.UniqueViolationError:  # backstop index
                raise BookingError(409, "seat already sold")
        await self._release(keys=[f"seat:{seat_id}", f"userhold:{user}"], args=[user, seat_id])
        return booking_id

    async def _confirm_naive(self, seat_id: str, user: str) -> int:
        # BUG ON PURPOSE: no ownership check, no conditional update.
        await asyncio.sleep(self.s.naive_delay_ms / 1000)
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("UPDATE seats SET status='booked' WHERE id=$1", seat_id)
            return await c.fetchval(
                "INSERT INTO bookings (seat_id, user_id) VALUES ($1,$2) RETURNING id", seat_id, user
            )

    # --------------------------------------------------------------- release
    async def release(self, seat_id: str, user: str) -> None:
        if self.s.atomic_holds:
            if not await self._release(keys=[f"seat:{seat_id}", f"userhold:{user}"], args=[user, seat_id]):
                raise BookingError(410, "no active hold on this seat")
        else:
            await self.pool.execute("UPDATE seats SET status='available' WHERE id=$1 AND status='held'", seat_id)

    async def hold_ttl_left(self, seat_id: str, user: str) -> int | None:
        if await self.redis.get(f"seat:{seat_id}") != user:
            return None
        return max(await self.redis.ttl(f"seat:{seat_id}"), 0)
