-- Per-outlet daily order number counter. The row lock taken by the upsert makes
-- simultaneous orders receive distinct numbers.
CREATE TABLE IF NOT EXISTS order_counters (
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    day           DATE    NOT NULL,
    last_no       INTEGER NOT NULL,
    PRIMARY KEY (restaurant_id, day)
);

-- Idempotency keys for order submission, so a repeated send returns the first
-- order instead of creating another.
CREATE TABLE IF NOT EXISTS order_requests (
    restaurant_id INTEGER     NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    request_key   TEXT        NOT NULL,
    request_hash  TEXT        NOT NULL,
    response      JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (restaurant_id, request_key)
);
