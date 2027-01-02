"""Kitchen-owned order queue and item lifecycle endpoints.

The customer app never imports this router. Manager has its own order routes
for payment and cancellation, so neither staff module depends on the other's
HTTP surface.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.modules.order_common import (
    fetch_order,
    require_tenant,
    to_order_item,
    to_order_with_items,
)
from app.routes.deps import get_db, require_staff, tenant_matches
from app.schemas import (
    CloseTableRequest,
    CloseTableResponse,
    ItemCancelRequest,
    ItemQuantityRequest,
    ItemStatusUpdate,
    OrderItem,
    OrderWithItems,
)
from app.services import billing
from app.services.auth import audit
from app.services.department_icons import icon_for_department
from app.services.payment_modes import is_postpaid

router = APIRouter(tags=["kitchen-orders"])


@router.get("/orders", response_model=list[OrderWithItems])
async def kitchen_orders(
    restaurant: str = "demo",
    active_only: bool = True,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Kitchen display feed: orders for an outlet (active by default)."""
    if _principal.get("role") == "kitchen":
        rest = await repo.get_restaurant_by_id(db, _principal["outletId"])
    else:
        rest = await repo.get_restaurant_by_slug(db, restaurant)
    if rest is None:
        return []
    if not tenant_matches(_principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    statuses = repo.ACTIVE_ORDER_STATUSES if active_only else None
    rows = await repo.list_orders(db, rest["id"], statuses)
    return [to_order_with_items(r) for r in rows]


@router.get("/order/{order_id}", response_model=OrderWithItems)
async def get_order_detail(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Full order with per-item rows, history and cancellations (staff)."""
    order = await fetch_order(db, order_id)
    require_tenant(_principal, order["restaurant_id"])
    return to_order_with_items(order)


@router.get("/order/{order_id}/items", response_model=List[Any])
async def list_order_items(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """All line items for an order (staff)."""
    order = await fetch_order(db, order_id)
    require_tenant(_principal, order["restaurant_id"])
    return await repo.get_order_items(db, order_id)


@router.patch("/order/{order_id}/items/{item_id}", response_model=OrderItem)
async def set_item_status(
    order_id: int,
    item_id: int,
    body: ItemStatusUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Chef/manager moves a single item to a new status."""
    rid = int(_principal["outletId"])
    require_tenant(_principal, rid)
    role = _principal.get("role")
    await repo.lock_kitchen(db, rid)
    updated = await repo.update_item_status(
        db, item_id, body.status,
        changed_by=_principal.get("userId"),
        changed_by_role=role,
        reason=body.reason,
        order_id=order_id,
        restaurant_id=rid,
    )
    if updated is None or int(updated["order_id"]) != int(order_id):
        raise HTTPException(status_code=404, detail="Order item not found.")
    if int(updated["restaurant_id"]) != rid:
        raise HTTPException(status_code=403, detail="Order is outside your tenant.")
    if updated["status"] in repo.TERMINAL_ITEM_STATUSES and updated["status"] != body.status:
        raise HTTPException(
            status_code=409,
            detail=f"Item already {updated['status']} and cannot be changed.",
        )

    if body.status == repo.ITEM_READY:
        try:
            await _notify_item_ready(db, order_id, item_id, _principal)
        except Exception:
            pass

    return to_order_item(updated)


@router.post("/order/{order_id}/items/{item_id}/cancel", response_model=OrderItem)
async def cancel_order_item(
    order_id: int,
    item_id: int,
    body: ItemCancelRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Staff cancels a single item while it is pending or accepted."""
    await repo.lock_kitchen(db, int(_principal["outletId"]))
    item = await fetch_order(db, order_id)
    require_tenant(_principal, item["restaurant_id"])

    target = next((it for it in (item.get("order_items") or []) if it["id"] == item_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Order item not found.")
    if target["status"] not in (repo.ITEM_PENDING, repo.ITEM_ACCEPTED):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot cancel '{target['name']}': it is already "
                f"{target['status']}. Cancellation is only allowed while an "
                "item is pending or accepted."
            ),
        )

    policy = await repo.get_refund_policy(db, item["restaurant_id"])
    payment_mode = (await repo.get_restaurant_by_id(db, item["restaurant_id"]) or {}).get(
        "payment_mode", "prepaid"
    )
    postpaid = is_postpaid(payment_mode)
    refund_required = bool(policy.get("prepaid_full_refund")) and not postpaid
    refund_amount = float(target["line_total"]) if refund_required else 0.0
    refund_policy = policy.get("mode", "proportional")

    updated = await repo.cancel_item(
        db, item_id,
        cancelled_by=_principal.get("userId"),
        cancelled_by_role=_principal.get("role"),
        reason=body.reason or "customer cancelled",
        refund_required=refund_required,
        refund_amount=refund_amount,
        refund_policy=refund_policy,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Order item not found.")
    return to_order_item(updated)


@router.post("/order/{order_id}/items/{item_id}/quantity", response_model=OrderItem)
async def reduce_order_item_quantity(
    order_id: int,
    item_id: int,
    body: ItemQuantityRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Reduce an item's quantity. Reaching zero auto-cancels the item."""
    await repo.lock_kitchen(db, int(_principal["outletId"]))
    item = await fetch_order(db, order_id)
    require_tenant(_principal, item["restaurant_id"])

    target = next((it for it in (item.get("order_items") or []) if it["id"] == item_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Order item not found.")
    if target["status"] not in (repo.ITEM_PENDING, repo.ITEM_ACCEPTED):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot change quantity of '{target['name']}': it is already "
                f"{target['status']}."
            ),
        )

    updated = await repo.reduce_item_quantity(
        db, item_id, body.quantity,
        changed_by=_principal.get("userId"),
        changed_by_role=_principal.get("role"),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Order item not found.")
    return to_order_item(updated)


@router.get("/order/{order_id}/items/{item_id}/history", response_model=List[Any])
async def item_history(
    order_id: int,
    item_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Full audit trail for one item."""
    order = await fetch_order(db, order_id)
    require_tenant(_principal, order["restaurant_id"])
    return await repo.get_item_status_history(db, item_id)


@router.get("/order/{order_id}/cancellations", response_model=List[Any])
async def order_cancellations(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Cancellation and refund records for an order."""
    order = await fetch_order(db, order_id)
    require_tenant(_principal, order["restaurant_id"])
    return await repo.get_item_cancellations(db, order_id)


@router.post("/order/{order_id}/cancel", response_model=OrderWithItems)
async def cancel_order_endpoint(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Cancel every non-terminal item in an order (kitchen or manager)."""
    await repo.lock_kitchen(db, int(_principal["outletId"]))
    order = await fetch_order(db, order_id)
    require_tenant(_principal, order["restaurant_id"])
    allowed = (repo.ITEM_PENDING, repo.ITEM_ACCEPTED, repo.ITEM_PREPARING, repo.ITEM_READY)
    if _principal.get("role") in {"admin", "manager"}:
        allowed += (repo.ITEM_SERVED,)
    elif any(it["status"] == repo.ITEM_SERVED for it in (order.get("order_items") or [])):
        raise HTTPException(
            status_code=409, detail="Food has been served. Ask a manager to cancel this order.")
    count = await repo.cancel_all_order_items(
        db, order_id,
        cancelled_by=_principal.get("userId"),
        cancelled_by_role=_principal.get("role"),
        reason="order cancelled",
        allowed=allowed,
    )
    if count == 0:
        raise HTTPException(status_code=409, detail="The order is already cancelled.")
    updated = await repo.get_order(db, order_id)
    return to_order_with_items(updated)


@router.post("/close-table", response_model=CloseTableResponse)
async def close_table(
    body: CloseTableRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Manual override: force-close all active dine-in orders for a table."""
    rest = await repo.get_restaurant_by_slug(db, body.restaurant)
    if rest is None:
        raise HTTPException(status_code=404, detail="Unknown restaurant.")
    if not tenant_matches(_principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    n = await repo.close_table(db, rest["id"], body.table_number)
    return CloseTableResponse(table_number=body.table_number, closed=n)


@router.get("/kitchen/departments")
async def kitchen_departments(
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Department names and icons for the picture KOT tiles."""
    rid = int(_principal["outletId"])
    rows = await repo.list_departments(db, rid, include_inactive=False)
    departments = [
        {
            "name": row["name"],
            "icon": row.get("icon") or icon_for_department(row["name"]),
        }
        for row in rows
    ]
    seen = {row["name"] for row in departments}
    # Departments that exist only on menu items still get a tile.
    active_items = await repo.get_order_items_by_status(
        db, rid, repo.KITCHEN_ACTIVE_ITEM_STATUSES
    )
    for item in active_items:
        name = item.get("department") or "General"
        if name not in seen:
            seen.add(name)
            departments.append({"name": name, "icon": icon_for_department(name)})
    menu_departments = (await db.execute(
        text(
            "SELECT DISTINCT COALESCE(NULLIF(btrim(department), ''), "
            "NULLIF(btrim(category), ''), 'General') AS name "
            "FROM menu_items WHERE restaurant_id = :rid ORDER BY name"
        ),
        {"rid": rid},
    )).scalars().all()
    for name in menu_departments:
        if name not in seen:
            seen.add(name)
            departments.append({"name": name, "icon": icon_for_department(name)})
    return {"departments": departments}


@router.get("/kitchen/items", response_model=List[Dict[str, Any]])
async def kitchen_items(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """All active (prep-relevant) order items across the outlet, for the KOT."""
    if _principal.get("role") == "kitchen":
        rest = await repo.get_restaurant_by_id(db, _principal["outletId"])
    else:
        rest = await repo.get_restaurant_by_slug(db, restaurant)
    if rest is None:
        return []
    if not tenant_matches(_principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    rows = await repo.get_order_items_by_status(
        db, rest["id"], repo.KITCHEN_ACTIVE_ITEM_STATUSES
    )
    for row in rows:
        row["department_icon"] = icon_for_department(row.get("department"))
    return rows


@router.get("/kitchen/production", response_model=Dict[str, Any])
async def kitchen_production(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Production View (read-only): active quantities per dish, by department."""
    if _principal.get("role") == "kitchen":
        rest = await repo.get_restaurant_by_id(db, _principal["outletId"])
    else:
        rest = await repo.get_restaurant_by_slug(db, restaurant)
    if rest is None:
        return {"departments": [], "total_quantity": 0}
    if not tenant_matches(_principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    return await repo.get_production_summary(db, rest["id"])


class BulkItemStatusUpdate(BaseModel):
    item_ids: List[int] = Field(min_length=1, max_length=200)
    status: str = Field(pattern="^(accepted|preparing|ready|served)$")
    reason: Optional[str] = Field(default=None, max_length=200)


@router.post("/kitchen/items/status", response_model=Dict[str, Any])
async def kitchen_bulk_item_status(
    body: BulkItemStatusUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Move many items in one atomic request (KOT 'all' buttons)."""
    if _principal.get("role") not in {"admin", "manager", "kitchen"}:
        raise HTTPException(status_code=403, detail="Kitchen access required.")
    rid = int(_principal["outletId"])
    await repo.lock_kitchen(db, rid)
    updated = await repo.bulk_update_item_status(
        db, rid, body.item_ids, body.status,
        changed_by=_principal.get("userId"),
        changed_by_role=_principal.get("role"),
        reason=body.reason,
    )
    if body.status == repo.ITEM_READY:
        for u in updated:
            try:
                await _notify_item_ready(db, u["order_id"], u["id"], _principal)
            except Exception:
                pass
    return {"updated": [to_order_item(u).model_dump() for u in updated]}


class ReadyInventoryUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    quantity: int = Field(ge=-999, le=999)


@router.post("/kitchen/ready", response_model=Dict[str, Any])
async def kitchen_mark_ready(
    body: ReadyInventoryUpdate,
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Ready inventory: e.g. 'Ready 5 Chicken Soup'. Tracking only."""
    if body.quantity == 0:
        raise HTTPException(status_code=422, detail="Quantity must not be zero.")
    if _principal.get("role") == "kitchen":
        rest = await repo.get_restaurant_by_id(db, _principal["outletId"])
    else:
        rest = await repo.get_restaurant_by_slug(db, restaurant)
    if rest is None:
        raise HTTPException(status_code=404, detail="Unknown restaurant.")
    if not tenant_matches(_principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    result = await repo.adjust_ready_inventory(db, rest["id"], body.name, body.quantity)
    if result is None:
        raise HTTPException(status_code=404, detail="Dish not found on the menu.")
    return result


async def _notify_item_ready(
    db: AsyncSession, order_id: int, item_id: int, principal: Dict[str, Any]
) -> None:
    """Record an item-ready notification event (waiter alert)."""
    await audit(
        db,
        "ITEM_READY",
        user_id=principal.get("userId"),
        tenant_id=principal.get("tenantId"),
        detail={
            "order_id": order_id,
            "order_item_id": item_id,
            "action": "item_ready_notify_waiter",
        },
    )