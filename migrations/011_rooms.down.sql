DROP INDEX IF EXISTS orders_booking_idx;
ALTER TABLE orders DROP COLUMN IF EXISTS booking_id;
ALTER TABLE orders DROP COLUMN IF EXISTS room_number;
DROP TABLE IF EXISTS room_booking_rooms;
DROP TABLE IF EXISTS room_bookings;
