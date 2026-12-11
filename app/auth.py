"""Accounts and email one-time codes (OTP).

One OTP engine serves three flows; each is a few short steps guarded by Redis records:

  sign up         /auth/signup -> /auth/verify-otp -> /auth/set-password        (creates the account)
  login by code   /auth/login-code/request -> /auth/login-code/verify           (passwordless login)
  forgot password /auth/forgot-password -> /auth/reset/verify -> /auth/reset-password

Every code: 6 random digits, emailed, stored only as an HMAC, valid 10 minutes, usable once,
5 wrong tries then dead, 30 s between sends, and capped per email and per IP per hour.
"""
import asyncio
import hashlib
import hmac
import json
import re
import secrets

import asyncpg
import redis.asyncio as aioredis

from .config import Settings
from . import mailer

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
# letters (any language), joined by single spaces, hyphens, apostrophes or dots: "Anne-Marie", "D'Souza"
NAME_RE = re.compile(r"^[^\W\d_]+(?:[ '.\-][^\W\d_]+)*\.?$")


class AuthError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail


# ------------------------------------------------------------------ helpers
def normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    if len(email) > 254 or not EMAIL_RE.match(email):
        raise AuthError(400, "enter a valid email address")
    return email


def clean_name(value: str, label: str) -> str:
    value = " ".join((value or "").split())
    if not 1 <= len(value) <= 50 or not NAME_RE.match(value):
        raise AuthError(400, f"enter a valid {label}")
    return value


def check_password(password: str, confirm: str) -> None:
    if password != confirm:
        raise AuthError(400, "passwords do not match")
    if len(password) < 8:
        raise AuthError(400, "password must be at least 8 characters")
    if len(password) > 128:
        raise AuthError(400, "password is too long (max 128 characters)")
    if not re.search(r"[A-Za-z]", password) or not re.search(r"\d", password):
        raise AuthError(400, "password must contain at least one letter and one number")


def new_otp() -> str:
    """Cryptographically random, always 6 digits (leading zeros allowed)."""
    return f"{secrets.randbelow(1_000_000):06d}"


def otp_digest(s: Settings, email: str, otp: str) -> str:
    return hmac.new(s.secret.encode(), f"{email}:{otp}".encode(), hashlib.sha256).hexdigest()


# scrypt ships with Python (no extra package). Format: scrypt$n$r$p$salt$hash
_N, _R, _P = 2**14, 8, 1


def _hash_pw(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${h.hex()}"


def _verify_pw(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, h = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


_DUMMY = _hash_pw("not-a-real-password")  # lets unknown emails cost the same time as wrong passwords


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(_hash_pw, password)


async def verify_password(password: str, stored: str) -> bool:
    return await asyncio.to_thread(_verify_pw, password, stored)


# ----------------------------------------------------------------- service
OTP_LABELS = ("signup", "login", "reset")


class Auth:
    def __init__(self, pool: asyncpg.Pool, r: aioredis.Redis, s: Settings):
        self.pool, self.r, self.s = pool, r, s

    # ------------------------------------------------------- the OTP engine
    async def _issue_otp(self, purpose: str, email: str, name: str, payload: dict | None, ip: str | None) -> dict:
        """Rate-limit, then (if `payload` is not None) generate, store and email a code.

        payload=None means "this address has no account": we still apply every limit and return the
        same answer, so the response never reveals whether an email is registered.
        """
        s = self.s
        cooldown = f"otp-cool:{purpose}:{email}"
        if s.otp_resend_cooldown_seconds > 0 and not await self.r.set(
                cooldown, "1", nx=True, ex=s.otp_resend_cooldown_seconds):
            wait = max(await self.r.ttl(cooldown), 1)
            raise AuthError(429, f"please wait {wait}s before asking for another code")
        for key, cap in ((f"otp-sends:{email}", s.otp_max_sends_per_hour),
                         (f"otp-sends-ip:{ip}", s.otp_max_sends_per_ip_hour) if ip else (None, 0)):
            if key is None:
                continue
            async with self.r.pipeline(transaction=True) as p:
                p.set(key, 0, ex=3600, nx=True)  # the hour starts at the first send
                p.incr(key)
                _, count = await p.execute()
            if count > cap:
                raise AuthError(429, "too many codes requested - please try again later")
        result = {"email": email, "resend_in": s.otp_resend_cooldown_seconds}
        if payload is None:
            return result
        otp, key = new_otp(), f"otp:{purpose}:{email}"
        async with self.r.pipeline(transaction=True) as p:  # a new code replaces the old one and resets attempts
            p.delete(key)
            p.hset(key, mapping={"otp": otp_digest(s, email, otp), "attempts": 0, "payload": json.dumps(payload)})
            p.expire(key, s.otp_ttl_seconds)
            await p.execute()
        try:
            await mailer.send_otp(s, email, name, otp, purpose)
        except Exception as e:  # SMTP down, bad credentials, ...
            mailer.log.error("could not send %s OTP email: %r", purpose, e)
            await self.r.delete(key, cooldown)
            raise AuthError(502, "we could not send the email - please try again in a moment")
        return result

    async def _consume_otp(self, purpose: str, email: str, otp: str) -> dict:
        """Check a code. Returns the payload stored when it was issued; the code is then used up."""
        key = f"otp:{purpose}:{email}"
        rec = await self.r.hgetall(key)
        if not rec:
            raise AuthError(400, "that code is invalid or has expired - request a new one")
        attempts = await self.r.hincrby(key, "attempts", 1)
        if attempts > self.s.otp_max_attempts:
            await self.r.delete(key)
            raise AuthError(429, "too many wrong attempts - request a new code")
        otp = (otp or "").strip()
        if not re.fullmatch(r"\d{6}", otp) or not hmac.compare_digest(rec["otp"], otp_digest(self.s, email, otp)):
            left = self.s.otp_max_attempts - attempts
            raise AuthError(400, f"incorrect code ({left} attempt{'s' if left != 1 else ''} left)")
        if not await self.r.delete(key):  # two requests with the right code at once: only one wins
            raise AuthError(400, "that code is invalid or has expired - request a new one")
        return json.loads(rec["payload"])

    async def _one_time_token(self, kind: str, data: dict) -> str:
        token = secrets.token_urlsafe(32)
        await self.r.set(f"setpw:{token}", json.dumps({**data, "kind": kind}), ex=self.s.setpw_ttl_seconds)
        return token

    async def _user_by_email(self, email: str):
        return await self.pool.fetchrow(
            "SELECT id, email, first_name, last_name FROM users WHERE lower(email)=$1", email)

    @staticmethod
    def _public(row) -> dict:
        return {"id": str(row["id"]), "email": row["email"], "first_name": row["first_name"],
                "last_name": row["last_name"]}

    # ============================================================ sign up
    async def start_signup(self, first: str, last: str, email: str, ip: str | None = None) -> dict:
        first, last, email = clean_name(first, "first name"), clean_name(last, "last name"), normalize_email(email)
        if await self.pool.fetchval("SELECT 1 FROM users WHERE lower(email)=$1", email):
            raise AuthError(409, "this email is already registered - please log in")
        return await self._issue_otp("signup", email, first, {"first": first, "last": last}, ip)

    async def resend(self, email: str, ip: str | None = None) -> dict:
        email = normalize_email(email)
        raw = await self.r.hget(f"otp:signup:{email}", "payload")
        if raw is None:
            raise AuthError(400, "your sign-up expired - please start again")
        data = json.loads(raw)
        return await self._issue_otp("signup", email, data["first"], data, ip)

    async def verify_otp(self, email: str, otp: str) -> dict:
        email = normalize_email(email)
        data = await self._consume_otp("signup", email, otp)
        return {"token": await self._one_time_token("signup", {"email": email, **data})}

    async def set_password(self, token: str, password: str, confirm: str) -> dict:
        check_password(password, confirm)
        raw = await self.r.get(f"setpw:{token}")
        data = json.loads(raw) if raw else None
        if not data or data.get("kind") != "signup":
            raise AuthError(400, "this step expired - please sign up again")
        pw_hash = await hash_password(password)
        # Consume the token only when we are about to create the account, so a
        # typo in the form doesn't force the user to redo the OTP.
        if not await self.r.delete(f"setpw:{token}"):
            raise AuthError(400, "this step expired - please sign up again")
        try:
            uid = await self.pool.fetchval(
                "INSERT INTO users (email, first_name, last_name, password_hash) VALUES ($1,$2,$3,$4) RETURNING id",
                data["email"], data["first"], data["last"], pw_hash)
        except asyncpg.UniqueViolationError:
            raise AuthError(409, "this email is already registered - please log in")
        user = {"id": str(uid), "email": data["email"], "first_name": data["first"], "last_name": data["last"]}
        return {"user": user, "session": await self.new_session(user)}

    # ====================================================== login by code
    async def request_login_code(self, email: str, ip: str | None = None) -> dict:
        email = normalize_email(email)
        row = await self._user_by_email(email)
        payload = {"uid": row["id"]} if row else None
        return await self._issue_otp("login", email, row["first_name"] if row else "", payload, ip)

    async def verify_login_code(self, email: str, otp: str) -> dict:
        email = normalize_email(email)
        data = await self._consume_otp("login", email, otp)
        row = await self._user_by_email(email)
        if not row or row["id"] != data["uid"]:
            raise AuthError(400, "that code is invalid or has expired - request a new one")
        await self.r.delete(f"loginfail:{email}")  # proving inbox ownership clears a password lockout
        user = self._public(row)
        return {"user": user, "session": await self.new_session(user)}

    # ===================================================== forgot password
    async def request_reset(self, email: str, ip: str | None = None) -> dict:
        email = normalize_email(email)
        row = await self._user_by_email(email)
        payload = {"uid": row["id"]} if row else None
        return await self._issue_otp("reset", email, row["first_name"] if row else "", payload, ip)

    async def verify_reset(self, email: str, otp: str) -> dict:
        email = normalize_email(email)
        data = await self._consume_otp("reset", email, otp)
        return {"token": await self._one_time_token("reset", {"email": email, "uid": data["uid"]})}

    async def reset_password(self, token: str, password: str, confirm: str) -> dict:
        check_password(password, confirm)
        raw = await self.r.get(f"setpw:{token}")
        data = json.loads(raw) if raw else None
        if not data or data.get("kind") != "reset":
            raise AuthError(400, "this step expired - please start again")
        pw_hash = await hash_password(password)
        if not await self.r.delete(f"setpw:{token}"):
            raise AuthError(400, "this step expired - please start again")
        await self.pool.execute("UPDATE users SET password_hash=$1 WHERE id=$2", pw_hash, data["uid"])
        await self.r.delete(f"loginfail:{data['email']}")
        await self.revoke_sessions(str(data["uid"]))  # a reset logs out every device
        return {"ok": True}

    # ============================================================== login
    async def login(self, email: str, password: str) -> dict:
        email = normalize_email(email)
        fails = f"loginfail:{email}"
        if int(await self.r.get(fails) or 0) >= self.s.login_max_failures:
            raise AuthError(429, "too many failed attempts - try again in a few minutes, or log in with an emailed code")
        row = await self.pool.fetchrow(
            "SELECT id, email, first_name, last_name, password_hash FROM users WHERE lower(email)=$1", email)
        ok = await verify_password(password or "", row["password_hash"] if row else _DUMMY)
        if not (row and ok):
            async with self.r.pipeline(transaction=True) as p:
                p.incr(fails)
                p.expire(fails, self.s.login_lock_seconds)
                await p.execute()
            raise AuthError(401, "incorrect email or password")
        await self.r.delete(fails)
        user = self._public(row)
        return {"user": user, "session": await self.new_session(user)}

    # ============================================================ sessions
    async def new_session(self, user: dict) -> str:
        token = secrets.token_urlsafe(32)
        index = f"usersessions:{user['id']}"
        async with self.r.pipeline(transaction=True) as p:
            p.set(f"session:{token}", json.dumps(user), ex=self.s.session_ttl_seconds)
            p.sadd(index, token)
            p.expire(index, self.s.session_ttl_seconds)
            await p.execute()
        return token

    async def user_for(self, token: str | None) -> dict | None:
        if not token:
            return None
        raw = await self.r.get(f"session:{token}")
        return json.loads(raw) if raw else None

    async def logout(self, token: str | None) -> None:
        if token:
            user = await self.user_for(token)
            await self.r.delete(f"session:{token}")
            if user:
                await self.r.srem(f"usersessions:{user['id']}", token)

    async def revoke_sessions(self, user_id: str) -> None:
        index = f"usersessions:{user_id}"
        tokens = await self.r.smembers(index)
        if tokens:
            await self.r.delete(*(f"session:{t}" for t in tokens))
        await self.r.delete(index)
