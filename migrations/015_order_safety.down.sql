DROP TABLE IF EXISTS order_requests;
DROP TABLE IF EXISTS order_counters;
DELETE FROM schema_migrations WHERE version = '015_order_safety';
