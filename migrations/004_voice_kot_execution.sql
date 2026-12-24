-- 004: Voice KOT execution (Phase 3).
--
-- 1. Partial quantity transitions. A KOT line stores one status for its whole
--    quantity. When a cook says "2 Chicken Soup ready" and a line has 3, the
--    line is split: the original row keeps the 1 that is still preparing and a
--    new row (same order, dish, price, created_at, serve_order) carries the 2
--    that become ready. UNIQUE (order_id, menu_item_id, name) forbids that
--    second row, so it is dropped. Nothing relied on it (no ON CONFLICT on
--    order_items); rows with menu_item_id NULL were never covered by it anyway.
--
-- 2. Idempotency. voice_command_executions remembers each confirmed voice
--    command by its execution id, so a repeated Confirm returns the first
--    result instead of moving more quantity.
--
-- Applied automatically at startup by app/db/database.py (same statements).
-- Reverse with 004_voice_kot_execution.down.sql.

ALTER TABLE order_items DROP CONSTRAINT IF EXISTS order_items_order_id_menu_item_id_name_key;

CREATE TABLE IF NOT EXISTS voice_command_executions (
    execution_id  TEXT PRIMARY KEY,
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    user_id       INTEGER,
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL,
    result        JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS voice_command_executions_rid_idx
    ON voice_command_executions (restaurant_id, created_at);
