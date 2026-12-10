import logging

import asyncpg
from pathlib import Path

from .catalog import SEAT_IDS, SHOWS
from .config import Settings

log = logging.getLogger("seatrush")
SCHEMA = (Path(__file__).resolve().parent.parent / "schema.sql").read_text()
UNIQUE_IDX = "bookings_seat_unique"


async def create_pool(s: Settings) -> asyncpg.Pool:
    return await asyncpg.create_pool(s.database_url, min_size=5, max_size=20)


async def _drop_pre_accounts_schema(c: asyncpg.Connection) -> None:
    """The first version of SeatRush had one event and no show_id column."""
    old = await c.fetchval(
        "SELECT to_regclass('public.seats') IS NOT NULL AND NOT EXISTS ("
        " SELECT 1 FROM information_schema.columns WHERE table_name='seats' AND column_name='show_id')"
    )
    if old:
        log.warning("dropping the old single-event seats/bookings tables (pre-accounts version)")
        await c.execute("DROP TABLE IF EXISTS bookings CASCADE; DROP TABLE IF EXISTS seats CASCADE")


async def init_schema(pool: asyncpg.Pool, s: Settings) -> None:
    """Create tables, seed every show's seats, and set the safety net for the mode.

    In atomic/full mode a UNIQUE index on bookings(show_id, seat_id) is a last
    line of defence. In naive mode it is dropped so the double-booking bug is
    visible instead of being hidden by a constraint error.
    """
    async with pool.acquire() as c:
        await c.execute("SELECT pg_advisory_lock(42)")  # several replicas may start at once
        try:
            await _drop_pre_accounts_schema(c)
            await c.execute(SCHEMA)
            await c.executemany(
                "INSERT INTO seats (show_id, id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
                [(show, seat) for show in SHOWS for seat in SEAT_IDS],
            )
            if s.atomic_holds:
                try:
                    await c.execute(
                        f"CREATE UNIQUE INDEX IF NOT EXISTS {UNIQUE_IDX} ON bookings(show_id, seat_id)"
                    )
                except asyncpg.UniqueViolationError:
                    log.warning("bookings already contains double-booked seats (left over from "
                                "naive mode?) - skipping the unique index. POST /admin/reset to clean up.")
            else:
                await c.execute(f"DROP INDEX IF EXISTS {UNIQUE_IDX}")
        finally:
            await c.execute("SELECT pg_advisory_unlock(42)")


async def reset_data(pool: asyncpg.Pool, s: Settings) -> None:
    """Forget all bookings and free every seat. Accounts are kept."""
    async with pool.acquire() as c:
        await c.execute("TRUNCATE bookings RESTART IDENTITY")
        await c.execute("UPDATE seats SET status='available', held_by=NULL")
    await init_schema(pool, s)
