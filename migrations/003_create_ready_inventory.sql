-- 003: Ready inventory (cooked-and-ready quantity per dish). Idempotent.
CREATE TABLE IF NOT EXISTS ready_inventory (
    id            SERIAL PRIMARY KEY,
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    item_key      TEXT NOT NULL,
    name          TEXT NOT NULL,
    ready_qty     INTEGER NOT NULL DEFAULT 0 CHECK (ready_qty >= 0),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (restaurant_id, item_key)
);
ALTER TABLE ready_inventory ENABLE ROW LEVEL SECURITY;
