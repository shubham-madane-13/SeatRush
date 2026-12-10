"""Simulate N logged-in users fighting over one show and check the invariants.

    python loadtest/loadtest.py --users 1000                 # everyone buys 1 seat
    python loadtest/loadtest.py --users 1000 --group-max 4   # groups of 1-4 seats side by side

Each virtual user: join the waiting room (if enabled) -> look at the seat map ->
try to hold a random run of adjacent free seats -> "pay" after a short delay.
~10% abandon after holding, to exercise hold expiry. Afterwards we ask PostgreSQL
(via /admin/stats) what actually happened.

Exit code 0 = no seat sold twice (and, with single seats, every sellable seat sold).
"""
import argparse
import asyncio
import random
import sys
import time
from collections import Counter

import httpx

SHOW = "galaxy-rush-1"


class Stats:
    def __init__(self):
        self.c = Counter()
        self.join_batches: list[tuple[int, int]] = []  # (ticket, admitted batch)
        self.seats_confirmed = 0


async def call(client, method, path, token, stats, **kw):
    """HTTP call that politely retries when rate limited (429)."""
    while True:
        r = await client.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kw)
        stats.c[f"http_{r.status_code}"] += 1
        if r.status_code == 429:
            await asyncio.sleep(random.uniform(0.2, 0.6))
            continue
        return r


class SeatMap:
    """Shared seat-map snapshot (like a short-TTL cache in front of the availability endpoint).
    Thousands of users re-parsing it would make the *test client*, not the server, the
    bottleneck. Stale snapshots also mean more users aim at the same seats, which is
    exactly the contention we want to throw at the server."""
    def __init__(self, client, stats, token, blocks, ttl=0.3):
        self.client, self.stats, self.token, self.blocks, self.ttl = client, stats, token, blocks, ttl
        self.data, self.at, self.lock = None, 0.0, asyncio.Lock()

    async def get(self):
        if self.data is None or time.time() - self.at > self.ttl:
            async with self.lock:
                if self.data is None or time.time() - self.at > self.ttl:
                    self.data = (await call(self.client, "GET", f"/shows/{SHOW}/availability", self.token, self.stats)).json()
                    self.at = time.time()
        return self.data

    def runs(self, data, k):
        """Every way to pick k free seats side by side (same row, same block)."""
        taken = set(data["booked"]) | set(data["held"]) | set(data["mine"])
        out = []
        for blk in self.blocks:
            for i in range(len(blk) - k + 1):
                run = blk[i:i + k]
                if not any(s in taken for s in run):
                    out.append(run)
        return out


async def user_flow(i, token, client, cfg, stats, seatmap):
    await asyncio.sleep(random.uniform(0, cfg.ramp))  # arrivals spread over `ramp` seconds

    if cfg.queue_enabled:
        r = await call(client, "POST", "/queue/join", token, stats)
        ticket = r.json().get("ticket", 0)
        while True:
            st = (await call(client, "GET", "/queue/status", token, stats)).json()
            if st["state"] == "admitted":
                stats.join_batches.append((ticket, st["batch"]))
                break
            await asyncio.sleep(0.5)

    want = random.randint(1, cfg.group_max)
    abandons = random.random() < cfg.abandon
    for _ in range(cfg.max_attempts):
        data = await seatmap.get()
        k = want
        while k >= 1 and not (runs := seatmap.runs(data, k)):
            k -= 1                                    # no room for the whole group: take fewer seats
        if k < 1:
            # nothing free and nothing about to be freed (naive mode never expires holds)
            if not data["held"] or not cfg.holds_expire:
                stats.c["sold_out"] += 1
                return
            await asyncio.sleep(random.uniform(0.5, 1.5))  # a hold may expire
            continue
        seats = random.choice(runs)
        r = await call(client, "POST", "/hold", token, stats, json={"show_id": SHOW, "seat_ids": seats})
        if r.status_code != 200:
            stats.c["hold_lost"] += 1  # someone else got there first; try another
            continue
        stats.c["hold_won"] += 1
        if abandons:
            stats.c["abandoned"] += 1
            return
        await asyncio.sleep(random.uniform(*cfg.pay_time))  # "paying"
        r = await call(client, "POST", "/confirm", token, stats, json={"show_id": SHOW, "seat_ids": seats})
        if r.status_code == 200:
            stats.c["confirmed"] += 1
            stats.seats_confirmed += len(seats)
            return
        stats.c["confirm_failed"] += 1
    stats.c["gave_up"] += 1


async def main(cfg):
    stats = Stats()
    limits = httpx.Limits(max_connections=cfg.concurrency, max_keepalive_connections=cfg.concurrency)
    async with httpx.AsyncClient(base_url=cfg.url, limits=limits, timeout=60) as client:
        server = (await client.get("/config")).json()
        cfg.queue_enabled = server["queue_enabled"]
        cfg.holds_expire = server["mode"] != "naive"
        print(f"server mode: {server['mode']}  hold_ttl={server['hold_ttl_seconds']}s  "
              f"queue={'on' if cfg.queue_enabled else 'off'}  rate_limit={server['rate_limit_per_second']}")
        if (await client.post("/admin/reset")).status_code != 200:
            sys.exit("could not reset - start the server with SEATRUSH_ADMIN=1")
        tokens = (await client.post("/admin/sessions", json={"count": cfg.users})).json()["tokens"]
        hall = (await client.get("/hall")).json()
        blocks = [[s["id"] for s in blk] for t in hall["tiers"] for row in t["rows"] for blk in row["blocks"]]
        # seats are numbered high -> low left to right; adjacency is simply list order within a block
        n_seats = hall["capacity"]
        print(f"{cfg.users} users competing for {n_seats} seats (groups of 1-{cfg.group_max}) ...")

        seatmap = SeatMap(client, stats, tokens[0], blocks)
        t0 = time.time()
        await asyncio.gather(*(user_flow(i, t, client, cfg, stats, seatmap) for i, t in enumerate(tokens)))
        elapsed = time.time() - t0
        truth = (await client.get("/admin/stats", params={"show_id": SHOW})).json()

    # ---- report ------------------------------------------------------------
    c = stats.c
    print(f"\nfinished in {elapsed:.1f}s")
    print(f"  holds won / lost      : {c['hold_won']} / {c['hold_lost']}")
    print(f"  orders confirmed      : {c['confirmed']}  ({stats.seats_confirmed} seats; confirm rejected: {c['confirm_failed']})")
    print(f"  abandoned (expired)   : {c['abandoned']}")
    print(f"  saw sold-out          : {c['sold_out']}")
    print(f"  rate-limited (429s)   : {c['http_429']}")
    print("\nsource of truth (PostgreSQL):")
    print(f"  seats booked (rows)   : {truth['bookings']}")
    print(f"  distinct seats booked : {truth['distinct_seats_booked']}")
    print(f"  double-booked seats   : {len(truth['double_booked'])}  {truth['double_booked'][:5]}")

    inversions = 0
    if cfg.queue_enabled and stats.join_batches:
        ordered = [b for _, b in sorted(stats.join_batches)]
        inversions = sum(1 for a, b in zip(ordered, ordered[1:]) if b < a)
        print(f"\nqueue fairness: admission batch never decreased with ticket order -> "
              f"{'yes' if inversions == 0 else f'NO ({inversions} inversions)'}")

    ok_no_dupes = truth["bookings"] == truth["distinct_seats_booked"] and not truth["double_booked"]
    ok_ledger = truth["distinct_seats_booked"] == stats.seats_confirmed  # what users were told == what DB holds
    print("\nRESULT")
    print(f"  never sold twice            : {'PASS' if ok_no_dupes else 'FAIL'}")
    print(f"  users' receipts == database : {'PASS' if ok_ledger else 'FAIL'}")
    ok_sold = True
    if cfg.group_max == 1:
        expected = min(n_seats, cfg.users - c["abandoned"])
        ok_sold = truth["distinct_seats_booked"] == expected
        print(f"  all sellable seats sold ({expected}) : {'PASS' if ok_sold else 'FAIL'}")
    if ok_no_dupes and ok_ledger and ok_sold and not inversions:
        print(f"\n  => {cfg.users} users, {n_seats} seats, {truth['bookings']} seats booked, zero duplicates")
        return 0
    return 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--users", type=int, default=1000)
    p.add_argument("--group-max", type=int, default=1, help="each user buys 1..N seats side by side")
    p.add_argument("--ramp", type=float, default=2.0, help="seconds over which users arrive")
    p.add_argument("--abandon", type=float, default=0.1, help="fraction who hold but never confirm")
    p.add_argument("--pay-time", type=float, nargs=2, default=(0.2, 1.0), metavar=("MIN", "MAX"))
    p.add_argument("--max-attempts", type=int, default=60)
    p.add_argument("--concurrency", type=int, default=300, help="max simultaneous connections")
    sys.exit(asyncio.run(main(p.parse_args())))
