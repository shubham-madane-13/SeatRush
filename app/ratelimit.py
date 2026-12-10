"""Fixed-window rate limiter: one Redis counter per (caller, second)."""
import time

import redis.asyncio as aioredis


async def allow(r: aioredis.Redis, caller: str, limit: int) -> bool:
    key = f"rl:{caller}:{int(time.time())}"
    async with r.pipeline(transaction=True) as p:  # INCR + EXPIRE as one unit
        p.incr(key)
        p.expire(key, 2)
        count, _ = await p.execute()
    return count <= limit
