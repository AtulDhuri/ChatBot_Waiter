-- When an order was marked paid, for collections by payment date.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;

-- Orders paid before this column existed: the latest invoice payment where
-- there is one, else when the order was closed, else when it was placed.
UPDATE orders o SET paid_at = COALESCE(
    (SELECT max(p.paid_at) FROM invoice_orders io
       JOIN invoice_payments p ON p.invoice_id = io.invoice_id AND p.kind = 'payment'
      WHERE io.order_id = o.id AND io.active),
    o.closed_at, o.created_at)
WHERE o.payment_status = 'verified' AND o.paid_at IS NULL;

-- Set here so every way of marking an order paid records the time.
CREATE OR REPLACE FUNCTION dineos_set_order_paid_at() RETURNS trigger AS $$
BEGIN
    IF NEW.payment_status IS DISTINCT FROM 'verified' THEN
        NEW.paid_at := NULL;
    ELSIF TG_OP = 'INSERT' OR OLD.payment_status IS DISTINCT FROM 'verified' THEN
        NEW.paid_at := now();
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS orders_paid_at ON orders;
CREATE TRIGGER orders_paid_at BEFORE INSERT OR UPDATE OF payment_status ON orders
    FOR EACH ROW EXECUTE FUNCTION dineos_set_order_paid_at();

CREATE INDEX IF NOT EXISTS orders_paid_at_idx ON orders (restaurant_id, paid_at) WHERE paid_at IS NOT NULL;
