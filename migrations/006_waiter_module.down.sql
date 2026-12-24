-- Reverse 006: remove waiter state and restore the previous role constraint.
DROP TRIGGER IF EXISTS dineos_orders_waiter_sync ON orders;
DROP FUNCTION IF EXISTS dineos_sync_waiter_table();
DROP TRIGGER IF EXISTS dineos_waiter_states_notify ON waiter_table_states;
DROP TABLE IF EXISTS waiter_table_states;
ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check
    CHECK (role IN ('admin', 'manager', 'kitchen', 'staff'));