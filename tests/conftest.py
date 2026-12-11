import os

import pytest

# Fast settings. Must be set before the app reads them.
os.environ.update(SEATRUSH_ADMIN="1", RATE_LIMIT_PER_SECOND="5", ADMIT_BATCH="3",
                  ADMIT_INTERVAL_SECONDS="0.2", HOLD_TTL_SECONDS="2", SMTP_HOST="")
# Tests get their own PostgreSQL database + Redis DB so they never touch dev data.
os.environ.setdefault("DATABASE_URL", "postgresql://seatrush:seatrush@localhost:5432/seatrush_test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import redis.asyncio as aioredis  # noqa: E402
from asgi_lifespan import LifespanManager  # noqa: E402

from app.config import get_settings  # noqa: E402

SHOW = "galaxy-rush-1"
SHOW2 = "galaxy-rush-2"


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
        await r.flushdb()  # the test Redis DB is ours alone
        await r.aclose()
        return True
    except Exception:
        return False


@pytest.fixture
def make_client(monkeypatch):
    """make_client(mode, **env) -> async context manager yielding an httpx client on a fresh app."""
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
                await app.state.pool.execute("TRUNCATE users RESTART IDENTITY")  # each test starts with no accounts
                yield c
    return _make


async def make_users(c, n: int) -> list[dict]:
    """n logged-in users as ready-to-use Authorization headers."""
    tokens = (await c.post("/admin/sessions", json={"count": n})).json()["tokens"]
    return [{"Authorization": f"Bearer {t}"} for t in tokens]


async def hold(c, user, seats, show=SHOW):
    return await c.post("/hold", json={"show_id": show, "seat_ids": seats}, headers=user)


async def confirm(c, user, seats, show=SHOW):
    return await c.post("/confirm", json={"show_id": show, "seat_ids": seats}, headers=user)


async def release(c, user, seats, show=SHOW):
    return await c.post("/release", json={"show_id": show, "seat_ids": seats}, headers=user)


@pytest.fixture
def smtp_server():
    """A real SMTP server on localhost that records every message it is given."""
    from aiosmtpd.controller import Controller

    class Collect:
        def __init__(self):
            self.messages = []

        async def handle_DATA(self, server, session, envelope):
            import email
            from email import policy
            self.messages.append(email.message_from_bytes(envelope.content, policy=policy.default))
            return "250 OK"

    import socket
    with socket.socket() as sock:  # ask the OS for a free port
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    handler = Collect()
    ctrl = Controller(handler, hostname="127.0.0.1", port=port)
    ctrl.start()
    handler.env = {"SMTP_HOST": "127.0.0.1", "SMTP_PORT": port,
                   "SMTP_SECURITY": "none", "SMTP_FROM": "SeatRush <noreply@seatrush.test>"}
    yield handler
    ctrl.stop()
