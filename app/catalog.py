"""Hardcoded events and the hall layout (one hall shared by every show).

The layout mirrors a cinema seat map: price tiers, rows labelled from the back
(M) to the front (A), and aisles that split each row into blocks. Seat numbers
run high -> low from left to right, as on the printed map.
"""
from dataclasses import dataclass

MAX_SEATS_PER_ORDER = 10

# (tier id, display name, price in INR, rows from back to front)
TIERS = [
    ("premium", "PREMIUM", 800, "MLKJIHGF"),
    ("xl", "EXECUTIVE XL", 700, "E"),
    ("exec", "EXECUTIVE", 660, "DCB"),
    ("normal", "NORMAL", 640, "A"),
]


def _rng(hi: int, lo: int) -> list[int]:
    return list(range(hi, lo - 1, -1))


# blocks of seat numbers per row, left to right; a gap between blocks is an aisle
ROW_BLOCKS: dict[str, list[list[int]]] = {
    **{r: [_rng(20, 15), _rng(14, 4), _rng(3, 1)] for r in "MLKJIHGF"},
    "E": [_rng(17, 12), _rng(11, 1)],
    **{r: [_rng(17, 12), _rng(11, 1)] for r in "DCB"},
    "A": [_rng(15, 10), _rng(9, 5), _rng(4, 1)],
}
ACCESSIBLE = {"A6", "A5"}  # wheelchair spaces


@dataclass(frozen=True)
class SeatInfo:
    id: str
    row: str
    block: int
    pos: int  # position along the row, left to right (aisles don't create gaps in pos)
    tier: str
    price: int
    accessible: bool


def _build() -> tuple[dict[str, SeatInfo], list[dict]]:
    index: dict[str, SeatInfo] = {}
    hall: list[dict] = []
    for tier_id, name, price, rows in TIERS:
        tier = {"id": tier_id, "name": name, "price": price, "rows": []}
        for row in rows:
            blocks_out, pos = [], 0
            for b, nums in enumerate(ROW_BLOCKS[row]):
                seats = []
                for n in nums:
                    sid = f"{row}{n}"
                    acc = sid in ACCESSIBLE
                    index[sid] = SeatInfo(sid, row, b, pos, tier_id, price, acc)
                    seats.append({"id": sid, "n": n, "accessible": acc})
                    pos += 1
                blocks_out.append(seats)
            tier["rows"].append({"row": row, "blocks": blocks_out})
        hall.append(tier)
    return index, hall


SEATS, HALL = _build()
SEAT_IDS = list(SEATS)  # 243 seats


EVENTS = [
    {
        "id": "galaxy-rush", "title": "Galaxy Rush (3D)", "kind": "Movie", "language": "English",
        "venue": "SeatRush Cinemas, Nexus Seawoods, Navi Mumbai", "date": "Thu, 17 December 2026",
        "blurb": "A crew of misfit pilots races a collapsing star across the galaxy.",
        "accent": "#4f46e5",
        "times": ["10:05 AM", "01:15 PM", "07:55 PM"],
    },
    {
        "id": "neon-nights", "title": "Neon Nights Live", "kind": "Concert", "language": "Hindi / English",
        "venue": "SeatRush Arena, Andheri, Mumbai", "date": "Sat, 19 December 2026",
        "blurb": "An open-air electronic set with lights, lasers and a 20-piece live band.",
        "accent": "#db2777",
        "times": ["06:30 PM", "09:30 PM"],
    },
    {
        "id": "laugh-riot", "title": "Laugh Riot: Stand-up Special", "kind": "Comedy", "language": "Hindi",
        "venue": "SeatRush Theatre, Bandra, Mumbai", "date": "Sun, 20 December 2026",
        "blurb": "Five comedians, one night, zero filters.",
        "accent": "#ea580c",
        "times": ["05:00 PM", "08:30 PM"],
    },
]

for _e in EVENTS:
    _e["shows"] = [{"id": f"{_e['id']}-{i + 1}", "time": t} for i, t in enumerate(_e["times"])]
    del _e["times"]

SHOWS: dict[str, dict] = {s["id"]: {"event": e, "show": s} for e in EVENTS for s in e["shows"]}


def validate_selection(seat_ids: list[str]) -> list[str]:
    """Return the seats in row order, or raise ValueError.

    Rules: 1-10 distinct, real seats; all in the same row; side by side with no
    gap; and not split by an aisle (people booking together sit together).
    """
    if not seat_ids:
        raise ValueError("select at least one seat")
    if len(set(seat_ids)) != len(seat_ids):
        raise ValueError("duplicate seats in selection")
    if len(seat_ids) > MAX_SEATS_PER_ORDER:
        raise ValueError(f"you can book at most {MAX_SEATS_PER_ORDER} seats at a time")
    try:
        infos = sorted((SEATS[s] for s in seat_ids), key=lambda i: i.pos)
    except KeyError as e:
        raise ValueError(f"no such seat: {e.args[0]}") from None
    if len({i.row for i in infos}) != 1:
        raise ValueError("all seats must be in the same row")
    if len({i.block for i in infos}) != 1:
        raise ValueError("seats cannot be split across an aisle")
    if any(b.pos - a.pos != 1 for a, b in zip(infos, infos[1:])):
        raise ValueError("seats must be next to each other (no gaps)")
    return [i.id for i in infos]


def total_price(seat_ids: list[str]) -> int:
    return sum(SEATS[s].price for s in seat_ids)
