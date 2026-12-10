"""Simulate N users fighting over the seats and check the invariants.

    python loadtest/loadtest.py --users 1000

Each virtual user: join the waiting room (if enabled) -> look at seats -> try to
hold a random free one -> confirm after a short "payment" delay. ~10% of users
abandon after holding, to exercise hold expiry. Afterwards we ask PostgreSQL
(via /admin/stats) what actually happened.

Exit code 0 = no seat sold twice and no seat left unsold when demand allowed it.
"""
import argparse
import asyncio
import random
import sys
import time
from collections import Counter

import httpx


class SeatMap:
    """Shared seat-map snapshot (like a short-TTL cache / CDN in front of GET /seats).
    Thousands of users re-parsing 500-seat JSON would make the *test client*, not the
    server, the bottleneck. Stale snapshots also mean more users aim at the same seat,
    which is exactly the contention we want to throw at the server."""
    def __init__(self, client, stats, ttl=0.3):
        self.client, self.stats, self.ttl = client, stats, ttl
        self.data, self.at, self.lock = None, 0.0, asyncio.Lock()

    async def get(self):
        if self.data is None or time.time() - self.at > self.ttl:
            async with self.lock:
                if self.data is None or time.time() - self.at > self.ttl:
                    self.data = (await call(self.client, "GET", "/seats", "seatmap-viewer", self.stats)).json()
                    self.at = time.time()
        return self.data


class Stats:
    def __init__(self):
        self.c = Counter()
        self.join_batches: list[tuple[int, int]] = []  # (ticket, admitted batch)


async def call(client, method, path, user, stats, **kw):
    """HTTP call that politely retries when rate limited (429)."""
    while True:
        r = await client.request(method, path, headers={"X-User-Id": user}, **kw)
        stats.c[f"http_{r.status_code}"] += 1
        if r.status_code == 429:
            await asyncio.sleep(random.uniform(0.2, 0.6))
            continue
        return r


async def user_flow(i, client, cfg, stats, seatmap):
    user = f"user{i}"
    await asyncio.sleep(random.uniform(0, cfg.ramp))  # arrivals spread over `ramp` seconds

    if cfg.queue_enabled:
        r = await call(client, "POST", "/queue/join", user, stats)
        ticket = r.json().get("ticket", 0)
        while True:
            st = (await call(client, "GET", "/queue/status", user, stats)).json()
            if st["state"] == "admitted":
                stats.join_batches.append((ticket, st["batch"]))
                break
            await asyncio.sleep(0.5)

    abandons = random.random() < cfg.abandon
    for _ in range(cfg.max_attempts):
        data = await seatmap.get()
        free = [s["id"] for s in data["seats"] if s["status"] == "available"]
        if not free:
            # nothing free and nothing about to be freed (naive mode never expires holds)
            if data["counts"]["held"] == 0 or not cfg.holds_expire:
                stats.c["sold_out"] += 1
                return
            await asyncio.sleep(random.uniform(0.5, 1.5))  # a hold may expire
            continue
        seat = random.choice(free)
        r = await call(client, "POST", "/hold", user, stats, json={"seat_id": seat})
        if r.status_code != 200:
            stats.c["hold_lost"] += 1  # someone else got there first; try another
            continue
        stats.c["hold_won"] += 1
        if abandons:
            stats.c["abandoned"] += 1
            return
        await asyncio.sleep(random.uniform(*cfg.pay_time))  # "paying"
        r = await call(client, "POST", "/confirm", user, stats, json={"seat_id": seat})
        if r.status_code == 200:
            stats.c["confirmed"] += 1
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
        seats = (await client.get("/seats")).json()
        n_seats = len(seats["seats"])
        print(f"{cfg.users} users competing for {n_seats} seats ...")

        seatmap = SeatMap(client, stats)
        t0 = time.time()
        await asyncio.gather(*(user_flow(i, client, cfg, stats, seatmap) for i in range(cfg.users)))
        elapsed = time.time() - t0
        truth = (await client.get("/admin/stats")).json()

    # ---- report ------------------------------------------------------------
    c = stats.c
    print(f"\nfinished in {elapsed:.1f}s")
    print(f"  holds won / lost      : {c['hold_won']} / {c['hold_lost']}")
    print(f"  confirmed             : {c['confirmed']}   (confirm rejected: {c['confirm_failed']})")
    print(f"  abandoned (expired)   : {c['abandoned']}")
    print(f"  saw sold-out          : {c['sold_out']}")
    print(f"  rate-limited (429s)   : {c['http_429']}")
    print("\nsource of truth (PostgreSQL):")
    print(f"  bookings rows         : {truth['bookings']}")
    print(f"  distinct seats booked : {truth['distinct_seats_booked']}")
    print(f"  double-booked seats   : {len(truth['double_booked'])}  {truth['double_booked'][:5]}")

    if cfg.queue_enabled and stats.join_batches:
        ordered = [b for _, b in sorted(stats.join_batches)]
        inversions = sum(1 for a, b in zip(ordered, ordered[1:]) if b < a)
        print(f"\nqueue fairness: admission batch never decreased with ticket order -> "
              f"{'yes' if inversions == 0 else f'NO ({inversions} inversions)'}")
    else:
        inversions = 0

    ok_no_dupes = truth["bookings"] == truth["distinct_seats_booked"] and not truth["double_booked"]
    expected = min(n_seats, cfg.users - c["abandoned"])
    ok_sold = truth["distinct_seats_booked"] == expected
    print("\nRESULT")
    print(f"  never sold twice      : {'PASS' if ok_no_dupes else 'FAIL'}")
    print(f"  all sellable seats sold ({expected}) : {'PASS' if ok_sold else 'FAIL'}")
    if ok_no_dupes and ok_sold and not inversions:
        print(f"\n  => {cfg.users} users, {n_seats} seats, exactly {truth['bookings']} bookings, zero duplicates")
        return 0
    return 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8000")
    p.add_argument("--users", type=int, default=1000)
    p.add_argument("--ramp", type=float, default=2.0, help="seconds over which users arrive")
    p.add_argument("--abandon", type=float, default=0.1, help="fraction who hold but never confirm")
    p.add_argument("--pay-time", type=float, nargs=2, default=(0.2, 1.0), metavar=("MIN", "MAX"))
    p.add_argument("--max-attempts", type=int, default=60)
    p.add_argument("--concurrency", type=int, default=300, help="max simultaneous connections")
    sys.exit(asyncio.run(main(p.parse_args())))
