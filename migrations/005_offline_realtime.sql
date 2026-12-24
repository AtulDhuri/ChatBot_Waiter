-- 005: Local PostgreSQL realtime for offline/IIS deployments.
--
-- Supabase Realtime is optional. These triggers publish small routing-only
-- payloads on the dineos_changes channel. Every module process LISTENs and
-- forwards a content-free refresh ping to its own SSE clients.

CREATE OR REPLACE FUNCTION dineos_notify_change() RETURNS trigger AS $func$
DECLARE
    rec jsonb;
BEGIN
    IF TG_TABLE_NAME = 'orders' THEN
        rec := jsonb_build_object(
            'id', COALESCE(NEW.id, OLD.id),
            'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
            'session_id', COALESCE(NEW.session_id, OLD.session_id),
            'status', COALESCE(NEW.status, OLD.status),
            'payment_status', COALESCE(NEW.payment_status, OLD.payment_status)
        );
    ELSIF TG_TABLE_NAME = 'order_items' THEN
        rec := jsonb_build_object(
            'id', COALESCE(NEW.id, OLD.id),
            'order_id', COALESCE(NEW.order_id, OLD.order_id),
            'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
            'status', COALESCE(NEW.status, OLD.status)
        );
    ELSIF TG_TABLE_NAME = 'menu_items' THEN
        rec := jsonb_build_object(
            'id', COALESCE(NEW.id, OLD.id),
            'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
            'available', COALESCE(NEW.available, OLD.available)
        );
    ELSE
        rec := '{}'::jsonb;
    END IF;
    PERFORM pg_notify(
        'dineos_changes',
        jsonb_build_object(
            'table', TG_TABLE_NAME,
            'type', TG_OP,
            'record', rec
        )::text
    );
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$func$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS dineos_orders_notify ON orders;
CREATE TRIGGER dineos_orders_notify
AFTER INSERT OR UPDATE OR DELETE ON orders
FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();

DROP TRIGGER IF EXISTS dineos_order_items_notify ON order_items;
CREATE TRIGGER dineos_order_items_notify
AFTER INSERT OR UPDATE OR DELETE ON order_items
FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();

DROP TRIGGER IF EXISTS dineos_menu_items_notify ON menu_items;
CREATE TRIGGER dineos_menu_items_notify
AFTER INSERT OR UPDATE OR DELETE ON menu_items
FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();