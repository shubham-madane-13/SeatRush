-- PostgreSQL is the source of truth for accounts and for "is this seat sold?".
CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    email         TEXT NOT NULL,
    first_name    TEXT NOT NULL,
    last_name     TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS users_email_unique ON users (lower(email));

-- one row per (show, seat); every show has its own inventory
CREATE TABLE IF NOT EXISTS seats (
    show_id TEXT NOT NULL,
    id      TEXT NOT NULL,                          -- e.g. 'M20'
    status  TEXT NOT NULL DEFAULT 'available'
            CHECK (status IN ('available', 'held', 'booked')),
    held_by TEXT,                                   -- only used by naive mode
    PRIMARY KEY (show_id, id)
);

CREATE TABLE IF NOT EXISTS bookings (
    id        BIGSERIAL PRIMARY KEY,
    order_id  TEXT NOT NULL,                        -- all seats of one purchase share it
    show_id   TEXT NOT NULL,
    seat_id   TEXT NOT NULL,
    user_id   TEXT NOT NULL,
    price     INTEGER NOT NULL,
    booked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (show_id, seat_id) REFERENCES seats(show_id, id)
);
CREATE INDEX IF NOT EXISTS bookings_user_idx ON bookings (user_id);
