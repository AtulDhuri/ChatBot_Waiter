"""Database operations for booking-level room-service orders."""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def create_booking(
    db: AsyncSession,
    restaurant_id: int,
    *,
    booking_no: str,
    guest_name: str,
    phone: Optional[str],
    check_in: Optional[str],
    check_out: Optional[str],
    notes: Optional[str],
    rooms: Iterable[str],
) -> Dict[str, Any]:
    row = (await db.execute(text("""
        INSERT INTO room_bookings
            (restaurant_id, booking_no, guest_name, phone, check_in, check_out, notes)
        VALUES (:rid, :no, :guest, :phone, :check_in, :check_out, :notes)
        RETURNING id, booking_no, guest_name, phone, check_in, check_out,
                  status, notes, created_at, updated_at
    """), {
        "rid": restaurant_id,
        "no": booking_no,
        "guest": guest_name,
        "phone": phone,
        "check_in": check_in,
        "check_out": check_out,
        "notes": notes,
    })).mappings().first()
    booking = dict(row)
    booking["rooms"] = await set_rooms(db, int(booking["id"]), rooms)
    return booking


async def set_rooms(db: AsyncSession, booking_id: int, rooms: Iterable[str]) -> List[str]:
    clean = []
    for value in rooms:
        room = " ".join(str(value).split())[:32]
        if room and room not in clean:
            clean.append(room)
    await db.execute(text("DELETE FROM room_booking_rooms WHERE booking_id = :bid"), {"bid": booking_id})
    for room in clean:
        await db.execute(text(
            "INSERT INTO room_booking_rooms (booking_id, room_number) VALUES (:bid, :room)"
        ), {"bid": booking_id, "room": room})
    return clean


async def list_bookings(db: AsyncSession, restaurant_id: int) -> List[Dict[str, Any]]:
    rows = (await db.execute(text("""
        SELECT id, booking_no, guest_name, phone, check_in, check_out,
               status, notes, created_at, updated_at
        FROM room_bookings
        WHERE restaurant_id = :rid
        ORDER BY (status = 'OPEN') DESC, created_at DESC, id DESC
    """), {"rid": restaurant_id})).mappings().all()
    bookings = [dict(row) for row in rows]
    if not bookings:
        return []
    ids = [int(b["id"]) for b in bookings]
    rooms = (await db.execute(text("""
        SELECT booking_id, room_number FROM room_booking_rooms
        WHERE booking_id = ANY(:ids) ORDER BY id
    """), {"ids": ids})).mappings().all()
    by_booking: Dict[int, List[str]] = {}
    for row in rooms:
        by_booking.setdefault(int(row["booking_id"]), []).append(row["room_number"])
    totals = (await db.execute(text("""
        SELECT booking_id,
               COALESCE(SUM(total) FILTER (WHERE status <> 'cancelled'), 0) AS food_total,
               COALESCE(SUM(total) FILTER (
                   WHERE status <> 'cancelled' AND payment_status <> 'verified'
               ), 0) AS amount_due
        FROM orders
        WHERE booking_id = ANY(:ids)
        GROUP BY booking_id
    """), {"ids": ids})).mappings().all()
    totals_by_id = {int(row["booking_id"]): row for row in totals}
    for booking in bookings:
        bid = int(booking["id"])
        booking["rooms"] = by_booking.get(bid, [])
        row = totals_by_id.get(bid)
        booking["food_total"] = float(row["food_total"]) if row else 0.0
        booking["amount_due"] = float(row["amount_due"]) if row else 0.0
    return bookings


async def get_booking(db: AsyncSession, restaurant_id: int, booking_no: str) -> Optional[Dict[str, Any]]:
    row = (await db.execute(text("""
        SELECT id, booking_no, guest_name, phone, check_in, check_out,
               status, notes, created_at, updated_at
        FROM room_bookings
        WHERE restaurant_id = :rid AND lower(booking_no) = lower(:no)
    """), {"rid": restaurant_id, "no": booking_no})).mappings().first()
    if row is None:
        return None
    booking = dict(row)
    rooms = (await db.execute(text(
        "SELECT room_number FROM room_booking_rooms WHERE booking_id = :bid ORDER BY id"
    ), {"bid": booking["id"]})).scalars().all()
    booking["rooms"] = [str(room) for room in rooms]
    return booking


async def update_booking(
    db: AsyncSession,
    booking_id: int,
    *,
    guest_name: Optional[str] = None,
    phone: Optional[str] = None,
    check_in: Optional[str] = None,
    check_out: Optional[str] = None,
    notes: Optional[str] = None,
    status: Optional[str] = None,
    rooms: Optional[Iterable[str]] = None,
) -> None:
    sets = ["updated_at = now()"]
    params: Dict[str, Any] = {"bid": booking_id}
    for column, value in (
        ("guest_name", guest_name),
        ("phone", phone),
        ("check_in", check_in),
        ("check_out", check_out),
        ("notes", notes),
        ("status", status),
    ):
        if value is not None:
            sets.append(f"{column} = :{column}")
            params[column] = value
    await db.execute(text(
        f"UPDATE room_bookings SET {', '.join(sets)} WHERE id = :bid"
    ), params)
    if rooms is not None:
        await set_rooms(db, booking_id, rooms)


async def attach_order(
    db: AsyncSession, order_id: int, booking_id: int, room_number: str
) -> None:
    await db.execute(text("""
        UPDATE orders
        SET booking_id = :bid, room_number = :room, order_type = 'room_service'
        WHERE id = :oid
    """), {"bid": booking_id, "room": room_number, "oid": order_id})


async def booking_orders(db: AsyncSession, booking_id: int) -> List[Dict[str, Any]]:
    return [dict(row) for row in (await db.execute(text("""
        SELECT id, order_no, order_type, table_number, room_number,
               customer_name, status, payment_status, subtotal, tax, total,
               currency, created_at, items
        FROM orders
        WHERE booking_id = :bid
        ORDER BY created_at, id
    """), {"bid": booking_id})).mappings().all()]


async def booking_totals(db: AsyncSession, booking_id: int) -> Dict[str, float]:
    row = (await db.execute(text("""
        SELECT
            COALESCE(SUM(total) FILTER (WHERE status <> 'cancelled'), 0) AS food_total,
            COALESCE(SUM(total) FILTER (
                WHERE status <> 'cancelled' AND payment_status = 'verified'
            ), 0) AS paid_total,
            COALESCE(SUM(total) FILTER (
                WHERE status <> 'cancelled' AND payment_status <> 'verified'
            ), 0) AS amount_due
        FROM orders WHERE booking_id = :bid
    """), {"bid": booking_id})).mappings().first()
    return {
        "food_total": float(row["food_total"]),
        "paid_total": float(row["paid_total"]),
        "amount_due": float(row["amount_due"]),
    }


async def mark_paid(db: AsyncSession, booking_id: int) -> List[int]:
    rows = (await db.execute(text("""
        UPDATE orders SET payment_status = 'verified', updated_at = now()
        WHERE booking_id = :bid
          AND status <> 'cancelled'
          AND payment_status <> 'verified'
        RETURNING id
    """), {"bid": booking_id})).scalars().all()
    return [int(row) for row in rows]
