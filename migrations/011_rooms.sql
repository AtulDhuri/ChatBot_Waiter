-- Rooms v1: bookings own food orders; room numbers are delivery locations only.
CREATE TABLE IF NOT EXISTS room_bookings (
    id            SERIAL PRIMARY KEY,
    restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    booking_no    TEXT NOT NULL,
    guest_name    TEXT NOT NULL,
    phone         TEXT,
    check_in      DATE,
    check_out     DATE,
    status        TEXT NOT NULL DEFAULT 'OPEN'
                  CHECK (status IN ('OPEN', 'CLOSED', 'CANCELLED')),
    notes         TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (restaurant_id, booking_no)
);

CREATE INDEX IF NOT EXISTS room_bookings_restaurant_status_idx
    ON room_bookings (restaurant_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS room_booking_rooms (
    id          SERIAL PRIMARY KEY,
    booking_id  INTEGER NOT NULL REFERENCES room_bookings(id) ON DELETE CASCADE,
    room_number TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (booking_id, room_number)
);

CREATE INDEX IF NOT EXISTS room_booking_rooms_booking_idx
    ON room_booking_rooms (booking_id);

-- Room-service orders stay in the existing order/order_items pipeline so the
-- kitchen and reports need no parallel data model.
ALTER TABLE orders ADD COLUMN IF NOT EXISTS booking_id INTEGER
    REFERENCES room_bookings(id) ON DELETE SET NULL;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS room_number TEXT;
CREATE INDEX IF NOT EXISTS orders_booking_idx ON orders (booking_id)
    WHERE booking_id IS NOT NULL;
