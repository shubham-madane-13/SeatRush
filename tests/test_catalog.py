from app.catalog import EVENTS, HALL, SEAT_IDS, SEATS, validate_selection


def test_three_events_each_with_shows():
    assert len(EVENTS) == 3 and all(e["shows"] for e in EVENTS)
    assert len({s["id"] for e in EVENTS for s in e["shows"]}) == sum(len(e["shows"]) for e in EVENTS)


def test_hall_layout_matches_the_design():
    assert len(SEAT_IDS) == len(set(SEAT_IDS)) == 243
    assert [t["name"] for t in HALL] == ["PREMIUM", "EXECUTIVE XL", "EXECUTIVE", "NORMAL"]
    assert SEATS["M20"].price == 800 and SEATS["E1"].price == 700 and SEATS["D1"].price == 660 and SEATS["A1"].price == 640
    assert SEATS["A5"].accessible and SEATS["A6"].accessible and not SEATS["A7"].accessible


def test_validate_selection_returns_seats_left_to_right():
    assert validate_selection(["K8", "K10", "K9"]) == ["K10", "K9", "K8"]
