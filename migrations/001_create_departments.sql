-- 001: Department master. Idempotent; safe to re-run.
CREATE TABLE IF NOT EXISTS departments (
    id            SERIAL PRIMARY KEY,
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,
    display_order INTEGER NOT NULL DEFAULT 0,
    is_active     BOOLEAN NOT NULL DEFAULT true,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS departments_rid_name_idx ON departments(restaurant_id, lower(name));
CREATE INDEX IF NOT EXISTS departments_rid_order_idx ON departments(restaurant_id, display_order);
ALTER TABLE departments ENABLE ROW LEVEL SECURITY;
