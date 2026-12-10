import asyncio

import pytest

from conftest import H

pytestmark = pytest.mark.anyio


async def hold(c, user, seat="A1"):
    return await c.post("/hold", json={"seat_id": seat}, headers=H(user))


async def confirm(c, user, seat="A1"):
    return await c.post("/confirm", json={"seat_id": seat}, headers=H(user))


async def test_view_hold_confirm(make_client):
    async with make_client("atomic") as c:
        assert (await c.get("/seats")).json()["counts"] == {"available": 10, "held": 0, "booked": 0}
        assert (await hold(c, "alice")).status_code == 200
        assert (await c.get("/seats")).json()["counts"]["held"] == 1
        assert (await confirm(c, "alice")).status_code == 200
        assert (await c.get("/seats")).json()["counts"] == {"available": 9, "held": 0, "booked": 1}


async def test_second_user_cannot_hold_a_held_seat(make_client):
    async with make_client("atomic") as c:
        assert (await hold(c, "alice")).status_code == 200
        r = await hold(c, "bob")
        assert r.status_code == 409 and "taken" in r.json()["detail"]


async def test_cannot_hold_a_booked_seat(make_client):
    async with make_client("atomic") as c:
        await hold(c, "alice"); await confirm(c, "alice")
        assert (await hold(c, "bob")).status_code == 409
        # and bob's failed attempt must not leave a stale Redis key behind
        assert (await c.get("/seats")).json()["counts"]["held"] == 0


async def test_hold_expires_and_seat_is_free_again(make_client):
    async with make_client("atomic", HOLD_TTL_SECONDS=1) as c:
        assert (await hold(c, "alice")).status_code == 200
        await asyncio.sleep(1.3)
        assert (await c.get("/seats")).json()["counts"]["available"] == 10
        assert (await confirm(c, "alice")).status_code == 410  # too late
        assert (await hold(c, "bob")).status_code == 200  # someone else can have it


async def test_only_the_holder_can_confirm_or_release(make_client):
    async with make_client("atomic") as c:
        await hold(c, "alice")
        assert (await confirm(c, "bob")).status_code == 410
        assert (await c.post("/release", json={"seat_id": "A1"}, headers=H("bob"))).status_code == 410
        assert (await c.post("/release", json={"seat_id": "A1"}, headers=H("alice"))).status_code == 200
        assert (await hold(c, "bob")).status_code == 200


async def test_one_hold_per_user(make_client):
    async with make_client("atomic") as c:
        assert (await hold(c, "alice", "A1")).status_code == 200
        assert (await hold(c, "alice", "A2")).status_code == 409


async def test_unknown_seat_and_missing_user(make_client):
    async with make_client("atomic") as c:
        assert (await hold(c, "alice", "Z99")).status_code == 404
        assert (await c.post("/hold", json={"seat_id": "A1"})).status_code == 400


async def test_two_users_one_seat_race(make_client):
    """The trace from the design doc, 200 times: exactly one winner each time."""
    async with make_client("atomic") as c:
        for n in range(1, 6):
            seat = f"A{n}"
            rs = await asyncio.gather(*(hold(c, f"u{n}-{i}", seat) for i in range(40)))
            assert sorted(r.status_code for r in rs).count(200) == 1


async def test_crowd_never_oversells(make_client):
    async with make_client("atomic", HOLD_TTL_SECONDS=30) as c:
        async def user(i):
            for seat in (f"{r}{n}" for r in "AB" for n in range(1, 6)):
                if (await hold(c, f"u{i}", seat)).status_code == 200:
                    return (await confirm(c, f"u{i}", seat)).status_code == 200
            return False
        wins = await asyncio.gather(*(user(i) for i in range(60)))
        stats = (await c.get("/admin/stats")).json()
        assert sum(wins) == stats["bookings"] == stats["distinct_seats_booked"] == 10
        assert stats["double_booked"] == []


async def test_db_is_final_judge_even_if_redis_hold_is_lost(make_client):
    """If a hold expires mid-confirm and someone else wins the seat, the
    conditional UPDATE (0 rows) stops a second sale."""
    async with make_client("atomic", HOLD_TTL_SECONDS=30) as c:
        await hold(c, "alice"); await confirm(c, "alice")
        # Simulate a stale Redis key for a seat the DB says is sold.
        r = c._transport.app.state.redis
        await r.set("seat:A1", "mallory")
        assert (await confirm(c, "mallory")).status_code == 409
        assert (await c.get("/admin/stats")).json()["bookings"] == 1


async def test_naive_mode_double_books(make_client):
    """Week 1 bug is real: concurrent users all 'win' the same seat."""
    async with make_client("naive", NAIVE_DELAY_MS=20) as c:
        rs = await asyncio.gather(*(hold(c, f"u{i}") for i in range(20)))
        winners = [f"u{i}" for i, r in enumerate(rs) if r.status_code == 200]
        assert len(winners) > 1
        await asyncio.gather(*(confirm(c, u) for u in winners))
        assert (await c.get("/admin/stats")).json()["double_booked"] != []
