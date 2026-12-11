"""Email OTP service: real SMTP delivery, login by code, forgot password, abuse limits."""
import asyncio
import re

import pytest

from app import mailer

pytestmark = pytest.mark.anyio

NEW = {"first_name": "Asha", "last_name": "Patil", "email": "asha@example.com"}
PW = "abc12345"


def code_in(msg) -> str:
    text = msg.get_body(("plain",)).get_content()
    return re.search(r"\b(\d{6})\b", text).group(1)


async def make_account(c, data=NEW, password=PW, smtp=None):
    await c.post("/auth/signup", json=data)
    otp = code_in(smtp.messages[-1]) if smtp else mailer.OUTBOX[-1]["otp"]
    token = (await c.post("/auth/verify-otp", json={"email": data["email"], "otp": otp})).json()["token"]
    r = await c.post("/auth/set-password", json={"token": token, "password": password, "confirm_password": password})
    assert r.status_code == 200
    await c.post("/auth/logout")


# ----------------------------------------------------------- real SMTP delivery
async def test_signup_code_is_emailed_over_smtp(make_client, smtp_server):
    async with make_client("atomic", **smtp_server.env) as c:
        mailer.OUTBOX.clear()
        r = await c.post("/auth/signup", json=NEW)
        assert r.status_code == 200
        assert len(smtp_server.messages) == 1 and not mailer.OUTBOX      # really sent, not just printed
        msg = smtp_server.messages[0]
        otp = code_in(msg)
        assert msg["To"] == "asha@example.com" and "noreply@seatrush.test" in msg["From"]
        assert otp in msg["Subject"] and len(otp) == 6
        html = msg.get_body(("html",)).get_content()
        assert otp in html and "Asha" in html                            # HTML part carries the code too
        # and the code from the inbox is the one that works
        assert (await c.post("/auth/verify-otp", json={"email": NEW["email"], "otp": otp})).status_code == 200


async def test_smtp_failure_gives_502_and_does_not_lock_the_user_out(make_client):
    async with make_client("atomic", SMTP_HOST="127.0.0.1", SMTP_PORT=1, SMTP_SECURITY="none") as c:  # nothing listens
        assert (await c.post("/auth/signup", json=NEW)).status_code == 502
        assert (await c.post("/auth/signup", json=NEW)).status_code == 502   # not 429: failed sends don't burn the cooldown


async def test_each_purpose_has_its_own_email(make_client, smtp_server):
    async with make_client("atomic", OTP_RESEND_COOLDOWN_SECONDS=0, **smtp_server.env) as c:
        await make_account(c, smtp=smtp_server)
        smtp_server.messages.clear()
        await c.post("/auth/login-code/request", json={"email": NEW["email"]})
        await c.post("/auth/forgot-password", json={"email": NEW["email"]})
        subjects = [m["Subject"] for m in smtp_server.messages]
        assert "login code" in subjects[0] and "password reset code" in subjects[1]


# --------------------------------------------------------------- login by code
async def test_login_with_emailed_code(make_client):
    async with make_client("atomic") as c:
        await make_account(c)
        r = await c.post("/auth/login-code/request", json={"email": "ASHA@example.com"})
        assert r.status_code == 200
        entry = mailer.OUTBOX[-1]
        assert entry["purpose"] == "login" and entry["to"] == "asha@example.com"
        r = await c.post("/auth/login-code/verify", json={"email": NEW["email"], "otp": entry["otp"]})
        assert r.status_code == 200 and r.json()["user"]["first_name"] == "Asha"
        assert (await c.get("/auth/me")).status_code == 200               # cookie session works
        await c.post("/auth/logout")
        again = await c.post("/auth/login-code/verify", json={"email": NEW["email"], "otp": entry["otp"]})
        assert again.status_code == 400                                   # a code works once


async def test_login_code_wrong_tries_are_limited_and_codes_are_not_interchangeable(make_client):
    async with make_client("atomic", OTP_RESEND_COOLDOWN_SECONDS=0) as c:
        await make_account(c)
        await c.post("/auth/login-code/request", json={"email": NEW["email"]})
        real = mailer.OUTBOX[-1]["otp"]
        wrong = "000000" if real != "000000" else "111111"
        for _ in range(5):
            assert (await c.post("/auth/login-code/verify", json={"email": NEW["email"], "otp": wrong})).status_code == 400
        assert (await c.post("/auth/login-code/verify", json={"email": NEW["email"], "otp": real})).status_code == 429
        # a *login* code can't be used to reset a password
        await c.post("/auth/login-code/request", json={"email": NEW["email"]})
        login_otp = mailer.OUTBOX[-1]["otp"]
        assert (await c.post("/auth/reset/verify", json={"email": NEW["email"], "otp": login_otp})).status_code == 400


async def test_unknown_email_looks_exactly_like_a_known_one(make_client):
    async with make_client("atomic") as c:
        await make_account(c)
        sent_before = len(mailer.OUTBOX)
        known = await c.post("/auth/login-code/request", json={"email": NEW["email"]})
        ghost = await c.post("/auth/login-code/request", json={"email": "nobody@example.com"})
        assert known.status_code == ghost.status_code == 200 and known.json().keys() == ghost.json().keys()
        assert len(mailer.OUTBOX) == sent_before + 1                       # only the real user got mail
        # same cooldown behaviour for both, so timing/limits can't reveal who has an account
        assert (await c.post("/auth/login-code/request", json={"email": NEW["email"]})).status_code == 429
        assert (await c.post("/auth/login-code/request", json={"email": "nobody@example.com"})).status_code == 429
        # a guess at the ghost's code fails with the same generic message
        r = await c.post("/auth/login-code/verify", json={"email": "nobody@example.com", "otp": "123456"})
        assert r.status_code == 400


# ------------------------------------------------------------ forgot password
async def test_forgot_password_end_to_end(make_client):
    async with make_client("atomic") as c:
        await make_account(c)
        # an existing session on another "device"
        old = (await c.post("/auth/login", json={"email": NEW["email"], "password": PW})).cookies["seatrush_session"]
        await c.post("/auth/logout")  # clears this client's cookie; the old token was revoked by logout too
        r = await c.post("/auth/login", json={"email": NEW["email"], "password": PW})
        device_b = r.cookies["seatrush_session"]
        assert (await c.get("/auth/me", headers={"Authorization": f"Bearer {device_b}"})).status_code == 200

        await c.post("/auth/forgot-password", json={"email": NEW["email"]})
        otp = mailer.OUTBOX[-1]["otp"]
        assert mailer.OUTBOX[-1]["purpose"] == "reset"
        token = (await c.post("/auth/reset/verify", json={"email": NEW["email"], "otp": otp})).json()["token"]
        # rules still apply
        bad = await c.post("/auth/reset-password", json={"token": token, "password": "abc12345", "confirm_password": "nope"})
        assert bad.status_code == 400
        ok = await c.post("/auth/reset-password", json={"token": token, "password": "newpass99", "confirm_password": "newpass99"})
        assert ok.status_code == 200
        assert (await c.post("/auth/reset-password", json={"token": token, "password": "another11", "confirm_password": "another11"})).status_code == 400  # token is single-use

        # every old session was logged out, old password is dead, new password works
        assert (await c.get("/auth/me", headers={"Authorization": f"Bearer {device_b}"})).status_code == 401
        assert (await c.post("/auth/login", json={"email": NEW["email"], "password": PW})).status_code == 401
        assert (await c.post("/auth/login", json={"email": NEW["email"], "password": "newpass99"})).status_code == 200


async def test_signup_token_cannot_be_used_to_reset_someone_elses_password(make_client):
    async with make_client("atomic", OTP_RESEND_COOLDOWN_SECONDS=0) as c:
        await make_account(c)
        other = {"first_name": "Ravi", "last_name": "Rao", "email": "ravi@example.com"}
        await c.post("/auth/signup", json=other)
        token = (await c.post("/auth/verify-otp", json={"email": other["email"], "otp": mailer.OUTBOX[-1]["otp"]})).json()["token"]
        r = await c.post("/auth/reset-password", json={"token": token, "password": "hacked123", "confirm_password": "hacked123"})
        assert r.status_code == 400                                        # wrong kind of token


async def test_login_code_clears_a_password_lockout(make_client):
    async with make_client("atomic", LOGIN_MAX_FAILURES=2) as c:
        await make_account(c)
        for _ in range(2):
            await c.post("/auth/login", json={"email": NEW["email"], "password": "bad-pass-1"})
        assert (await c.post("/auth/login", json={"email": NEW["email"], "password": PW})).status_code == 429
        await c.post("/auth/login-code/request", json={"email": NEW["email"]})
        r = await c.post("/auth/login-code/verify", json={"email": NEW["email"], "otp": mailer.OUTBOX[-1]["otp"]})
        assert r.status_code == 200
        await c.post("/auth/logout")
        assert (await c.post("/auth/login", json={"email": NEW["email"], "password": PW})).status_code == 200


# ---------------------------------------------------------------- abuse limits
async def test_hourly_cap_per_email_stops_inbox_flooding(make_client):
    async with make_client("atomic", OTP_RESEND_COOLDOWN_SECONDS=0, OTP_MAX_SENDS_PER_HOUR=3) as c:
        await make_account(c)
        codes = [(await c.post("/auth/login-code/request", json={"email": NEW["email"]})).status_code for _ in range(5)]
        # the account-creation send counted too: 1 used + 2 more allowed
        assert codes.count(200) == 2 and codes[2:] == [429, 429, 429]


async def test_hourly_cap_per_ip(make_client):
    async with make_client("atomic", OTP_RESEND_COOLDOWN_SECONDS=0, OTP_MAX_SENDS_PER_IP_HOUR=3) as c:
        results = [(await c.post("/auth/signup", json={**NEW, "email": f"u{i}@example.com"})).status_code for i in range(5)]
        assert results.count(200) == 3 and results[3:] == [429, 429]


async def test_codes_expire(make_client):
    async with make_client("atomic", OTP_TTL_SECONDS=1) as c:
        await c.post("/auth/signup", json=NEW)
        otp = mailer.OUTBOX[-1]["otp"]
        await asyncio.sleep(1.2)
        r = await c.post("/auth/verify-otp", json={"email": NEW["email"], "otp": otp})
        assert r.status_code == 400 and "expired" in r.json()["detail"]


async def test_otp_is_not_stored_in_plaintext(make_client):
    async with make_client("atomic") as c:
        await c.post("/auth/signup", json=NEW)
        otp = mailer.OUTBOX[-1]["otp"]
        redis = c._transport.app.state.redis
        rec = await redis.hgetall("otp:signup:asha@example.com")
        assert otp not in rec["otp"] and len(rec["otp"]) == 64            # an HMAC digest, not the code
