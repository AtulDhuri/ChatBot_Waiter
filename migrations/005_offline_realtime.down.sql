-- Reverse 005: remove local PostgreSQL realtime triggers/function.
DROP TRIGGER IF EXISTS dineos_orders_notify ON orders;
DROP TRIGGER IF EXISTS dineos_order_items_notify ON order_items;
DROP TRIGGER IF EXISTS dineos_menu_items_notify ON menu_items;
DROP FUNCTION IF EXISTS dineos_notify_change();