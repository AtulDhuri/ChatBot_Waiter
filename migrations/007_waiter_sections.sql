-- 007: Assign waiters to service sections (the existing dining zones).
--
-- A waiter may serve one or more sections. Existing waiters are backfilled
-- with every section so the migration does not lock them out; managers can
-- narrow those assignments in Staff Management.

CREATE TABLE IF NOT EXISTS waiter_sections (
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    section       TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, section)
);
CREATE INDEX IF NOT EXISTS waiter_sections_rid_idx
    ON waiter_sections(restaurant_id);

INSERT INTO waiter_sections (restaurant_id, user_id, section)
SELECT u.outlet_id, u.id, rt.zone
FROM users u
JOIN restaurant_tables rt ON rt.restaurant_id = u.outlet_id
WHERE u.role = 'waiter'
ON CONFLICT (user_id, section) DO NOTHING;