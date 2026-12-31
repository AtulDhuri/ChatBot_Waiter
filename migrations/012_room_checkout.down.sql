DROP INDEX IF EXISTS room_bookings_checkout_idx;
ALTER TABLE room_bookings DROP COLUMN IF EXISTS check_out_at;
ALTER TABLE room_bookings DROP COLUMN IF EXISTS check_in_at;
