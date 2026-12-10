import pytest

from app import mailer

pytestmark = pytest.mark.anyio

NEW = {"first_name": "Asha", "last_name": "Patil", "email": "Asha.Patil@Example.com"}


async def signup_to_token(c, data=NEW):
    assert (await c.post("/auth/signup", json=data)).status_code == 200
    otp = mailer.OUTBOX[-1]["otp"]
    r = await c.post("/auth/verify-otp", json={"email": data["email"], "otp": otp})
    assert r.status_code == 200
    return r.json()["token"]


async def test_full_signup_flow_then_login(make_client):
    async with make_client("atomic") as c:
        assert (await c.get("/auth/me")).status_code == 401           # not logged in
        token = await signup_to_token(c)
        r = await c.post("/auth/set-password", json={"token": token, "password": "hunter2hunter2", "confirm_password": "hunter2hunter2"})
        assert r.status_code == 200 and r.json()["user"]["first_name"] == "Asha"
        assert "seatrush_session" in r.headers["set-cookie"] and "HttpOnly" in r.headers["set-cookie"]
        assert (await c.get("/auth/me")).json()["user"]["email"] == "asha.patil@example.com"  # cookie works
        await c.post("/auth/logout")
        assert (await c.get("/auth/me")).status_code == 401
        r = await c.post("/auth/login", json={"email": "ASHA.patil@example.com", "password": "hunter2hunter2"})
        assert r.status_code == 200 and (await c.get("/auth/me")).status_code == 200


async def test_otp_is_six_digits_and_random(make_client):
    async with make_client("atomic", OTP_RESEND_COOLDOWN_SECONDS=0) as c:
        seen = set()
        for i in range(8):
            await c.post("/auth/signup", json={**NEW, "email": f"u{i}@example.com"})
            seen.add(mailer.OUTBOX[-1]["otp"])
        assert all(len(o) == 6 and o.isdigit() for o in seen)
        assert len(seen) > 4


async def test_signup_validation(make_client):
    async with make_client("atomic") as c:
        for bad in ({**NEW, "email": "nope"}, {**NEW, "first_name": ""}, {**NEW, "last_name": "<script>"}, {**NEW, "first_name": "R2D2"}):
            assert (await c.post("/auth/signup", json=bad)).status_code == 400


async def test_wrong_otp_and_attempt_limit(make_client):
    async with make_client("atomic") as c:
        await c.post("/auth/signup", json=NEW)
        real = mailer.OUTBOX[-1]["otp"]
        wrong = "000000" if real != "000000" else "111111"
        for _ in range(5):
            assert (await c.post("/auth/verify-otp", json={"email": NEW["email"], "otp": wrong})).status_code == 400
        # sixth try is locked out even with the right code
        r = await c.post("/auth/verify-otp", json={"email": NEW["email"], "otp": real})
        assert r.status_code == 429


async def test_otp_works_once_and_resend_is_throttled(make_client):
    async with make_client("atomic") as c:
        token = await signup_to_token(c)
        otp = mailer.OUTBOX[-1]["otp"]
        assert (await c.post("/auth/verify-otp", json={"email": NEW["email"], "otp": otp})).status_code == 400  # used up
        assert (await c.post("/auth/resend-otp", json={"email": NEW["email"]})).status_code in (400, 429)
        assert token


async def test_resend_cooldown_then_new_code_replaces_old(make_client):
    async with make_client("atomic", OTP_RESEND_COOLDOWN_SECONDS=1) as c:
        await c.post("/auth/signup", json=NEW)
        first = mailer.OUTBOX[-1]["otp"]
        assert (await c.post("/auth/resend-otp", json={"email": NEW["email"]})).status_code == 429
        import asyncio; await asyncio.sleep(1.1)
        assert (await c.post("/auth/resend-otp", json={"email": NEW["email"]})).status_code == 200
        second = mailer.OUTBOX[-1]["otp"]
        if first != second:
            assert (await c.post("/auth/verify-otp", json={"email": NEW["email"], "otp": first})).status_code == 400
        assert (await c.post("/auth/verify-otp", json={"email": NEW["email"], "otp": second})).status_code == 200


async def test_password_rules(make_client):
    async with make_client("atomic") as c:
        token = await signup_to_token(c)
        for pw, confirm in (("abc12345", "abc12346"), ("short1", "short1"), ("allletters", "allletters"), ("12345678", "12345678")):
            r = await c.post("/auth/set-password", json={"token": token, "password": pw, "confirm_password": confirm})
            assert r.status_code == 400, pw
        # the token survives typos, so the user need not redo the OTP
        ok = await c.post("/auth/set-password", json={"token": token, "password": "abc12345", "confirm_password": "abc12345"})
        assert ok.status_code == 200
        # ...but only works once
        again = await c.post("/auth/set-password", json={"token": token, "password": "abc12345", "confirm_password": "abc12345"})
        assert again.status_code == 400


async def test_cannot_sign_up_twice_and_login_errors_are_generic(make_client):
    async with make_client("atomic") as c:
        token = await signup_to_token(c)
        await c.post("/auth/set-password", json={"token": token, "password": "abc12345", "confirm_password": "abc12345"})
        assert (await c.post("/auth/signup", json=NEW)).status_code == 409
        a = await c.post("/auth/login", json={"email": NEW["email"], "password": "wrong-pass1"})
        b = await c.post("/auth/login", json={"email": "nobody@example.com", "password": "wrong-pass1"})
        assert a.status_code == b.status_code == 401 and a.json() == b.json()


async def test_login_lockout_after_repeated_failures(make_client):
    async with make_client("atomic", LOGIN_MAX_FAILURES=3) as c:
        token = await signup_to_token(c)
        await c.post("/auth/set-password", json={"token": token, "password": "abc12345", "confirm_password": "abc12345"})
        await c.post("/auth/logout")
        for _ in range(3):
            assert (await c.post("/auth/login", json={"email": NEW["email"], "password": "bad-pass-1"})).status_code == 401
        r = await c.post("/auth/login", json={"email": NEW["email"], "password": "abc12345"})
        assert r.status_code == 429  # even the right password is refused while locked


async def test_booking_endpoints_need_login(make_client):
    async with make_client("atomic") as c:
        assert (await c.get("/shows/galaxy-rush-1/availability")).status_code == 401
        assert (await c.post("/hold", json={"show_id": "galaxy-rush-1", "seat_ids": ["A1"]})).status_code == 401
        assert (await c.get("/events")).status_code == 200  # the catalogue is public
        assert len((await c.get("/events")).json()["events"]) == 3
