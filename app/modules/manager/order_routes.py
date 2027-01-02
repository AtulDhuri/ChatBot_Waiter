"""Manager-owned order operations.

Manager reads its order list through ``/manager/orders`` (defined in
``app.routes.manager_routes``) and mutates payment/cancellation through the
Manager routes below. It does not call Kitchen endpoints.
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.modules.order_common import fetch_order, require_tenant, to_order_with_items
from app.routes.deps import get_db, require_staff
from app.schemas import OrderStatusUpdate, OrderWithItems
from app.services import invoicing

router = APIRouter(tags=["manager-orders"])


def _require_manager(principal: Dict[str, Any]) -> None:
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")


async def _update_payment(
    order_id: int,
    body: OrderStatusUpdate,
    db: AsyncSession,
    principal: Dict[str, Any],
) -> OrderWithItems:
    _require_manager(principal)
    existing = await fetch_order(db, order_id)
    require_tenant(principal, existing["restaurant_id"])

    if body.payment_status == "verified" and existing["payment_status"] != "verified":
        await invoicing.settle_orders(
            db, existing["restaurant_id"], [order_id], body.payment_method or "", principal)
    elif body.payment_status and body.payment_status != "verified":
        # An invoiced order's money is changed by a reversal or refund entry.
        await invoicing.ensure_not_invoiced(db, order_id)

    if body.payment_status:
        await repo.update_order_payment(db, order_id, body.payment_status)

    sid = existing.get("session_id")
    if sid:
        can_close = await repo.session_orders_all_served_and_paid(db, sid)
        if can_close:
            await repo.close_session_orders(db, sid)
            await repo.end_session(db, sid)

    updated = await repo.get_order(db, order_id)
    return to_order_with_items(updated)


async def _cancel_order(
    order_id: int,
    db: AsyncSession,
    principal: Dict[str, Any],
) -> OrderWithItems:
    _require_manager(principal)
    await repo.lock_kitchen(db, int(principal["outletId"]))
    order = await fetch_order(db, order_id)
    require_tenant(principal, order["restaurant_id"])
    count = await repo.cancel_all_order_items(
        db, order_id,
        cancelled_by=principal.get("userId"),
        cancelled_by_role=principal.get("role"),
        reason="order cancelled",
        # A cancelled order is not billed at all, whatever the kitchen has done.
        allowed=(repo.ITEM_PENDING, repo.ITEM_ACCEPTED, repo.ITEM_PREPARING,
                 repo.ITEM_READY, repo.ITEM_SERVED),
    )
    if count == 0:
        raise HTTPException(status_code=409, detail="The order is already cancelled.")
    updated = await repo.get_order(db, order_id)
    return to_order_with_items(updated)


@router.get("/manager/orders/{order_id}", response_model=OrderWithItems)
async def manager_order_detail(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Manager-owned order detail; no dependency on the Kitchen API."""
    _require_manager(principal)
    order = await fetch_order(db, order_id)
    require_tenant(principal, order["restaurant_id"])
    return to_order_with_items(order)


@router.patch("/manager/orders/{order_id}/payment", response_model=OrderWithItems)
async def manager_update_payment(
    order_id: int,
    body: OrderStatusUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Verify or unverify an order's payment."""
    return await _update_payment(order_id, body, db, principal)


@router.post("/manager/orders/{order_id}/cancel", response_model=OrderWithItems)
async def manager_cancel_order(
    order_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Cancel every active item in an order from the Manager module."""
    return await _cancel_order(order_id, db, principal)


# Backward-compatible staff API used by existing integrations. The handler is
# owned by Manager, so the Manager app does not need to mount Kitchen routes.
@router.patch("/order/{order_id}", response_model=OrderWithItems)
async def update_order(
    order_id: int,
    body: OrderStatusUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Legacy payment-status update. Order status is derived from its items."""
    return await _update_payment(order_id, body, db, principal)