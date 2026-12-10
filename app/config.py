"""All tunables in one place, read from environment variables."""
import os
from dataclasses import dataclass, field


# Each setting is read from the environment when Settings() is *built* (not at
# import time), so tests and scripts can change the environment first.
def _env(name: str, default: str):
    return field(default_factory=lambda: os.environ.get(name, default))


def _int(name: str, default: int):
    return field(default_factory=lambda: int(os.environ.get(name, default)))


def _float(name: str, default: float):
    return field(default_factory=lambda: float(os.environ.get(name, default)))


@dataclass(frozen=True)
class Settings:
    # naive  = Week 1: check-then-write, no protection (double-books on purpose)
    # atomic = Week 2: Redis SET NX holds + conditional DB update
    # full   = Week 3: atomic + rate limiter + waiting queue
    mode: str = _env("SEATRUSH_MODE", "full")

    database_url: str = _env("DATABASE_URL", "postgresql://seatrush:seatrush@localhost:5432/seatrush")
    redis_url: str = _env("REDIS_URL", "redis://localhost:6379/0")

    # Event: rows A.. x seats_per_row  (default 20 x 25 = 500 seats)
    rows: int = _int("SEATRUSH_ROWS", 20)
    seats_per_row: int = _int("SEATRUSH_SEATS_PER_ROW", 25)

    hold_ttl_seconds: int = _int("HOLD_TTL_SECONDS", 120)

    rate_limit_per_second: int = _int("RATE_LIMIT_PER_SECOND", 5)

    admit_batch: int = _int("ADMIT_BATCH", 100)
    admit_interval_seconds: float = _float("ADMIT_INTERVAL_SECONDS", 1.0)
    admit_ttl_seconds: int = _int("ADMIT_TTL_SECONDS", 300)

    # Naive mode only: artificial latency between "check" and "write" that
    # stands in for validation/pricing work, widening the race window.
    naive_delay_ms: int = _int("NAIVE_DELAY_MS", 5)

    admin_enabled: bool = field(default_factory=lambda: os.environ.get("SEATRUSH_ADMIN", "0") == "1")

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
