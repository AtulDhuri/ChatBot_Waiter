"""Customer-owned ordering endpoints.

This router is mounted by the customer app only. Staff order operations live
in the Kitchen and Manager modules and are not dependencies of this file.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.modules.order_common import (
    customer_status,
    session_id_from_token,
    to_order_item,
)
from app.routes.deps import (
    get_db,
    resolve_cart,
    resolve_session,
)
from app.schemas import (
    CartItem,
    MyOrder,
    MyOrdersResponse,
    OrderCreate,
    OrderItem,
    OrderParseRequest,
    OrderParseResponse,
    OrderPlaced,
)
from app.services import billing, idempotency, llm, tax_profile
from app.services import sessions as sess
from app.services.payment_modes import is_postpaid

router = APIRouter(tags=["customer-orders"])


@router.post("/order/parse", response_model=OrderParseResponse)
async def parse_order(
    body: OrderParseRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Interpret a free-text message into cart lines (gated LLM fallback)."""
    row = await resolve_session(body.session_id, db, request)

    lookup = await repo.get_price_lookup(db, row["restaurant_id"])
    if not lookup:
        return OrderParseResponse(items=[], understood=False, llm_used=False)

    menu_names = [v["name"] for v in lookup.values()]
    parsed = await llm.parse_order(body.text, menu_names)

    items: list[CartItem] = []
    for line in parsed:
        canonical = lookup.get(line["name"].strip().lower())
        if not canonical:
            continue
        items.append(
            CartItem(
                name=canonical["name"],
                price=float(canonical["price"]),
                quantity=line["quantity"],
            )
        )

    return OrderParseResponse(
        items=items,
        understood=bool(items),
        llm_used=settings.llm_enabled,
    )


@router.post("/order", response_model=OrderPlaced)
async def place_order(
    body: OrderCreate, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    """Snapshot the cart into a permanent order and queue it for the kitchen."""
    # Wait for any payment on this table first, then validate the session: a
    # settlement that just closed it makes this request start a new one.
    inner = sess.verify(body.session_id)
    known = await repo.get_session_row(db, inner) if inner else None
    if known:
        await repo.lock_table(db, known["restaurant_id"], known["table_number"])
    row = await resolve_session(body.session_id, db, request)
    request_key = None
    if body.request_id:
        # Scoped to the device so a retry after a new session still matches.
        request_key = f"c:{row.get('device_id') or row['id']}:{body.request_id}"
        previous = await idempotency.claim(
            db, row["restaurant_id"], request_key,
            body.model_dump(include={"cart", "order_type"}))
        if previous:
            return OrderPlaced(**previous)

    cart, _dropped = await resolve_cart(db, row, body.cart)
    if not cart:
        raise HTTPException(status_code=400, detail="Cart is empty.")

    bill = billing.calculate_bill(
        cart, await tax_profile.rules_for(db, row["restaurant_id"]))
    restaurant = await repo.get_restaurant_by_id(db, row["restaurant_id"])
    postpaid = is_postpaid((restaurant or {}).get("payment_mode"))
    payment_status = "unpaid" if postpaid else body.payment_status
    # Only staff can confirm that money arrived.
    if payment_status == "verified":
        payment_status = "paid_unverified"
    order_type = row.get("order_type") or body.order_type
    customer_name = row.get("customer_name")
    table_label = row["table_number"] if order_type == "dine_in" else "-"

    order = await repo.create_order(
        db,
        restaurant_id=row["restaurant_id"],
        table_number=table_label,
        items=bill["line_items"],
        subtotal=bill["subtotal"],
        tax=bill["tax"],
        total=bill["total"],
        currency=bill["currency"],
        payment_status=payment_status,
        order_type=order_type,
        customer_name=customer_name,
        zone=row.get("zone"),
        session_id=row["id"],
        device_id=row.get("device_id"),
        tax_breakdown={k: bill[k] for k in billing.KINDS},
    )
    await repo.update_cart(db, session_id_from_token(body.session_id), [])

    order_items_payload = [
        {
            "id": it["id"],
            "name": it["name"],
            "quantity": it["quantity"],
            "price": float(it["price"]),
            "line_total": float(it["line_total"]),
            "status": it["status"],
            "instructions": it.get("instructions") or "",
            "serve_order": it.get("serve_order"),
        }
        for it in (order.get("order_items") or [])
    ]

    placed = OrderPlaced(
        id=order["id"],
        order_no=order["order_no"],
        order_type=order["order_type"],
        customer_name=order.get("customer_name"),
        status=order["status"],
        payment_status=order["payment_status"],
        total=bill["total"],
        currency=bill["currency"],
        items=bill["line_items"],
        order_items=order_items_payload,
    )
    if request_key:
        await idempotency.save(db, row["restaurant_id"], request_key, placed.model_dump())
    return placed


@router.get("/my-orders", response_model=MyOrdersResponse)
async def my_orders(
    session_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Customer-facing: only orders placed in this session."""
    try:
        row = await resolve_session(session_id, db, request)
    except HTTPException as e:
        if e.status_code != 440:
            raise
        inner = sess.verify(session_id)
        row = await repo.get_session_row(db, inner) if inner else None
        if row is None:
            raise

    orders = await repo.list_session_orders(db, row["id"])
    all_terminal = await repo.session_orders_all_served_and_paid(db, row["id"])
    restaurant = await repo.get_restaurant_by_id(db, row["restaurant_id"])
    if all_terminal:
        await repo.close_session_orders(db, row["id"])
        await repo.end_session(db, row["id"])

    enriched: List[MyOrder] = []
    lifecycle_by_order = await repo.get_order_items_for_orders(
        db, [o["id"] for o in orders]
    )
    for o in orders:
        order_items = lifecycle_by_order.get(o["id"], [])
        internal_status = (
            repo._compute_order_status([it["status"] for it in order_items])
            if order_items
            else o["status"]
        )
        enriched.append(
            MyOrder(
                order_no=o["order_no"],
                order_type=o.get("order_type", "dine_in"),
                status=customer_status(internal_status),
                items=o["items"],
                total=float(o["total"]),
                currency=o["currency"] or settings.currency,
                created_at=o["created_at"].isoformat()
                if hasattr(o["created_at"], "isoformat")
                else o["created_at"],
                order_items=order_items,
            )
        )

    return MyOrdersResponse(
        orders=enriched,
        session_ended=all_terminal,
        payment_mode=((restaurant or {}).get("payment_mode") or "prepaid"),
        amount_due=sum(
            float(o["total"])
            for o in orders
            if o.get("status") != "cancelled" and o.get("payment_status") != "verified"
        ),
    )


class CustomerItemCancel(BaseModel):
    session_id: str
    reason: Optional[str] = Field(default=None, max_length=200)


@router.post("/my-order/items/{item_id}/cancel", response_model=OrderItem)
async def customer_cancel_order_item(
    item_id: int,
    body: CustomerItemCancel,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Customer cancels their own item while it is pending or accepted."""
    inner = sess.verify(body.session_id)
    known = await repo.get_session_row(db, inner) if inner else None
    if known:
        await repo.lock_kitchen(db, known["restaurant_id"])
    row = await resolve_session(body.session_id, db, request)
    item = await repo.get_order_item(db, item_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Order item not found.")
    order = await repo.get_order(db, item["order_id"])
    if order is None or order.get("session_id") != row["id"]:
        raise HTTPException(status_code=403, detail="Order item is not in your session.")
    if item["status"] not in (repo.ITEM_PENDING, repo.ITEM_ACCEPTED):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot cancel '{item['name']}': it is already {item['status']}. "
                "Cancellation is only allowed while an item is pending or accepted."
            ),
        )
    updated = await repo.cancel_item(
        db, item_id,
        cancelled_by=None, cancelled_by_role="customer",
        reason=body.reason or "customer cancelled",
        refund_required=False,
        refund_amount=0.0,
        refund_policy="proportional",
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Order item not found.")
    return to_order_item(updated)