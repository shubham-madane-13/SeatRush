import asyncio

import pytest

from conftest import confirm, hold, make_users

pytestmark = pytest.mark.anyio


async def join(c, u):
    return (await c.post("/queue/join", headers=u)).json()


async def status(c, u):
    return (await c.get("/queue/status", headers=u)).json()


async def test_hold_requires_admission(make_client):
    async with make_client("full", ADMIT_INTERVAL_SECONDS=60) as c:
        (u,) = await make_users(c, 1)
        assert (await hold(c, u, ["A1"])).status_code == 403


async def test_queue_admits_in_arrival_order_in_batches(make_client):
    async with make_client("full", ADMIT_BATCH=3, ADMIT_INTERVAL_SECONDS=0.3) as c:
        users = await make_users(c, 7)
        tickets = [(await join(c, u)).get("ticket") for u in users]   # sequential -> well-defined order
        assert tickets == sorted(tickets) and None not in tickets
        assert (await join(c, users[3])).get("ticket") in (tickets[3], None)   # re-joining keeps your place
        await asyncio.sleep(1.5)
        sts = [await status(c, u) for u in users]
        assert all(s["state"] == "admitted" for s in sts)
        order = [s["batch"] for s in sts]
        assert order == sorted(order)          # earlier arrivals are never admitted later
        assert order[:3] == [order[0]] * 3     # batches of 3
        assert len(set(order)) == 3            # 3 + 3 + 1


async def test_queue_position_counts_down(make_client):
    async with make_client("full", ADMIT_INTERVAL_SECONDS=60, ADMIT_BATCH=1) as c:
        users = await make_users(c, 3)
        for u in users:
            await join(c, u)
        pos = [await status(c, u) for u in users]
        assert [p.get("position") for p in pos] == [1, 2, 3] or pos[0]["state"] == "admitted"


async def test_rate_limit_blocks_bursts_but_resets(make_client):
    async with make_client("full", RATE_LIMIT_PER_SECOND=5) as c:
        bot, human = await make_users(c, 2)
        codes = [(await c.get("/seats-unknown", headers=bot)).status_code for _ in range(12)]
        assert codes.count(429) >= 5
        assert (await c.get("/hold/current", headers=human)).status_code == 200   # other users unaffected
        await asyncio.sleep(1.1)
        assert (await c.get("/hold/current", headers=bot)).status_code == 200


async def test_full_flow(make_client):
    async with make_client("full", ADMIT_INTERVAL_SECONDS=0.2) as c:
        (u,) = await make_users(c, 1)
        await join(c, u)
        await asyncio.sleep(0.6)
        assert (await hold(c, u, ["B2", "B1"])).status_code == 200
        assert (await confirm(c, u, ["B2", "B1"])).status_code == 200
