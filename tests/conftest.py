import os

import pytest

# Small, fast event for tests. Must be set before the app reads settings.
os.environ.update(SEATRUSH_ADMIN="1", SEATRUSH_ROWS="2", SEATRUSH_SEATS_PER_ROW="5",
                  RATE_LIMIT_PER_SECOND="5", ADMIT_BATCH="3", ADMIT_INTERVAL_SECONDS="0.2",
                  HOLD_TTL_SECONDS="2")

# Tests get their own PostgreSQL database + Redis DB so they never touch dev data.
os.environ.setdefault("DATABASE_URL", "postgresql://seatrush:seatrush@localhost:5432/seatrush_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import redis.asyncio as aioredis  # noqa: E402
from asgi_lifespan import LifespanManager  # noqa: E402

from app.config import get_settings  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _services_up() -> bool:
    s = get_settings()
    try:
        try:
            await (await asyncpg.connect(s.database_url)).close()
        except asyncpg.InvalidCatalogNameError:  # first run: create the test database
            admin = await asyncpg.connect(s.database_url.rsplit("/", 1)[0] + "/postgres")
            await admin.execute(f'CREATE DATABASE {s.database_url.rsplit("/", 1)[1]}')
            await admin.close()
        r = aioredis.from_url(s.redis_url)
        await r.ping()
        await r.aclose()
        return True
    except Exception:
        return False


@pytest.fixture
def make_client(monkeypatch):
    """make_client(mode) -> async context manager yielding an httpx client on a fresh app."""
    import contextlib

    @contextlib.asynccontextmanager
    async def _make(mode: str, **env):
        monkeypatch.setenv("SEATRUSH_MODE", mode)
        for k, v in env.items():
            monkeypatch.setenv(k, str(v))
        if not await _services_up():
            pytest.skip("PostgreSQL/Redis not running - start them: scripts/services.sh start")
        from app.main import app
        async with LifespanManager(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                assert (await c.post("/admin/reset")).status_code == 200
                yield c
    return _make


def H(user):
    return {"X-User-Id": user}
