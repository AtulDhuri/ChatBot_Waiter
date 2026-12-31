-- Room bookings need check-in/out timestamps (not just dates) so managers
-- can be alerted when a guest's checkout time has passed and the food bill
-- still needs to be settled before the room is reused.
ALTER TABLE room_bookings ADD COLUMN IF NOT EXISTS check_in_at TIMESTAMPTZ;
ALTER TABLE room_bookings ADD COLUMN IF NOT EXISTS check_out_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS room_bookings_checkout_idx
    ON room_bookings (restaurant_id, status, check_out_at)
    WHERE check_out_at IS NOT NULL;
