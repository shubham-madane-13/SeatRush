"""All tunables in one place, read from environment variables."""
import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv() -> None:
    """Read KEY=VALUE lines from <project>/.env into the environment.

    Real environment variables always win, so a value you set in the shell (or in
    a test) is never overwritten. This lets you keep SMTP settings in one private
    file instead of re-typing them in every terminal.
    """
    path = Path(__file__).resolve().parent.parent / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key.strip().removeprefix("export "), value)


_load_dotenv()


# Each setting is read when Settings() is *built* (not at import time), so
# tests and scripts can change the environment first.
def _env(name: str, default: str):
    return field(default_factory=lambda: os.environ.get(name, default))


def _int(name: str, default: int):
    return field(default_factory=lambda: int(os.environ.get(name, default)))


def _float(name: str, default: float):
    return field(default_factory=lambda: float(os.environ.get(name, default)))


def _flag(name: str, default: str = "0"):
    return field(default_factory=lambda: os.environ.get(name, default) == "1")


@dataclass(frozen=True)
class Settings:
    # naive  = check-then-write, no protection (double-books on purpose)
    # atomic = Redis all-or-nothing holds + conditional DB update
    # full   = atomic + rate limiter + waiting queue
    mode: str = _env("SEATRUSH_MODE", "full")

    database_url: str = _env("DATABASE_URL", "postgresql://seatrush:seatrush@localhost:5432/seatrush")
    redis_url: str = _env("REDIS_URL", "redis://localhost:6379/0")

    hold_ttl_seconds: int = _int("HOLD_TTL_SECONDS", 120)
    rate_limit_per_second: int = _int("RATE_LIMIT_PER_SECOND", 5)

    admit_batch: int = _int("ADMIT_BATCH", 100)
    admit_interval_seconds: float = _float("ADMIT_INTERVAL_SECONDS", 1.0)
    admit_ttl_seconds: int = _int("ADMIT_TTL_SECONDS", 300)

    # Naive mode only: artificial latency between "check" and "write".
    naive_delay_ms: int = _int("NAIVE_DELAY_MS", 5)

    admin_enabled: bool = _flag("SEATRUSH_ADMIN")

    # --- accounts -----------------------------------------------------------
    secret: str = _env("SEATRUSH_SECRET", "dev-secret-change-me")  # keys the OTP hash
    otp_ttl_seconds: int = _int("OTP_TTL_SECONDS", 600)
    otp_max_attempts: int = _int("OTP_MAX_ATTEMPTS", 5)
    otp_resend_cooldown_seconds: int = _int("OTP_RESEND_COOLDOWN_SECONDS", 30)
    setpw_ttl_seconds: int = _int("SETPW_TTL_SECONDS", 900)
    session_ttl_seconds: int = _int("SESSION_TTL_SECONDS", 7 * 24 * 3600)
    login_max_failures: int = _int("LOGIN_MAX_FAILURES", 5)
    login_lock_seconds: int = _int("LOGIN_LOCK_SECONDS", 900)
    cookie_secure: bool = _flag("SEATRUSH_COOKIE_SECURE")  # set to 1 behind HTTPS

    # --- outgoing email: leave SMTP_HOST empty to print OTPs to the server console
    smtp_host: str = _env("SMTP_HOST", "")
    smtp_port: int = _int("SMTP_PORT", 587)
    smtp_user: str = _env("SMTP_USER", "")
    smtp_password: str = _env("SMTP_PASSWORD", "")
    smtp_from: str = _env("SMTP_FROM", "SeatRush <no-reply@seatrush.local>")
    # starttls (port 587, the usual one) | ssl (port 465) | none (local test servers only)
    smtp_security: str = _env("SMTP_SECURITY", "auto")

    # --- abuse limits for emailing codes (so nobody can use us to spam an inbox)
    otp_max_sends_per_hour: int = _int("OTP_MAX_SENDS_PER_HOUR", 5)          # per email address
    otp_max_sends_per_ip_hour: int = _int("OTP_MAX_SENDS_PER_IP_HOUR", 20)   # per client IP

    @property
    def atomic_holds(self) -> bool:
        return self.mode in ("atomic", "full")

    @property
    def rate_limit_enabled(self) -> bool:
        return self.mode == "full"

    @property
    def queue_enabled(self) -> bool:
        return self.mode == "full"


def get_settings() -> Settings:
    s = Settings()
    if s.mode not in ("naive", "atomic", "full"):
        raise ValueError(f"SEATRUSH_MODE must be naive|atomic|full, got {s.mode!r}")
    return s
