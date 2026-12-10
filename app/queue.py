"""Virtual waiting room.

Arrivals get a ticket number (first come, first served) and wait in a Redis
sorted set. A background loop admits the oldest N every interval; only admitted
users may call /hold. This protects the booking logic from a stampede and is
fairer than "whoever has the fastest connection wins".
"""
import asyncio
import contextlib

import redis.asyncio as aioredis

from .config import Settings
from . import redis_scripts as lua

WAITING, SEQ, BATCH, LOCK = "queue:waiting", "queue:seq", "queue:batch", "queue:admitter"
ADMITTED = "admitted:"


class WaitingRoom:
    def __init__(self, r: aioredis.Redis, s: Settings):
        self.r, self.s = r, s
        self._join = r.register_script(lua.JOIN)
        self._admit = r.register_script(lua.ADMIT)
        self._task: asyncio.Task | None = None

    async def join(self, user: str) -> dict:
        ticket = await self._join(keys=[WAITING, SEQ, ADMITTED + user], args=[user])
        return await self.status(user, ticket)

    async def status(self, user: str, ticket: int | None = None) -> dict:
        batch = await self.r.get(ADMITTED + user)
        if batch is not None:
            return {"state": "admitted", "batch": int(batch)}
        rank = await self.r.zrank(WAITING, user)
        if rank is None:
            return {"state": "none"}
        if ticket is None:
            ticket = int(await self.r.zscore(WAITING, user))
        return {"state": "waiting", "position": rank + 1, "ticket": ticket}

    async def is_admitted(self, user: str) -> bool:
        return await self.r.exists(ADMITTED + user) == 1

    async def admit_once(self) -> int:
        # Leader lock so that running several API servers doesn't admit
        # batch x servers people per interval.
        ttl_ms = max(int(self.s.admit_interval_seconds * 900), 1)
        if not await self.r.set(LOCK, "1", nx=True, px=ttl_ms):
            return 0
        return int(await self._admit(
            keys=[WAITING, BATCH],
            args=[self.s.admit_batch, self.s.admit_ttl_seconds, ADMITTED],
        ))

    async def _loop(self):
        while True:
            with contextlib.suppress(aioredis.RedisError):
                await self.admit_once()
            await asyncio.sleep(self.s.admit_interval_seconds)

    def start(self):
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
