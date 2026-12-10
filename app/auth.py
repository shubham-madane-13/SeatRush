"""Accounts: sign-up with an emailed OTP, then choosing a password; log in; sessions.

Sign-up is three steps, each guarded by something Redis remembers briefly:
  1. /auth/signup        name + email  -> emails a random 6-digit OTP   (signup:<email>)
  2. /auth/verify-otp    OTP           -> one-time "set password" token (setpw:<token>)
  3. /auth/set-password  token + password twice -> account is created, user is logged in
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
class Auth:
    def __init__(self, pool: asyncpg.Pool, r: aioredis.Redis, s: Settings):
        self.pool, self.r, self.s = pool, r, s

    # step 1 ------------------------------------------------------------
    async def start_signup(self, first: str, last: str, email: str) -> dict:
        first, last, email = clean_name(first, "first name"), clean_name(last, "last name"), normalize_email(email)
        if await self.pool.fetchval("SELECT 1 FROM users WHERE lower(email)=$1", email):
            raise AuthError(409, "this email is already registered - please log in")
        await self._send(email, first, last)
        return {"email": email, "resend_in": self.s.otp_resend_cooldown_seconds}

    async def resend(self, email: str) -> dict:
        email = normalize_email(email)
        raw = await self.r.hget(f"signup:{email}", "first")
        if raw is None:
            raise AuthError(400, "your sign-up expired - please start again")
        last = await self.r.hget(f"signup:{email}", "last")
        await self._send(email, raw, last)
        return {"email": email, "resend_in": self.s.otp_resend_cooldown_seconds}

    async def _send(self, email: str, first: str, last: str) -> None:
        cooldown = f"signup-cooldown:{email}"
        if self.s.otp_resend_cooldown_seconds > 0 and not await self.r.set(
                cooldown, "1", nx=True, ex=self.s.otp_resend_cooldown_seconds):
            wait = max(await self.r.ttl(cooldown), 1)
            raise AuthError(429, f"please wait {wait}s before asking for another code")
        otp = new_otp()
        key = f"signup:{email}"
        async with self.r.pipeline(transaction=True) as p:  # a new code resets the attempt counter
            p.delete(key)
            p.hset(key, mapping={"first": first, "last": last, "otp": otp_digest(self.s, email, otp), "attempts": 0})
            p.expire(key, self.s.otp_ttl_seconds)
            await p.execute()
        try:
            await mailer.send_otp(self.s, email, first, otp)
        except Exception as e:  # SMTP down, bad credentials, ...
            mailer.log.error("could not send OTP email: %r", e)
            await self.r.delete(key, cooldown)
            raise AuthError(502, "we could not send the email - please try again in a moment")

    # step 2 ------------------------------------------------------------
    async def verify_otp(self, email: str, otp: str) -> dict:
        email = normalize_email(email)
        key = f"signup:{email}"
        rec = await self.r.hgetall(key)
        if not rec:
            raise AuthError(400, "that code has expired - request a new one")
        attempts = await self.r.hincrby(key, "attempts", 1)
        if attempts > self.s.otp_max_attempts:
            await self.r.delete(key)
            raise AuthError(429, "too many wrong attempts - request a new code")
        if not re.fullmatch(r"\d{6}", (otp or "").strip()) or not hmac.compare_digest(
                rec["otp"], otp_digest(self.s, email, otp.strip())):
            left = self.s.otp_max_attempts - attempts
            raise AuthError(400, f"incorrect code ({left} attempt{'s' if left != 1 else ''} left)")
        await self.r.delete(key)  # a code works once
        token = secrets.token_urlsafe(32)
        await self.r.set(f"setpw:{token}", json.dumps({"email": email, "first": rec["first"], "last": rec["last"]}),
                         ex=self.s.setpw_ttl_seconds)
        return {"token": token}

    # step 3 ------------------------------------------------------------
    async def set_password(self, token: str, password: str, confirm: str) -> dict:
        check_password(password, confirm)
        raw = await self.r.get(f"setpw:{token}")
        if raw is None:
            raise AuthError(400, "this step expired - please sign up again")
        data = json.loads(raw)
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

    # login -------------------------------------------------------------
    async def login(self, email: str, password: str) -> dict:
        email = normalize_email(email)
        fails = f"loginfail:{email}"
        if int(await self.r.get(fails) or 0) >= self.s.login_max_failures:
            raise AuthError(429, "too many failed attempts - try again in a few minutes")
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
        user = {"id": str(row["id"]), "email": row["email"], "first_name": row["first_name"],
                "last_name": row["last_name"]}
        return {"user": user, "session": await self.new_session(user)}

    # sessions ----------------------------------------------------------
    async def new_session(self, user: dict) -> str:
        token = secrets.token_urlsafe(32)
        await self.r.set(f"session:{token}", json.dumps(user), ex=self.s.session_ttl_seconds)
        return token

    async def user_for(self, token: str | None) -> dict | None:
        if not token:
            return None
        raw = await self.r.get(f"session:{token}")
        return json.loads(raw) if raw else None

    async def logout(self, token: str | None) -> None:
        if token:
            await self.r.delete(f"session:{token}")
