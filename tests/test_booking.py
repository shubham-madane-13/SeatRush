import asyncio

import pytest

from conftest import SHOW, SHOW2, confirm, hold, make_users, release

pytestmark = pytest.mark.anyio


async def counts(c, user, show=SHOW):
    a = (await c.get(f"/shows/{show}/availability", headers=user)).json()
    return len(a["booked"]), len(a["held"]), len(a["mine"])


async def test_hold_and_confirm_a_group(make_client):
    async with make_client("atomic") as c:
        alice, bob = await make_users(c, 2)
        r = await hold(c, alice, ["K10", "K8", "K9"])           # order doesn't matter
        assert r.status_code == 200 and r.json()["seat_ids"] == ["K10", "K9", "K8"] and r.json()["total"] == 2400
        assert await counts(c, alice) == (0, 0, 3) and await counts(c, bob) == (0, 3, 0)
        assert (await c.get("/hold/current", headers=alice)).json()["hold"]["seat_ids"] == ["K10", "K9", "K8"]
        r = await confirm(c, alice, ["K9", "K10", "K8"])
        assert r.status_code == 200 and r.json()["total"] == 2400
        assert await counts(c, bob) == (3, 0, 0)
        assert (await c.get("/hold/current", headers=alice)).json()["hold"] is None
        orders = (await c.get("/bookings/mine", headers=alice)).json()["orders"]
        assert len(orders) == 1 and orders[0]["seats"] == ["K10", "K8", "K9"] and orders[0]["total"] == 2400
        assert (await c.get("/bookings/mine", headers=bob)).json()["orders"] == []


async def test_prices_follow_tiers(make_client):
    async with make_client("atomic") as c:
        (u,) = await make_users(c, 1)
        r = await hold(c, u, ["E5"]); assert r.json()["total"] == 700; await release(c, u, ["E5"])
        r = await hold(c, u, ["C5", "C4"]); assert r.json()["total"] == 1320; await release(c, u, ["C5", "C4"])
        r = await hold(c, u, ["A1"]); assert r.json()["total"] == 640


async def test_selection_rules(make_client):
    async with make_client("atomic") as c:
        (u,) = await make_users(c, 1)
        row = [f"M{n}" for n in range(14, 3, -1)]  # M14..M4 = 11 seats in one block
        bad = {
            "gap": ["K10", "K8"],
            "two rows": ["K10", "L10"],
            "across an aisle": ["K15", "K14"],
            "across the other aisle": ["K4", "K3"],
            "11 seats": row,
            "duplicate": ["K10", "K10"],
            "unknown seat": ["K99"],
            "empty": [],
        }
        for name, seats in bad.items():
            assert (await hold(c, u, seats)).status_code == 400, name
        assert (await hold(c, u, row[:10])).status_code == 200       # exactly 10 is fine
        assert (await hold(c, u, ["A1"], show="no-such-show")).status_code == 404


async def test_hold_is_all_or_nothing(make_client):
    async with make_client("atomic") as c:
        alice, bob = await make_users(c, 2)
        assert (await hold(c, alice, ["J5", "J4"])).status_code == 200
        r = await hold(c, bob, ["J7", "J6", "J5"])                    # overlaps on J5
        assert r.status_code == 409
        assert await counts(c, bob) == (0, 2, 0)                       # J7 and J6 were NOT left held
        assert (await hold(c, bob, ["J7", "J6"])).status_code == 200


async def test_one_active_hold_per_user(make_client):
    async with make_client("atomic") as c:
        (u,) = await make_users(c, 1)
        assert (await hold(c, u, ["B1"])).status_code == 200
        assert (await hold(c, u, ["B5"])).status_code == 409
        assert (await release(c, u, ["B1"])).status_code == 200
        assert (await hold(c, u, ["B5"])).status_code == 200


async def test_cannot_hold_a_booked_seat(make_client):
    async with make_client("atomic") as c:
        alice, bob = await make_users(c, 2)
        await hold(c, alice, ["D3", "D2"]); await confirm(c, alice, ["D3", "D2"])
        assert (await hold(c, bob, ["D2", "D1"])).status_code == 409
        assert await counts(c, bob) == (2, 0, 0)  # and bob left nothing behind in Redis


async def test_hold_expires_and_seats_are_free_again(make_client):
    async with make_client("atomic", HOLD_TTL_SECONDS=1) as c:
        alice, bob = await make_users(c, 2)
        assert (await hold(c, alice, ["C9", "C8"])).status_code == 200
        await asyncio.sleep(1.3)
        assert await counts(c, bob) == (0, 0, 0)
        assert (await confirm(c, alice, ["C9", "C8"])).status_code == 410   # too late
        assert (await hold(c, bob, ["C9"])).status_code == 200


async def test_only_the_holder_can_confirm_or_release(make_client):
    async with make_client("atomic") as c:
        alice, bob = await make_users(c, 2)
        await hold(c, alice, ["B3", "B2"])
        assert (await confirm(c, bob, ["B3", "B2"])).status_code == 410
        assert (await release(c, bob, ["B3", "B2"])).status_code == 410
        assert await counts(c, bob) == (0, 2, 0)                       # untouched
        assert (await release(c, alice, ["B3", "B2"])).status_code == 200
        assert (await hold(c, bob, ["B3"])).status_code == 200


async def test_same_seat_in_two_shows_is_independent(make_client):
    async with make_client("atomic") as c:
        alice, bob = await make_users(c, 2)
        assert (await hold(c, alice, ["F1"], show=SHOW)).status_code == 200
        assert (await hold(c, bob, ["F1"], show=SHOW2)).status_code == 200


async def test_group_race_exactly_one_winner(make_client):
    """40 users, overlapping groups of 3 in one row, all at once: seats are never shared."""
    async with make_client("atomic", HOLD_TTL_SECONDS=30) as c:
        users = await make_users(c, 40)
        groups = [[f"G{n}", f"G{n - 1}", f"G{n - 2}"] for n in (14, 13, 12, 11)]   # overlapping windows
        rs = await asyncio.gather(*(hold(c, u, groups[i % 4]) for i, u in enumerate(users)))
        winners = [(u, groups[i % 4]) for i, (u, r) in enumerate(zip(users, rs)) if r.status_code == 200]
        taken = [s for _, g in winners for s in g]
        assert len(taken) == len(set(taken)) and 1 <= len(winners) <= 2     # no seat held twice


async def test_crowd_never_oversells(make_client):
    async with make_client("atomic", HOLD_TTL_SECONDS=30) as c:
        users = await make_users(c, 80)
        seats = [f"B{n}" for n in range(1, 12)]                     # 11 single seats in one block

        async def buy(u):
            for s in seats:
                if (await hold(c, u, [s])).status_code == 200:
                    return (await confirm(c, u, [s])).status_code == 200
            return False
        wins = await asyncio.gather(*(buy(u) for u in users))
        stats = (await c.get("/admin/stats")).json()
        assert sum(wins) == stats["bookings"] == stats["distinct_seats_booked"] == 11
        assert stats["double_booked"] == []


async def test_db_is_final_judge_even_if_redis_hold_is_lost(make_client):
    """A stale Redis key for a sold seat must not let a second sale through."""
    async with make_client("atomic", HOLD_TTL_SECONDS=30) as c:
        alice, mallory = await make_users(c, 2)
        await hold(c, alice, ["H10", "H9"]); await confirm(c, alice, ["H10", "H9"])
        r = c._transport.app.state.redis
        await r.set(f"seat:{SHOW}:H10", "2"); await r.set(f"seat:{SHOW}:H9", "2")   # forged hold ("mallory"'s id)
        mallory_id = (await c.get("/auth/me", headers=mallory)).json()["user"]["id"]
        await r.set(f"seat:{SHOW}:H10", mallory_id); await r.set(f"seat:{SHOW}:H9", mallory_id)
        assert (await confirm(c, mallory, ["H10", "H9"])).status_code == 409
        assert (await c.get("/admin/stats")).json()["bookings"] == 2   # still only alice's


async def test_partial_overlap_at_commit_rolls_back_everything(make_client):
    async with make_client("atomic", HOLD_TTL_SECONDS=30) as c:
        alice, mallory = await make_users(c, 2)
        await hold(c, alice, ["I10"]); await confirm(c, alice, ["I10"])
        r = c._transport.app.state.redis
        mid = (await c.get("/auth/me", headers=mallory)).json()["user"]["id"]
        for s in ("I10", "I9"):
            await r.set(f"seat:{SHOW}:{s}", mid)
        assert (await confirm(c, mallory, ["I10", "I9"])).status_code == 409
        a = (await c.get(f"/shows/{SHOW}/availability", headers=mallory)).json()
        assert "I9" not in a["booked"]                                  # I9 was not sold by the failed attempt


async def test_naive_mode_double_books(make_client):
    """The Week 1 bug is real: concurrent users all 'win' the same seats."""
    async with make_client("naive", NAIVE_DELAY_MS=20) as c:
        users = await make_users(c, 20)
        rs = await asyncio.gather(*(hold(c, u, ["A1", "A2"]) for u in users))
        winners = [u for u, r in zip(users, rs) if r.status_code == 200]
        assert len(winners) > 1
        await asyncio.gather(*(confirm(c, u, ["A1", "A2"]) for u in winners))
        assert (await c.get("/admin/stats")).json()["double_booked"] != []
