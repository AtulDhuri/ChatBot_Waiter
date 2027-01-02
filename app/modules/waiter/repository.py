"""Waiter-specific persistence helpers.

The Waiter module reuses the shared menu, table, session and order tables.
Only table-service state (bill requested / clean / parcel) is waiter-owned.
"""
from __future__ import annotations

from typing import Any, Dict, List

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def is_parcel_key(table_key: str) -> bool:
    return table_key.startswith("P") and table_key[1:].isdigit()


def table_key(table_number: str, order_type: str = "dine_in") -> str:
    number = str(table_number)
    if order_type == "takeaway" and is_parcel_key(number):
        return number
    return "D" + number


def table_number_for_key(table_key_value: str) -> str:
    return table_key_value[1:] if table_key_value.startswith("D") else table_key_value


async def assigned_sections(
    db: AsyncSession, restaurant_id: int, user_id: int
) -> List[str]:
    rows = (await db.execute(
        text(
            "SELECT section FROM waiter_sections "
            "WHERE restaurant_id = :rid AND user_id = :uid ORDER BY section"
        ),
        {"rid": restaurant_id, "uid": user_id},
    )).scalars().all()
    return [str(row) for row in rows]


async def table_section(
    db: AsyncSession, restaurant_id: int, table_number: str
) -> str | None:
    row = (await db.execute(
        text(
            "SELECT zone FROM restaurant_tables "
            "WHERE restaurant_id = :rid AND table_number = :table"
        ),
        {"rid": restaurant_id, "table": table_number},
    )).scalar_one_or_none()
    return str(row) if row is not None else None


async def has_table_access(
    db: AsyncSession, restaurant_id: int, user_id: int, table_number: str
) -> bool:
    """True when the table exists and its zone is assigned to the waiter."""
    row = (await db.execute(
        text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM restaurant_tables rt
                JOIN waiter_sections ws
                  ON ws.restaurant_id = rt.restaurant_id
                 AND ws.section = rt.zone
                WHERE rt.restaurant_id = :rid
                  AND rt.table_number = :table
                  AND ws.user_id = :uid
            )
            """
        ),
        {"rid": restaurant_id, "uid": user_id, "table": table_number},
    )).scalar_one()
    return bool(row)


async def active_order_ids_by_table(
    db: AsyncSession, restaurant_id: int
) -> Dict[str, List[int]]:
    """``active_orders_for_table`` ids for every table, in one query."""
    rows = (await db.execute(
        text(
            "SELECT id, table_number FROM orders "
            "WHERE restaurant_id = :rid AND order_type <> 'room_service' "
            "AND closed_at IS NULL AND status <> 'cancelled'"
        ),
        {"rid": restaurant_id},
    )).all()
    result: Dict[str, List[int]] = {}
    for order_id, table_number in rows:
        result.setdefault(str(table_number), []).append(int(order_id))
    return result
async def list_states(
    db: AsyncSession, restaurant_id: int
) -> Dict[str, Dict[str, Any]]:
    rows = (await db.execute(
        text(
            "SELECT table_key, state, updated_at FROM waiter_table_states "
            "WHERE restaurant_id = :rid"
        ),
        {"rid": restaurant_id},
    )).mappings().all()
    result: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        key = row["table_key"]
        state = row["state"]
        if state == "clean":
            result[key] = {"clean": True}
        elif state == "bill":
            result[key] = {"bill": int(row["updated_at"].timestamp() * 1000)}
        else:
            result[key] = {"parcel": True}
    return result


async def list_lines(
    db: AsyncSession, restaurant_id: int
) -> List[Dict[str, Any]]:
    """Active order lines for table service, including served-but-unpaid ones."""
    rows = (await db.execute(
        text(
            """
            SELECT oi.id, oi.menu_item_id, oi.name, oi.price, oi.quantity,
                   oi.line_total, oi.instructions, oi.status, oi.item_type,
                   oi.created_at, o.table_number, o.order_type
            FROM order_items oi
            JOIN orders o ON o.id = oi.order_id
            WHERE oi.restaurant_id = :rid
              AND oi.status <> 'cancelled'
              AND o.closed_at IS NULL
              AND (
                    o.order_type = 'dine_in'
                    OR (o.order_type = 'takeaway' AND o.table_number ~ '^P[0-9]+$')
                  )
              AND (
                    o.created_at >= now() - interval '3 days'
                    OR oi.status <> 'served'
                    OR o.payment_status <> 'verified'
                  )
            ORDER BY oi.created_at ASC, oi.id ASC
            """
        ),
        {"rid": restaurant_id},
    )).mappings().all()
    return [dict(row) for row in rows]


async def active_orders_for_table(
    db: AsyncSession, restaurant_id: int, table_number: str
) -> List[Dict[str, Any]]:
    rows = (await db.execute(
        text(
            """
            SELECT id, order_no, session_id, total, status, payment_status,
                   created_at, closed_at
            FROM orders
            WHERE restaurant_id = :rid
              AND table_number = :table
              AND order_type <> 'room_service'
              AND closed_at IS NULL
              AND status <> 'cancelled'
            ORDER BY created_at ASC
            """
        ),
        {"rid": restaurant_id, "table": table_number},
    )).mappings().all()
    return [dict(row) for row in rows]


async def count_unserved_items(
    db: AsyncSession, restaurant_id: int, order_ids: List[int]
) -> int:
    if not order_ids:
        return 0
    row = (await db.execute(
        text(
            "SELECT count(*) FROM order_items "
            "WHERE restaurant_id = :rid AND order_id = ANY(:ids) "
            "AND status NOT IN ('served', 'cancelled')"
        ),
        {"rid": restaurant_id, "ids": order_ids},
    )).scalar_one()
    return int(row or 0)


async def set_state(
    db: AsyncSession,
    restaurant_id: int,
    table_key: str,
    state: str,
) -> None:
    await db.execute(
        text(
            """
            INSERT INTO waiter_table_states (restaurant_id, table_key, state)
            VALUES (:rid, :key, :state)
            ON CONFLICT (restaurant_id, table_key) DO UPDATE
                SET state = EXCLUDED.state, updated_at = now()
            """
        ),
        {"rid": restaurant_id, "key": table_key, "state": state},
    )


async def clear_state(
    db: AsyncSession, restaurant_id: int, table_key: str
) -> None:
    await db.execute(
        text(
            "DELETE FROM waiter_table_states "
            "WHERE restaurant_id = :rid AND table_key = :key"
        ),
        {"rid": restaurant_id, "key": table_key},
    )


async def next_parcel_number(
    db: AsyncSession, restaurant_id: int
) -> int:
    # Serialize number allocation across waiter devices.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key, :rid)"),
        {"key": 7426, "rid": restaurant_id},
    )
    row = (await db.execute(
        text(
            """
            SELECT COALESCE(MAX(CAST(substring(table_key from 2) AS INTEGER)), 0)
            FROM (
                SELECT table_key FROM waiter_table_states
                WHERE restaurant_id = :rid AND table_key ~ '^P[0-9]+$'
                UNION
                SELECT 'P' || table_number AS table_key FROM orders
                WHERE restaurant_id = :rid AND table_number ~ '^P[0-9]+$'
            ) AS used
            """
        ),
        {"rid": restaurant_id},
    )).scalar_one()
    return int(row or 0) + 1