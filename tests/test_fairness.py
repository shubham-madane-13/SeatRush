import asyncio

import pytest

from conftest import H

pytestmark = pytest.mark.anyio


async def test_hold_requires_admission(make_client):
    async with make_client("full", ADMIT_INTERVAL_SECONDS=60) as c:
        r = await c.post("/hold", json={"seat_id": "A1"}, headers=H("alice"))
        assert r.status_code == 403


async def test_queue_admits_in_arrival_order_in_batches(make_client):
    async with make_client("full", ADMIT_BATCH=3, ADMIT_INTERVAL_SECONDS=0.3) as c:
        users = [f"u{i}" for i in range(7)]
        tickets = []
        for u in users:  # sequential joins -> well-defined arrival order
            r = (await c.post("/queue/join", headers=H(u))).json()
            tickets.append(r.get("ticket"))
        assert tickets == sorted(tickets) and None not in tickets
        # joining twice keeps your place
        assert (await c.post("/queue/join", headers=H("u3"))).json().get("ticket") in (tickets[3], None)

        await asyncio.sleep(1.5)
        batches = [(await c.get("/queue/status", headers=H(u))).json() for u in users]
        assert all(b["state"] == "admitted" for b in batches)
        order = [b["batch"] for b in batches]
        assert order == sorted(order)          # earlier arrivals never admitted later
        assert order[:3] == [order[0]] * 3     # batches of 3
        assert len(set(order)) == 3            # 3 + 3 + 1


async def test_queue_position_counts_down(make_client):
    async with make_client("full", ADMIT_INTERVAL_SECONDS=60, ADMIT_BATCH=1) as c:
        for u in ("a", "b", "c"):
            await c.post("/queue/join", headers=H(u))
        pos = [(await c.get("/queue/status", headers=H(u))).json() for u in ("a", "b", "c")]
        assert [p.get("position") for p in pos] == [1, 2, 3] or pos[0]["state"] == "admitted"


async def test_rate_limit_blocks_bursts_but_resets(make_client):
    async with make_client("full", RATE_LIMIT_PER_SECOND=5) as c:
        codes = [(await c.get("/seats", headers=H("bot"))).status_code for _ in range(12)]
        assert codes.count(429) >= 5 and codes.count(200) <= 7
        # a different user is unaffected
        assert (await c.get("/seats", headers=H("human"))).status_code == 200
        await asyncio.sleep(1.1)
        assert (await c.get("/seats", headers=H("bot"))).status_code == 200


async def test_full_flow(make_client):
    async with make_client("full", ADMIT_INTERVAL_SECONDS=0.2) as c:
        await c.post("/queue/join", headers=H("alice"))
        await asyncio.sleep(0.6)
        assert (await c.post("/hold", json={"seat_id": "B2"}, headers=H("alice"))).status_code == 200
        assert (await c.post("/confirm", json={"seat_id": "B2"}, headers=H("alice"))).status_code == 200
