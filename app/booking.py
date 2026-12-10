"""Seat hold / confirm / release for a GROUP of seats (1-10, same row, adjacent).

Two implementations live side by side so the difference is easy to study:

* naive_*  - check-then-act. Looks fine, is a race condition.
* atomic   - Redis claims ALL seats in one indivisible step; PostgreSQL's
             conditional UPDATE is the final judge.
"""
import asyncio
import uuid
from dataclasses import dataclass

import asyncpg
import redis.asyncio as aioredis

from . import redis_scripts as lua
from .catalog import SEAT_IDS, SHOWS, validate_selection, total_price
from .config import Settings


class BookingError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


def seat_key(show_id: str, seat_id: str) -> str:
    return f"seat:{show_id}:{seat_id}"


def hold_value(show_id: str, seats: list[str]) -> str:
    return f"{show_id}|{','.join(seats)}"


@dataclass
class Booking:
    pool: asyncpg.Pool
    redis: aioredis.Redis
    s: Settings

    def __post_init__(self):
        self._hold = self.redis.register_script(lua.HOLD)
        self._release = self.redis.register_script(lua.RELEASE)

    # ----------------------------------------------------------- validation
    @staticmethod
    def _check(show_id: str, seat_ids: list[str]) -> list[str]:
        if show_id not in SHOWS:
            raise BookingError(404, "no such show")
        try:
            return validate_selection(seat_ids)
        except ValueError as e:
            raise BookingError(400, str(e))

    def _keys(self, show_id: str, seats: list[str], user: str) -> list[str]:
        return [f"userhold:{user}", *(seat_key(show_id, x) for x in seats)]

    # ----------------------------------------------------------------- read
    async def availability(self, show_id: str, user: str) -> dict:
        """What is sold, what other people are holding, and what *I* am holding."""
        if show_id not in SHOWS:
            raise BookingError(404, "no such show")
        rows = await self.pool.fetch("SELECT id, status, held_by FROM seats WHERE show_id=$1", show_id)
        booked = [r["id"] for r in rows if r["status"] == "booked"]
        held, mine = [], []
        if self.s.atomic_holds:
            # Holds live only in Redis: overlay them on what the DB says.
            open_ = [r["id"] for r in rows if r["status"] != "booked"]
            owners = await self.redis.mget([seat_key(show_id, x) for x in open_]) if open_ else []
            for sid, owner in zip(open_, owners):
                if owner:
                    (mine if owner == user else held).append(sid)
        else:
            for r in rows:
                if r["status"] == "held":
                    (mine if r["held_by"] == user else held).append(r["id"])
        return {"show_id": show_id, "booked": booked, "held": held, "mine": mine, "capacity": len(SEAT_IDS)}

    async def current_hold(self, user: str) -> dict | None:
        """The hold this user is paying for right now (so a page refresh can resume)."""
        if not self.s.atomic_holds:
            return None
        value = await self.redis.get(f"userhold:{user}")
        if not value:
            return None
        show_id, ids = value.split("|", 1)
        seats = ids.split(",")
        left = await self.redis.ttl(f"userhold:{user}")
        if left <= 0:
            return None
        return {"show_id": show_id, "seat_ids": seats, "expires_in": left, "total": total_price(seats)}

    async def my_orders(self, user: str) -> list[dict]:
        rows = await self.pool.fetch(
            """SELECT order_id, show_id, array_agg(seat_id ORDER BY seat_id) AS seats,
                      sum(price)::int AS total, min(booked_at) AS at
               FROM bookings WHERE user_id=$1 GROUP BY order_id, show_id ORDER BY min(booked_at) DESC""",
            user,
        )
        out = []
        for r in rows:
            info = SHOWS.get(r["show_id"])
            out.append({
                "order_id": r["order_id"], "show_id": r["show_id"], "seats": r["seats"], "total": r["total"],
                "booked_at": r["at"].isoformat(),
                "event": info["event"]["title"] if info else r["show_id"],
                "venue": info["event"]["venue"] if info else "",
                "date": info["event"]["date"] if info else "",
                "time": info["show"]["time"] if info else "",
            })
        return out

    # ----------------------------------------------------------------- hold
    async def hold(self, show_id: str, seat_ids: list[str], user: str) -> dict:
        seats = self._check(show_id, seat_ids)
        if self.s.atomic_holds:
            await self._hold_atomic(show_id, seats, user)
        else:
            await self._hold_naive(show_id, seats, user)
        return {"show_id": show_id, "seat_ids": seats, "expires_in": self.s.hold_ttl_seconds,
                "total": total_price(seats)}

    async def _hold_atomic(self, show_id: str, seats: list[str], user: str) -> None:
        keys, value = self._keys(show_id, seats, user), hold_value(show_id, seats)
        result = await self._hold(keys=keys, args=[user, self.s.hold_ttl_seconds, value])
        if result == "ALREADY_HOLDING":
            raise BookingError(409, "you already have seats on hold - pay for them or cancel first")
        if result == "TAKEN":
            raise BookingError(409, "one or more of those seats was just taken - please pick again")
        # A seat that was booked (and its key deleted) a moment ago is still
        # claimable in Redis. Re-check the source of truth and back out.
        sold = await self.pool.fetchval(
            "SELECT count(*) FROM seats WHERE show_id=$1 AND id=ANY($2::text[]) AND status='booked'",
            show_id, seats,
        )
        if sold:
            await self._release(keys=keys, args=[user, value])
            raise BookingError(409, "one or more of those seats was just taken - please pick again")

    async def _hold_naive(self, show_id: str, seats: list[str], user: str) -> None:
        # BUG ON PURPOSE: the check and the write are separate steps. Two users
        # can both see 'available' before either writes.
        rows = await self.pool.fetch(
            "SELECT status FROM seats WHERE show_id=$1 AND id=ANY($2::text[])", show_id, seats)
        if any(r["status"] != "available" for r in rows):
            raise BookingError(409, "one or more of those seats was just taken - please pick again")
        await asyncio.sleep(self.s.naive_delay_ms / 1000)
        await self.pool.execute(
            "UPDATE seats SET status='held', held_by=$3 WHERE show_id=$1 AND id=ANY($2::text[])",
            show_id, seats, user)

    # -------------------------------------------------------------- confirm
    async def confirm(self, show_id: str, seat_ids: list[str], user: str) -> dict:
        seats = self._check(show_id, seat_ids)
        if self.s.atomic_holds:
            order_id = await self._confirm_atomic(show_id, seats, user)
        else:
            order_id = await self._confirm_naive(show_id, seats, user)
        return {"order_id": order_id, "show_id": show_id, "seat_ids": seats, "total": total_price(seats)}

    async def _insert_order(self, c: asyncpg.Connection, show_id: str, seats: list[str], user: str) -> str:
        from .catalog import SEATS
        order_id = uuid.uuid4().hex[:10].upper()
        await c.executemany(
            "INSERT INTO bookings (order_id, show_id, seat_id, user_id, price) VALUES ($1,$2,$3,$4,$5)",
            [(order_id, show_id, x, user, SEATS[x].price) for x in seats],
        )
        return order_id

    async def _confirm_atomic(self, show_id: str, seats: list[str], user: str) -> str:
        keys = self._keys(show_id, seats, user)
        owners = await self.redis.mget(keys[1:])
        if any(o != user for o in owners):
            raise BookingError(410, "your hold has expired - please pick your seats again")
        # Final judge. If another user somehow got here first (e.g. our hold
        # expired mid-request and someone else claimed + confirmed), fewer rows
        # than seats are updated, the transaction rolls back and we lose - the
        # seats are never sold twice.
        try:
            async with self.pool.acquire() as c, c.transaction():
                rows = await c.fetch(
                    "UPDATE seats SET status='booked' WHERE show_id=$1 AND id=ANY($2::text[]) "
                    "AND status='available' RETURNING id", show_id, seats)
                if len(rows) != len(seats):
                    raise BookingError(409, "some of those seats were already sold")
                order_id = await self._insert_order(c, show_id, seats, user)
        except asyncpg.UniqueViolationError:  # backstop index
            raise BookingError(409, "some of those seats were already sold")
        await self._release(keys=keys, args=[user, hold_value(show_id, seats)])
        return order_id

    async def _confirm_naive(self, show_id: str, seats: list[str], user: str) -> str:
        # BUG ON PURPOSE: no ownership check, no conditional update.
        await asyncio.sleep(self.s.naive_delay_ms / 1000)
        async with self.pool.acquire() as c, c.transaction():
            await c.execute("UPDATE seats SET status='booked' WHERE show_id=$1 AND id=ANY($2::text[])",
                            show_id, seats)
            return await self._insert_order(c, show_id, seats, user)

    # -------------------------------------------------------------- release
    async def release(self, show_id: str, seat_ids: list[str], user: str) -> None:
        seats = self._check(show_id, seat_ids)
        if self.s.atomic_holds:
            n = await self._release(keys=self._keys(show_id, seats, user), args=[user, hold_value(show_id, seats)])
            if not n:
                raise BookingError(410, "you have no active hold on those seats")
        else:
            await self.pool.execute(
                "UPDATE seats SET status='available', held_by=NULL "
                "WHERE show_id=$1 AND id=ANY($2::text[]) AND status='held' AND held_by=$3", show_id, seats, user)
