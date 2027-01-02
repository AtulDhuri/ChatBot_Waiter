"""Waiter-owned table service, order taking, serving and settlement.

The UI is the picture waiter from static/waiter-simple.html. Data comes from
the same restaurant_tables, menu_items, sessions, orders and order_items used
by Customer, Kitchen and Manager.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.modules.waiter import repository as waiter_repo
from app.routes import invoice_routes
from app.routes.deps import check_cart_size, get_db, require_staff
from app.services import (billing, idempotency, invoicing, payments, pricing,
                          receipt_printing, tax_profile)
from app.services.auth import audit

router = APIRouter(tags=["waiter"])

NOTES = [
    ["Spicy", "🌶"],
    ["Extra spicy", "🌶🌶"],
    ["Mild", "🙂"],
    ["No onion", "🚫🧅"],
    ["No garlic", "🚫🧄"],
    ["Jain", "🌿"],
    ["Less oil", "💧"],
    ["Less sugar", "🚫🍬"],
    ["Pack", "📦"],
    ["Allergy: nuts", "⚠🥜", 1],
]

_CATEGORY_EMOJI = [
    (r"pizza", "🍕"),
    (r"burger", "🍔"),
    (r"soup|shorba", "🥣"),
    (r"salad", "🥗"),
    (r"bread|naan|roti|paratha", "🫓"),
    (r"rice|biryani|pulao", "🍛"),
    (r"noodle|chinese|manchurian|hakka", "🥡"),
    (r"drink|beverage|juice|coffee|tea|chai|lassi|bar", "🥤"),
    (r"sweet|dessert|ice ?cream|gulab", "🍨"),
    (r"starter|tikka|kebab|tandoor", "🍢"),
    (r"curry|gravy|dal|paneer|masala", "🍲"),
    (r"breakfast", "🍳"),
    (r"chicken|mutton|fish|prawn|meat", "🍗"),
]
_NON_VEG = re.compile(
    r"\b(chicken|mutton|fish|prawn|egg|kebab|meat|lamb|beef|pork|bacon|ham|"
    r"salami|tuna|salmon|crab|squid)\b",
    re.IGNORECASE,
)


def _require_waiter(principal: Dict[str, Any]) -> None:
    if principal.get("role") not in {"admin", "manager", "waiter"}:
        raise HTTPException(status_code=403, detail="Waiter access required.")


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "general"


def _emoji(*parts: Optional[str]) -> str:
    text_value = " ".join(p or "" for p in parts).lower()
    for pattern, emoji in _CATEGORY_EMOJI:
        if re.search(pattern, text_value):
            return emoji
    return "🍽️"


def _is_veg(name: str) -> bool:
    lowered = name.lower()
    if "veg" in lowered:
        return True
    return not bool(_NON_VEG.search(name))


def _table_parts(table_key: str) -> Tuple[str, str]:
    if waiter_repo.is_parcel_key(table_key):
        return table_key, "takeaway"
    if table_key.startswith("D") and len(table_key) > 1:
        return waiter_repo.table_number_for_key(table_key), "dine_in"
    raise HTTPException(status_code=422, detail="Invalid table key.")


async def _restaurant(db: AsyncSession, principal: Dict[str, Any]) -> Dict[str, Any]:
    rest = await repo.get_restaurant_by_id(db, int(principal["outletId"]))
    if rest is None:
        raise HTTPException(status_code=404, detail="Restaurant not found.")
    return rest


async def _require_table_access(
    db: AsyncSession,
    principal: Dict[str, Any],
    table_number: str,
    order_type: str,
) -> None:
    """Waiters may only act on tables in their assigned sections.

    Sections are the existing dining zones (AC, Non-AC, Outdoor, ...). Parcel
    orders are not tied to a section and remain available to all waiters.
    """
    if order_type in {"takeaway", "room_service"} or principal.get("role") in {"admin", "manager"}:
        return
    allowed = await waiter_repo.has_table_access(
        db,
        int(principal["outletId"]),
        int(principal["userId"]),
        str(table_number),
    )
    if not allowed:
        raise HTTPException(
            status_code=403,
            detail="This table is outside your assigned section.",
        )


async def _require_order_access(
    db: AsyncSession, principal: Dict[str, Any], order: Dict[str, Any]
) -> None:
    await _require_table_access(
        db,
        principal,
        str(order["table_number"]),
        order.get("order_type") or "dine_in",
    )


def _notes_text(notes: List[str]) -> str:
    clean = [" ".join(str(n).split())[:40] for n in notes if str(n).strip()]
    return ", ".join(clean[:10])


def _notes_list(instructions: Any) -> List[str]:
    if not instructions:
        return []
    return [part.strip() for part in str(instructions).split(",") if part.strip()]


async def _waiter_session(
    db: AsyncSession,
    restaurant_id: int,
    table_number: str,
    order_type: str,
    zone: Optional[str],
) -> str:
    row = (await db.execute(
        text(
            "SELECT id FROM sessions "
            "WHERE restaurant_id = :rid AND table_number = :table "
            "AND device_id = 'waiter-service' "
            "ORDER BY created_at DESC LIMIT 1"
        ),
        {"rid": restaurant_id, "table": table_number},
    )).mappings().first()

    if row:
        active = (await db.execute(
            text(
                "SELECT count(*) FROM orders "
                "WHERE session_id = :sid AND closed_at IS NULL"
            ),
            {"sid": row["id"]},
        )).scalar_one()
        total = (await db.execute(
            text("SELECT count(*) FROM orders WHERE session_id = :sid"),
            {"sid": row["id"]},
        )).scalar_one()
        if active or not total:
            await repo.touch_session(db, row["id"], 12 * 3600)
            return str(row["id"])

    session_id = uuid.uuid4().hex
    await repo.create_session(
        db,
        session_id,
        restaurant_id,
        table_number=table_number,
        customer_name="Parcel" if order_type == "takeaway" else None,
        order_type=order_type,
        zone=zone,
        device_id="waiter-service",
        ttl_seconds=12 * 3600,
    )
    return session_id


class WaiterOrderItem(BaseModel):
    menu_item_id: int
    quantity: int = Field(default=1, ge=1, le=99)
    notes: List[str] = []


class WaiterOrderCreate(BaseModel):
    table_key: str = Field(min_length=2, max_length=32)
    items: List[WaiterOrderItem] = Field(min_length=1, max_length=100)
    # Client-generated ID; resending the same ID returns the first order.
    request_id: Optional[str] = Field(default=None, min_length=8, max_length=64,
                                      pattern="^[A-Za-z0-9_-]+$")


class WaiterPayment(BaseModel):
    payment_method: str = Field(pattern="^(cash|upi|card)$")


@router.get("/waiter/bootstrap")
async def waiter_bootstrap(
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Everything the picture waiter needs in one round-trip."""
    _require_waiter(principal)
    rest = await _restaurant(db, principal)
    rid = int(rest["id"])

    menu_rows = await repo.get_menu_items(db, rid)
    table_rows = await repo.list_tables(db, rid)
    states = await waiter_repo.list_states(db, rid)
    raw_lines = await waiter_repo.list_lines(db, rid)

    role = principal.get("role")
    assigned_sections = (
        None
        if role in {"admin", "manager"}
        else set(await waiter_repo.assigned_sections(db, rid, int(principal["userId"])))
    )
    section_map: Dict[str, Dict[str, Any]] = {}
    allowed_line_keys = set()
    for row in table_rows:
        section = row.get("zone") or "Main"
        key = "D" + str(row["table_number"])
        is_assigned = assigned_sections is None or section in assigned_sections
        info = section_map.setdefault(
            section, {"name": section, "assigned": False, "tables": 0}
        )
        info["assigned"] = info["assigned"] or is_assigned
        info["tables"] += 1
        if is_assigned:
            allowed_line_keys.add(key)
    if assigned_sections is not None:
        raw_lines = [
            row for row in raw_lines
            if waiter_repo.is_parcel_key(str(row["table_number"]))
            or waiter_repo.table_key(row["table_number"], row["order_type"]) in allowed_line_keys
        ]

    # Menu and categories are derived from the restaurant's existing menu
    # mapping. No separate waiter menu is stored.
    categories: List[Dict[str, Any]] = []
    seen_categories = set()
    menu: List[Dict[str, Any]] = []
    popular_count = 0
    for row in menu_rows:
        category_name = row.get("category") or "General"
        cat_id = _slug(category_name)
        if cat_id not in seen_categories:
            seen_categories.add(cat_id)
            categories.append({
                "id": cat_id,
                "n": category_name,
                "e": _emoji(category_name, row.get("department")),
            })
        available = bool(row.get("available", True))
        top = available and popular_count < 8
        if top:
            popular_count += 1
        menu.append({
            "id": row["id"],
            "cat": cat_id,
            "e": _emoji(category_name, row.get("department"), row["name"]),
            "n": row["name"],
            "p": float(row["price"] or 0),
            "zp": {str(k): float(v) for k, v in (row.get("zone_prices") or {}).items()},
            "veg": _is_veg(row["name"]),
            "top": top,
            "ok": available,
        })
    categories.insert(0, {"id": "top", "n": "Popular", "e": "⭐"})

    lines: List[Dict[str, Any]] = []
    lines_by_table: Dict[str, List[Dict[str, Any]]] = {}
    amounts: Dict[str, float] = {}
    for row in raw_lines:
        key = waiter_repo.table_key(row["table_number"], row["order_type"])
        line = {
            "id": row["id"],
            "t": key,
            "d": row["menu_item_id"],
            "q": int(row["quantity"]),
            "notes": _notes_list(row.get("instructions")),
            "st": {
                "pending": "new",
                "accepted": "new",
                "preparing": "cook",
                "ready": "ready",
                "served": "served",
            }.get(row["status"], "new"),
            "at": int(row["created_at"].timestamp() * 1000),
            "p": float(row["price"]),
            "it": row.get("item_type") or "food",
        }
        lines.append(line)
        lines_by_table.setdefault(key, []).append(line)
        amounts[key] = amounts.get(key, 0.0) + float(row["line_total"])

    table_list = []
    for row in table_rows:
        section = row.get("zone") or "Main"
        key = "D" + str(row["table_number"])
        table_list.append({
            "key": key,
            "number": row["table_number"],
            "zone": row["zone"],
            "section": section,
            "assigned": (
                assigned_sections is None or section in assigned_sections
            ),
            "amount": round(amounts.get(key, 0.0), 2),
            "state": states.get(key, {}),
        })

    vpa, payee_name = await payments.outlet_upi(db, rest)
    upi_configured = payments.is_valid_vpa(vpa)
    bills: Dict[str, Dict[str, Any]] = {}
    rules = await tax_profile.rules_for(db, rid)
    order_ids = await waiter_repo.active_order_ids_by_table(db, rid)
    dues = await invoicing.amounts_due(
        db, rid,
        {key: order_ids.get(_table_parts(key)[0], []) for key in lines_by_table})
    for key, table_lines in lines_by_table.items():
        summary = billing.summarize([
            {
                "line_total": float(line["p"]) * int(line["q"]),
                "item_type": line["it"],
            }
            for line in table_lines
        ], rules)
        total = tax_profile.payable(summary["total"], rules)
        # Part payments and earlier collections reduce what is still owed.
        due = dues[key]
        paid = 0.0
        if due is not None:
            paid = max(round(total - float(due), 2), 0.0)
            total = float(due)
        bills[key] = {
            "paid": paid,
            "sub": summary["subtotal"],
            "cgst": round(summary["tax"] / 2, 2),
            "sgst": round(summary["tax"] - round(summary["tax"] / 2, 2), 2),
            "total": total,
            "upi_configured": upi_configured,
            "upi_uri": (
                payments.build_upi_uri(
                    payee_vpa=vpa,
                    payee_name=payee_name,
                    amount=total,
                    currency=settings.upi_currency,
                )
                if upi_configured and total > 0
                else ""
            ),
        }

    return {
        "categories": categories,
        "menu": menu,
        "notes": NOTES,
        "tableList": table_list,
        "sections": sorted(
            section_map.values(),
            key=lambda section: (not section["assigned"], section["name"]),
        ),
        "tables": states,
        "parcels": sorted(k for k in states if waiter_repo.is_parcel_key(k)),
        "lines": lines,
        "bills": bills,
        "taxRates": billing.tax_rates(),
        "currency": settings.currency,
        "restaurant": {"id": rid, "name": rest.get("name") or ""},
    }


@router.post("/waiter/orders")
async def waiter_create_order(
    body: WaiterOrderCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    rest = await _restaurant(db, principal)
    rid = int(rest["id"])
    table_number, order_type = _table_parts(body.table_key)

    if order_type == "dine_in":
        tables = await repo.list_tables(db, rid)
        if table_number not in {str(t["table_number"]) for t in tables}:
            raise HTTPException(status_code=404, detail="Unknown table.")
        zone = await repo.get_table_zone(db, rid, table_number)
    else:
        zone = None
        # Parcels are reserved through POST /waiter/parcels; create the state
        # lazily if an older client sends an order for a valid P-number.
        if not waiter_repo.is_parcel_key(table_number):
            raise HTTPException(status_code=422, detail="Invalid parcel number.")

    await _require_table_access(db, principal, table_number, order_type)
    check_cart_size([item.quantity for item in body.items])
    await repo.lock_table(db, rid, table_number)
    request_key = None
    if body.request_id:
        request_key = f"w:{principal.get('userId')}:{body.request_id}"
        previous = await idempotency.claim(
            db, rid, request_key, body.model_dump(include={"table_key", "items"}))
        if previous:
            return previous

    menu_rows = await repo.get_menu_items(db, rid)
    menu_by_id = {int(row["id"]): row for row in menu_rows}
    cart: List[Dict[str, Any]] = []
    for item in body.items:
        row = menu_by_id.get(int(item.menu_item_id))
        if row is None:
            raise HTTPException(status_code=404, detail="Menu item not found.")
        if not row.get("available", True):
            raise HTTPException(
                status_code=409,
                detail=f"{row['name']} is currently unavailable.",
            )
        cart.append({
            "menu_item_id": int(row["id"]),
            "name": row["name"],
            "price": float(
                pricing.resolve_zone_price(
                    {
                        "price": float(row["price"] or 0),
                        "zone_prices": row.get("zone_prices") or {},
                    },
                    zone,
                )
                or 0
            ),
            "quantity": int(item.quantity),
            "instructions": _notes_text(item.notes),
            "item_type": billing.classify_item(row.get("category"), row["name"]),
        })

    bill = billing.calculate_bill(cart, await tax_profile.rules_for(db, rid))
    for line, source in zip(bill["line_items"], cart):
        line["menu_item_id"] = source["menu_item_id"]
        line["item_type"] = source["item_type"]

    session_id = await _waiter_session(
        db, rid, table_number, order_type, zone
    )
    order = await repo.create_order(
        db,
        restaurant_id=rid,
        table_number=table_number,
        items=bill["line_items"],
        subtotal=bill["subtotal"],
        tax=bill["tax"],
        total=bill["total"],
        currency=bill["currency"],
        payment_status="unpaid",
        order_type=order_type,
        customer_name="Parcel" if order_type == "takeaway" else None,
        zone=zone,
        session_id=session_id,
        device_id="waiter-service",
        tax_breakdown={k: bill[k] for k in billing.KINDS},
    )

    # A new round supersedes a previous bill request; a clean table becomes
    # occupied again. Parcel reservations remain in place.
    await db.execute(
        text(
            "DELETE FROM waiter_table_states "
            "WHERE restaurant_id = :rid AND table_key = :key "
            "AND state IN ('bill', 'clean')"
        ),
        {"rid": rid, "key": body.table_key},
    )
    if order_type == "takeaway":
        await waiter_repo.set_state(db, rid, body.table_key, "parcel")

    await audit(
        db,
        "WAITER_ORDER_PLACED",
        user_id=principal.get("userId"),
        tenant_id=principal.get("tenantId"),
        detail={
            "order_id": order["id"],
            "table": table_number,
            "items": len(bill["line_items"]),
            "total": bill["total"],
        },
    )
    response = {
        "ok": True,
        "order_id": order["id"],
        "order_no": order["order_no"],
        "total": bill["total"],
        "items": order.get("order_items") or [],
    }
    if request_key:
        await idempotency.save(db, rid, request_key, jsonable_encoder(response))
    return response


@router.post("/waiter/orders/{order_id}/undo")
async def waiter_undo_order(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    await repo.lock_kitchen(db, int(principal["outletId"]))
    order = await repo.get_order(db, order_id)
    if order is None or int(order["restaurant_id"]) != int(principal["outletId"]):
        raise HTTPException(status_code=404, detail="Order not found.")
    await _require_order_access(db, principal, order)
    items = await repo.get_order_items(db, order_id)
    if any(it["status"] not in (repo.ITEM_PENDING, repo.ITEM_ACCEPTED) for it in items):
        raise HTTPException(
            status_code=409,
            detail="The kitchen has already started this order; it cannot be undone.",
        )
    await repo.cancel_all_order_items(
        db,
        order_id,
        cancelled_by=principal.get("userId"),
        cancelled_by_role=principal.get("role"),
        reason="waiter undo",
    )
    await repo.update_order_status(db, order_id, "cancelled")
    return {"ok": True}


@router.post("/waiter/items/{item_id}/served")
async def waiter_mark_served(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    await repo.lock_kitchen(db, int(principal["outletId"]))
    item = await repo.get_order_item(db, item_id)
    if item is None or int(item["restaurant_id"]) != int(principal["outletId"]):
        raise HTTPException(status_code=404, detail="Order item not found.")
    order = await repo.get_order(db, int(item["order_id"]))
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    await _require_order_access(db, principal, order)
    updated = await repo.update_item_status(
        db,
        item_id,
        repo.ITEM_SERVED,
        changed_by=principal.get("userId"),
        changed_by_role=principal.get("role"),
        reason="waiter served",
        order_id=item["order_id"],
        restaurant_id=int(principal["outletId"]),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Order item not found.")
    return {"ok": True, "status": updated["status"]}


@router.post("/waiter/items/{item_id}/ready")
async def waiter_undo_served(
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Undo a just-served item back to ready (waiter toast undo)."""
    _require_waiter(principal)
    rid = int(principal["outletId"])
    await repo.lock_kitchen(db, rid)
    item = await repo.get_order_item(db, item_id)
    if item is None or int(item["restaurant_id"]) != rid:
        raise HTTPException(status_code=404, detail="Order item not found.")
    order = await repo.get_order(db, int(item["order_id"]))
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    await _require_order_access(db, principal, order)
    row = (await db.execute(
        text(
            """
            UPDATE order_items
            SET previous_status = status, status = 'ready', updated_at = now()
            WHERE id = :id AND restaurant_id = :rid AND status = 'served'
            RETURNING order_id
            """
        ),
        {"id": item_id, "rid": rid},
    )).mappings().first()
    if row is None:
        raise HTTPException(status_code=409, detail="Item is not in a served state.")
    await db.execute(
        text(
            """
            INSERT INTO item_status_history
                (order_item_id, order_id, restaurant_id, from_status, to_status,
                 changed_by, changed_by_role, reason, metadata, created_at)
            SELECT id, order_id, restaurant_id, 'served', 'ready',
                   :uid, :role, 'waiter undo served', '{}'::jsonb, now()
            FROM order_items WHERE id = :id
            """
        ),
        {"id": item_id, "uid": principal.get("userId"), "role": principal.get("role")},
    )
    items = await repo.get_order_items(db, int(row["order_id"]))
    status = repo._compute_order_status([it["status"] for it in items])
    await repo.update_order_status(db, int(row["order_id"]), status)
    return {"ok": True, "status": "ready"}


@router.post("/waiter/parcels")
async def waiter_new_parcel(
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    rid = int(principal["outletId"])
    number = await waiter_repo.next_parcel_number(db, rid)
    key = f"P{number}"
    await waiter_repo.set_state(db, rid, key, "parcel")
    return {"ok": True, "key": key}


@router.post("/waiter/tables/{table_key}/bill")
async def waiter_request_bill(
    table_key: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    rid = int(principal["outletId"])
    table_number, order_type = _table_parts(table_key)
    await _require_table_access(db, principal, table_number, order_type)
    orders = await waiter_repo.active_orders_for_table(db, rid, table_number)
    if not orders:
        raise HTTPException(status_code=404, detail="No active order for this table.")
    if await waiter_repo.count_unserved_items(
        db, rid, [int(o["id"]) for o in orders]
    ):
        raise HTTPException(
            status_code=409,
            detail="Bill is available after all food is served.",
        )
    await waiter_repo.set_state(db, rid, table_key, "bill")
    return {"ok": True, "table_key": table_key}


@router.post("/waiter/tables/{table_key}/paid")
async def waiter_mark_paid(
    table_key: str,
    body: WaiterPayment,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    rid = int(principal["outletId"])
    table_number, _order_type = _table_parts(table_key)
    await _require_table_access(db, principal, table_number, _order_type)
    # Orders are read under the lock: food added meanwhile waits, and a second
    # "Paid" tap finds the orders already closed.
    await repo.lock_table(db, rid, table_number)
    orders = await waiter_repo.active_orders_for_table(db, rid, table_number)
    if not orders:
        raise HTTPException(status_code=404, detail="No active order for this table.")
    order_ids = [int(o["id"]) for o in orders]
    if await waiter_repo.count_unserved_items(db, rid, order_ids):
        raise HTTPException(
            status_code=409,
            detail="All food must be served before payment.",
        )

    # Orders already verified were collected earlier; do not count them again.
    due = [o for o in orders if o["payment_status"] != "verified"]
    total = round(sum(float(o["total"]) for o in due), 2)
    settled = await invoicing.settle_orders(
        db, rid, [int(o["id"]) for o in due], body.payment_method, principal)
    if settled is not None:
        total = float(settled["collected"])
    await db.execute(
        text(
            """
            UPDATE orders
            SET payment_status = 'verified',
                status = 'served',
                closed_at = now(),
                updated_at = now()
            WHERE id = ANY(:ids)
            """
        ),
        {"ids": order_ids},
    )
    for session_id in {o.get("session_id") for o in orders if o.get("session_id")}:
        await repo.end_session(db, session_id)
    await waiter_repo.set_state(db, rid, table_key, "clean")
    await audit(
        db,
        "WAITER_PAYMENT",
        user_id=principal.get("userId"),
        tenant_id=principal.get("tenantId"),
        detail={
            "table": table_number,
            "method": body.payment_method,
            "total": total,
            "orders": order_ids,
        },
    )
    return {
        "ok": True,
        "order_no": orders[0]["order_no"],
        "order_ids": order_ids,
        "total": total,
        "invoices": settled["invoices"] if settled else [],
    }


@router.post("/waiter/tables/{table_key}/clean")
async def waiter_mark_clean(
    table_key: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    rid = int(principal["outletId"])
    table_number, _order_type = _table_parts(table_key)
    await _require_table_access(db, principal, table_number, _order_type)
    await waiter_repo.clear_state(db, rid, table_key)
    return {"ok": True}


@router.get("/waiter/receipt", response_class=HTMLResponse)
async def waiter_settled_receipt(
    order_ids: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Official invoice of a table that has just been paid and closed."""
    _require_waiter(principal)
    rid = int(principal["outletId"])
    try:
        ids = sorted({int(v) for v in order_ids.split(",") if v})[:200]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Invalid order list.") from exc
    rows = (await db.execute(
        text("SELECT table_number, order_type FROM orders "
             "WHERE restaurant_id = :rid AND id = ANY(:ids) AND order_type <> 'room_service'"),
        {"rid": rid, "ids": ids},
    )).all()
    if not ids or len(rows) != len(ids):
        raise HTTPException(status_code=404, detail="Order not found.")
    for table_number, order_type in set((r[0], r[1]) for r in rows):
        await _require_table_access(db, principal, table_number, order_type)
    html = await invoice_routes.render_order_receipts(db, rid, ids)
    if html is None:
        raise HTTPException(status_code=409, detail="Invoicing is not configured.")
    return HTMLResponse(html)


class PrintOrders(BaseModel):
    order_ids: List[int] = Field(min_length=1, max_length=200)


@router.post("/waiter/print")
async def waiter_print_orders(
    body: PrintOrders,
    preview: bool = False,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Thermal print of a table that has just been paid and closed."""
    _require_waiter(principal)
    rid = int(principal["outletId"])
    ids = sorted(set(body.order_ids))
    rows = (await db.execute(
        text("SELECT table_number, order_type FROM orders "
             "WHERE restaurant_id = :rid AND id = ANY(:ids) AND order_type <> 'room_service'"),
        {"rid": rid, "ids": ids},
    )).all()
    if len(rows) != len(ids):
        raise HTTPException(status_code=404, detail="Order not found.")
    for table_number, order_type in set((r[0], r[1]) for r in rows):
        await _require_table_access(db, principal, table_number, order_type)
    return await receipt_printing.print_orders(db, rid, ids, principal.get("userId"), preview)


@router.post("/waiter/tables/{table_key}/print")
async def waiter_print_table(
    table_key: str,
    preview: bool = False,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    rid = int(principal["outletId"])
    table_number, order_type = _table_parts(table_key)
    await _require_table_access(db, principal, table_number, order_type)
    orders = await waiter_repo.active_orders_for_table(db, rid, table_number)
    if not orders:
        raise HTTPException(status_code=404, detail="No active order for this table.")
    return await receipt_printing.print_orders(
        db, rid, [int(o["id"]) for o in orders], principal.get("userId"), preview)


@router.get("/waiter/tables/{table_key}/receipt", response_class=HTMLResponse)
async def waiter_receipt(
    table_key: str,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_waiter(principal)
    rid = int(principal["outletId"])
    rest = await _restaurant(db, principal)
    table_number, _order_type = _table_parts(table_key)
    await _require_table_access(db, principal, table_number, _order_type)
    orders = await waiter_repo.active_orders_for_table(db, rid, table_number)
    if not orders:
        raise HTTPException(status_code=404, detail="No active order for this table.")
    html = await invoice_routes.render_order_receipts(db, rid, [int(o["id"]) for o in orders])
    if html is not None:
        return HTMLResponse(html)
    items: List[Dict[str, Any]] = []
    for order in orders:
        items.extend(await repo.get_order_items(db, int(order["id"])))
    summary = billing.summarize([
        {"line_total": float(it["line_total"]), "item_type": it.get("item_type") or "food"}
        for it in items
        if it["status"] != "cancelled"
    ])
    live = [it for it in items if it["status"] != "cancelled"]
    bill = {"line_items": live, **summary, "currency": settings.currency}
    html = billing.render_invoice_html(
        bill, table_number, rest.get("name") or settings.restaurant_name
    )
    return HTMLResponse(
        html.replace(
            "</body>",
            "<script>window.addEventListener('load',function(){window.print();});</script></body>",
        )
    )