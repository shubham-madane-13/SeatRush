import logging

import asyncpg
from pathlib import Path

from .config import Settings

log = logging.getLogger("seatrush")
SCHEMA = (Path(__file__).resolve().parent.parent / "schema.sql").read_text()
UNIQUE_IDX = "bookings_seat_unique"


def seat_ids(s: Settings) -> list[str]:
    return [f"{chr(65 + r)}{n}" for r in range(s.rows) for n in range(1, s.seats_per_row + 1)]


async def create_pool(s: Settings) -> asyncpg.Pool:
    return await asyncpg.create_pool(s.database_url, min_size=5, max_size=20)


async def init_schema(pool: asyncpg.Pool, s: Settings) -> None:
    """Create tables, seed seats, and set the safety net that matches the mode.

    In atomic/full mode a UNIQUE index on bookings.seat_id is a last line of
    defence (belt and braces). In naive mode it is dropped so the double-booking
    bug is visible instead of being hidden by a constraint error.
    """
    async with pool.acquire() as c:
        await c.execute("SELECT pg_advisory_lock(42)")  # several replicas may start at once
        try:
            await c.execute(SCHEMA)
            await c.executemany(
                "INSERT INTO seats (id) VALUES ($1) ON CONFLICT DO NOTHING",
                [(i,) for i in seat_ids(s)],
            )
            if s.atomic_holds:
                try:
                    await c.execute(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS {UNIQUE_IDX} ON bookings(seat_id)"
                    )
                except asyncpg.UniqueViolationError:
                    log.warning("bookings already contains double-booked seats (left over from "
                                "naive mode?) - skipping the unique index. POST /admin/reset to clean up.")
            else:
                await c.execute(f"DROP INDEX IF EXISTS {UNIQUE_IDX}")
        finally:
            await c.execute("SELECT pg_advisory_unlock(42)")


async def reset_data(pool: asyncpg.Pool, s: Settings) -> None:
    async with pool.acquire() as c:
        await c.execute("TRUNCATE bookings RESTART IDENTITY")
        await c.execute("DELETE FROM seats WHERE id <> ALL($1::text[])", seat_ids(s))  # layout may have changed
        await c.execute("UPDATE seats SET status='available', held_by=NULL")
    await init_schema(pool, s)
