DROP INDEX IF EXISTS orders_paid_at_idx;
DROP TRIGGER IF EXISTS orders_paid_at ON orders;
DROP FUNCTION IF EXISTS dineos_set_order_paid_at();
ALTER TABLE orders DROP COLUMN IF EXISTS paid_at;
DELETE FROM schema_migrations WHERE version = '016_order_paid_at';
