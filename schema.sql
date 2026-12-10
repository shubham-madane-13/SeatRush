-- PostgreSQL is the source of truth for "is this seat sold?".
CREATE TABLE IF NOT EXISTS seats (
    id      TEXT PRIMARY KEY,                       -- e.g. 'A12'
    status  TEXT NOT NULL DEFAULT 'available'
            CHECK (status IN ('available', 'held', 'booked')),
    held_by TEXT                                    -- only used by naive mode
);

CREATE TABLE IF NOT EXISTS bookings (
    id        BIGSERIAL PRIMARY KEY,
    seat_id   TEXT NOT NULL REFERENCES seats(id),
    user_id   TEXT NOT NULL,
    booked_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
