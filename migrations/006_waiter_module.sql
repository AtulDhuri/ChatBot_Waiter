-- 006: Waiter table-service module.
--
-- Reuses the existing restaurant_tables/menu_items/session/order model and
-- adds only waiter-specific transient state plus the new staff role.

ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check
    CHECK (role IN ('admin', 'manager', 'kitchen', 'waiter', 'staff'));

CREATE TABLE IF NOT EXISTS waiter_table_states (
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    table_key     TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN ('bill', 'clean', 'parcel')),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (restaurant_id, table_key)
);
CREATE INDEX IF NOT EXISTS waiter_table_states_rid_idx
    ON waiter_table_states(restaurant_id);

-- Extend the local realtime payload with waiter table-state changes.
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
    ELSIF TG_TABLE_NAME = 'waiter_table_states' THEN
        rec := jsonb_build_object(
            'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
            'table_key', COALESCE(NEW.table_key, OLD.table_key),
            'state', COALESCE(NEW.state, OLD.state)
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

DROP TRIGGER IF EXISTS dineos_waiter_states_notify ON waiter_table_states;
CREATE TRIGGER dineos_waiter_states_notify
AFTER INSERT OR UPDATE OR DELETE ON waiter_table_states
FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();

-- Keep waiter table state in sync when the final order is settled outside
-- the waiter module (manager dashboard, customer payment confirmation).
CREATE OR REPLACE FUNCTION dineos_sync_waiter_table() RETURNS trigger AS $func$
DECLARE
    key text;
BEGIN
    IF NEW.payment_status = 'verified'
       AND NEW.status = 'served'
       AND (
            NEW.order_type = 'dine_in'
            OR (NEW.order_type = 'takeaway' AND NEW.table_number ~ '^P[0-9]+$')
       )
       AND NOT EXISTS (
            SELECT 1 FROM orders o
            WHERE o.restaurant_id = NEW.restaurant_id
              AND o.table_number = NEW.table_number
              AND o.id <> NEW.id
              AND o.closed_at IS NULL
              AND (o.payment_status <> 'verified' OR o.status <> 'served')
       )
    THEN
        key := CASE
            WHEN NEW.order_type = 'takeaway' AND NEW.table_number ~ '^P[0-9]+$'
                THEN NEW.table_number
            ELSE 'D' || NEW.table_number
        END;
        INSERT INTO waiter_table_states (restaurant_id, table_key, state)
        VALUES (NEW.restaurant_id, key, 'clean')
        ON CONFLICT (restaurant_id, table_key) DO UPDATE
            SET state = 'clean', updated_at = now();
    END IF;
    RETURN NEW;
END;
$func$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS dineos_orders_waiter_sync ON orders;
CREATE TRIGGER dineos_orders_waiter_sync
AFTER UPDATE OF payment_status, status ON orders
FOR EACH ROW
WHEN (NEW.payment_status = 'verified' AND NEW.status = 'served')
EXECUTE FUNCTION dineos_sync_waiter_table();

-- Optional cloud realtime publication, when running on Supabase.
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime')
       AND NOT EXISTS (
           SELECT 1 FROM pg_publication_tables
           WHERE pubname = 'supabase_realtime'
             AND schemaname = 'public'
             AND tablename = 'waiter_table_states'
       )
    THEN
        ALTER PUBLICATION supabase_realtime ADD TABLE public.waiter_table_states;
    END IF;
END $$;