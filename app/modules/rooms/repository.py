"""Database operations for booking-level room-service orders."""
from __future__ import annotations

from datetime import datetime, timezone as dt_timezone
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import invoicing


def _safe_tz(name: str):
    """Return (tzinfo, tz_name), falling back to UTC when tzdata is absent."""
    try:
        return ZoneInfo(name), name
    except Exception:
        return dt_timezone.utc, "UTC"


def _local_day(value, timezone: str = ""):
    """Calendar day for a timestamp, using system local time by default."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt_timezone.utc)
    if timezone:
        tz, _name = _safe_tz(timezone)
        return value.astimezone(tz).date().isoformat()
    return value.astimezone().date().isoformat()


async def create_booking(
    db: AsyncSession,
    restaurant_id: int,
    *,
    booking_no: str,
    guest_name: str,
    phone: Optional[str],
    check_in: Optional[str],
    check_out: Optional[str],
    check_in_at: Optional[object] = None,
    check_out_at: Optional[object] = None,
    notes: Optional[str] = None,
    rooms: Iterable[str] = (),
) -> Dict[str, Any]:
    row = (await db.execute(text("""
        INSERT INTO room_bookings
            (restaurant_id, booking_no, guest_name, phone, check_in, check_out,
             check_in_at, check_out_at, notes)
        VALUES (:rid, :no, :guest, :phone, :check_in, :check_out,
                :check_in_at, :check_out_at, :notes)
        RETURNING id, booking_no, guest_name, phone, check_in, check_out,
                  check_in_at, check_out_at, status, notes, created_at, updated_at
    """), {
        "rid": restaurant_id,
        "no": booking_no,
        "guest": guest_name,
        "phone": phone,
        "check_in": check_in,
        "check_out": check_out,
        "check_in_at": check_in_at,
        "check_out_at": check_out_at,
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


async def _dues(
    db: AsyncSession, restaurant_id: int, fallbacks: Dict[int, float]
) -> Dict[int, float]:
    """Outstanding amount per booking, allowing for part-paid invoices.

    ``fallbacks`` maps booking id to the unpaid order total, used when nothing
    is invoiced or paid yet.
    """
    if not fallbacks:
        return {}
    orders: Dict[int, List[int]] = {bid: [] for bid in fallbacks}
    for bid, order_id in (await db.execute(
        text("SELECT booking_id, id FROM orders WHERE booking_id = ANY(:ids) ORDER BY id"),
        {"ids": list(fallbacks)},
    )).all():
        orders[int(bid)].append(int(order_id))
    dues = await invoicing.amounts_due(db, restaurant_id, orders)
    return {bid: fallback if dues[bid] is None else float(dues[bid])
            for bid, fallback in fallbacks.items()}


async def list_bookings(db: AsyncSession, restaurant_id: int) -> List[Dict[str, Any]]:
    rows = (await db.execute(text("""
        SELECT id, booking_no, guest_name, phone, check_in, check_out,
               check_in_at, check_out_at, status, notes, created_at, updated_at,
               (status = 'OPEN' AND check_out_at IS NOT NULL AND check_out_at <= now()) AS checkout_overdue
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
    dues = await _dues(db, restaurant_id, {
        bid: float(totals_by_id[bid]["amount_due"]) if bid in totals_by_id else 0.0
        for bid in ids})
    for booking in bookings:
        bid = int(booking["id"])
        booking["rooms"] = by_booking.get(bid, [])
        row = totals_by_id.get(bid)
        booking["food_total"] = float(row["food_total"]) if row else 0.0
        booking["amount_due"] = dues[bid]
    return bookings


async def get_booking(db: AsyncSession, restaurant_id: int, booking_no: str) -> Optional[Dict[str, Any]]:
    row = (await db.execute(text("""
        SELECT id, booking_no, guest_name, phone, check_in, check_out,
               check_in_at, check_out_at, status, notes, created_at, updated_at,
               (status = 'OPEN' AND check_out_at IS NOT NULL AND check_out_at <= now()) AS checkout_overdue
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
    check_in_at: Optional[object] = None,
    check_out_at: Optional[object] = None,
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
        ("check_in_at", check_in_at),
        ("check_out_at", check_out_at),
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


async def active_order_lines(db: AsyncSession, restaurant_id: int) -> List[Dict[str, Any]]:
    """Active room-service items for waiter ready/serve notifications."""
    rows = (await db.execute(text("""
        SELECT oi.id, oi.order_id, oi.menu_item_id, oi.name, oi.price,
               oi.quantity, oi.instructions, oi.status, oi.created_at,
               o.booking_id, o.room_number, rb.booking_no
        FROM order_items oi
        JOIN orders o ON o.id = oi.order_id
        JOIN room_bookings rb ON rb.id = o.booking_id
        WHERE oi.restaurant_id = :rid
          AND oi.status NOT IN ('served', 'cancelled')
          AND rb.status = 'OPEN'
        ORDER BY oi.created_at, oi.id
    """), {"rid": restaurant_id})).mappings().all()
    return [dict(row) for row in rows]


async def booking_orders(db: AsyncSession, booking_id: int) -> List[Dict[str, Any]]:
    return [dict(row) for row in (await db.execute(text("""
        SELECT id, order_no, order_type, table_number, room_number,
               customer_name, status, payment_status, subtotal, tax, total,
               currency, created_at, items, booking_id,
               COALESCE((
                   SELECT json_agg(json_build_object(
                       'id', oi.id,
                       'menu_item_id', oi.menu_item_id,
                       'name', oi.name,
                       'quantity', oi.quantity,
                       'price', oi.price,
                       'instructions', oi.instructions,
                       'status', oi.status,
                       'created_at', oi.created_at
                   ) ORDER BY oi.id)
                   FROM order_items oi WHERE oi.order_id = orders.id
               ), '[]'::json) AS line_items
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
    food = float(row["food_total"])
    rid = (await db.execute(
        text("SELECT restaurant_id FROM room_bookings WHERE id = :id"), {"id": booking_id}
    )).scalar_one()
    due = (await _dues(db, rid, {booking_id: float(row["amount_due"])}))[booking_id]
    return {
        "food_total": food,
        "paid_total": max(round(food - due, 2), 0.0),
        "amount_due": due,
    }


async def checkout_alerts(db: AsyncSession, restaurant_id: int) -> List[Dict[str, Any]]:
    """Open bookings whose checkout time has passed, with unpaid food totals."""
    rows = (await db.execute(text("""
        SELECT rb.id, rb.booking_no, rb.guest_name, rb.check_out_at,
               COALESCE(array_agg(DISTINCT rbr.room_number)
                        FILTER (WHERE rbr.room_number IS NOT NULL), '{}') AS rooms,
               COALESCE(SUM(o.total) FILTER (WHERE o.status <> 'cancelled'), 0) AS food_total,
               COALESCE(SUM(o.total) FILTER (
                   WHERE o.status <> 'cancelled' AND o.payment_status <> 'verified'
               ), 0) AS amount_due,
               COUNT(o.id) FILTER (WHERE o.status <> 'cancelled') AS order_count
        FROM room_bookings rb
        LEFT JOIN room_booking_rooms rbr ON rbr.booking_id = rb.id
        LEFT JOIN orders o ON o.booking_id = rb.id
        WHERE rb.restaurant_id = :rid
          AND rb.status = 'OPEN'
          AND rb.check_out_at IS NOT NULL
          AND rb.check_out_at <= now()
        GROUP BY rb.id
        ORDER BY rb.check_out_at, rb.id
    """), {"rid": restaurant_id})).mappings().all()
    dues = await _dues(
        db, restaurant_id, {int(row["id"]): float(row["amount_due"]) for row in rows})
    return [
        {
            "id": int(row["id"]),
            "booking_no": row["booking_no"],
            "guest_name": row["guest_name"],
            "check_out_at": row["check_out_at"],
            "rooms": [str(room) for room in (row["rooms"] or [])],
            "food_total": float(row["food_total"]),
            "amount_due": dues[int(row["id"])],
            "order_count": int(row["order_count"]),
        }
        for row in rows
    ]


async def booking_daily_totals(
    db: AsyncSession, booking_id: int, timezone: str = "UTC"
) -> List[Dict[str, Any]]:
    """Food totals split by guest-facing calendar day."""
    _tz, tz_name = _safe_tz(timezone)
    rows = (await db.execute(text("""
        SELECT (created_at AT TIME ZONE :tz)::date AS day,
               COALESCE(SUM(total) FILTER (WHERE status <> 'cancelled'), 0) AS food_total,
               COALESCE(SUM(total) FILTER (
                   WHERE status <> 'cancelled' AND payment_status = 'verified'
               ), 0) AS paid_total,
               COALESCE(SUM(total) FILTER (
                   WHERE status <> 'cancelled' AND payment_status <> 'verified'
               ), 0) AS amount_due,
               COUNT(*) FILTER (WHERE status <> 'cancelled') AS order_count
        FROM orders
        WHERE booking_id = :bid
        GROUP BY (created_at AT TIME ZONE :tz)::date
        ORDER BY day
    """), {"bid": booking_id, "tz": tz_name})).mappings().all()
    return [
        {
            "date": row["day"].isoformat(),
            "food_total": float(row["food_total"]),
            "paid_total": float(row["paid_total"]),
            "amount_due": float(row["amount_due"]),
            "order_count": int(row["order_count"]),
        }
        for row in rows
    ]


async def booking_daily_bills(
    db: AsyncSession, booking_id: int, timezone: str = "UTC"
) -> List[Dict[str, Any]]:
    """Orders and totals grouped by guest-facing calendar day."""
    orders = await booking_orders(db, booking_id)
    groups: Dict[str, Dict[str, Any]] = {}
    for order in orders:
        day = _local_day(order.get("created_at"), timezone)
        group = groups.setdefault(day, {
            "date": day,
            "orders": [],
            "food_total": 0.0,
            "paid_total": 0.0,
            "amount_due": 0.0,
            "order_count": 0,
        })
        group["orders"].append(order)
        if order.get("status") == "cancelled":
            continue
        total = float(order.get("total") or 0)
        group["food_total"] += total
        group["order_count"] += 1
        if order.get("payment_status") == "verified":
            group["paid_total"] += total
        else:
            group["amount_due"] += total
    restaurant_id = (await db.execute(
        text("SELECT restaurant_id FROM room_bookings WHERE id = :id"), {"id": booking_id}
    )).scalar()
    dues = await invoicing.amounts_due(
        db, restaurant_id,
        {day: [int(o["id"]) for o in group["orders"]] for day, group in groups.items()})
    for day, group in groups.items():
        due = group["amount_due"] if dues[day] is None else float(dues[day])
        group["amount_due"] = due
        group["paid_total"] = max(round(group["food_total"] - due, 2), 0.0)
    return [groups[key] for key in sorted(groups)]
async def unpaid_order_ids(
    db: AsyncSession,
    booking_id: int,
    *,
    day: Optional[str] = None,
    timezone: str = "UTC",
) -> List[int]:
    """Unpaid orders of a booking, optionally only those of one local day."""
    rows = (await db.execute(text("""
        SELECT id, created_at FROM orders
        WHERE booking_id = :bid
          AND status <> 'cancelled'
          AND payment_status <> 'verified'
        ORDER BY id
    """), {"bid": booking_id})).mappings().all()
    return [
        int(row["id"]) for row in rows
        if not day or _local_day(row["created_at"], timezone) == day
    ]


async def mark_paid(db: AsyncSession, order_ids: List[int]) -> None:
    if not order_ids:
        return
    await db.execute(text("""
        UPDATE orders SET payment_status = 'verified', updated_at = now()
        WHERE id = ANY(:ids)
    """), {"ids": order_ids})
