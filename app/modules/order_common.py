"""Shared order representations and lookup helpers.

This module contains no routes. Customer, Kitchen and Manager can therefore
evolve their HTTP surfaces without importing one another's route modules.
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.routes.deps import tenant_matches
from app.schemas import Order, OrderItem, OrderWithItems

CUSTOMER_STATUS = {
    "new": "Placed",
    "accepted": "Accepted",
    "preparing": "Preparing",
    "ready": "Ready",
    "partially_served": "Partially Served",
    "served": "Served",
    "cancelled": "Cancelled",
}


def customer_status(internal: str) -> str:
    return CUSTOMER_STATUS.get(internal, "Placed")


async def fetch_order(db: AsyncSession, order_id: int) -> dict:
    order = await repo.get_order(db, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    return order


def require_tenant(principal: Dict[str, Any], restaurant_id: int) -> None:
    if not tenant_matches(principal, restaurant_id):
        raise HTTPException(status_code=403, detail="Order is outside your tenant.")


def session_id_from_token(token: str) -> str:
    return token.rpartition(".")[0]


def to_order_with_items(r: dict) -> OrderWithItems:
    return OrderWithItems(
        id=r["id"],
        order_no=r["order_no"],
        order_type=r.get("order_type", "dine_in"),
        table_number=r["table_number"],
        customer_name=r.get("customer_name"),
        zone=r.get("zone"),
        items=r["items"],
        subtotal=float(r["subtotal"]),
        tax=float(r["tax"]),
        total=float(r["total"]),
        currency=r["currency"] or settings.currency,
        status=(
            repo._compute_order_status(
                [it["status"] for it in (r.get("order_items") or [])]
            )
            if r.get("order_items")
            else r["status"]
        ),
        payment_status=r["payment_status"],
        created_at=r["created_at"].isoformat()
        if hasattr(r["created_at"], "isoformat")
        else r["created_at"],
        order_items=[
            {
                "id": it["id"],
                "order_id": it["order_id"],
                "restaurant_id": it["restaurant_id"],
                "menu_item_id": it.get("menu_item_id"),
                "name": it["name"],
                "price": float(it["price"]),
                "quantity": it["quantity"],
                "line_total": float(it["line_total"]),
                "instructions": it.get("instructions") or "",
                "serve_order": it.get("serve_order"),
                "status": it["status"],
                "previous_status": it.get("previous_status"),
                "cancelled_at": it.get("cancelled_at").isoformat()
                if it.get("cancelled_at") and hasattr(it["cancelled_at"], "isoformat")
                else it.get("cancelled_at"),
                "cancelled_by": it.get("cancelled_by"),
                "cancel_reason": it.get("cancel_reason"),
                "created_at": it["created_at"].isoformat()
                if hasattr(it["created_at"], "isoformat")
                else it["created_at"],
                "updated_at": it["updated_at"].isoformat()
                if hasattr(it["updated_at"], "isoformat")
                else it["updated_at"],
            }
            for it in (r.get("order_items") or [])
        ],
    )


def to_order_item(r: dict) -> OrderItem:
    return OrderItem(
        id=r["id"],
        order_id=r["order_id"],
        restaurant_id=r["restaurant_id"],
        menu_item_id=r.get("menu_item_id"),
        name=r["name"],
        price=float(r["price"]),
        quantity=r["quantity"],
        line_total=float(r["line_total"]),
        instructions=r.get("instructions") or "",
        serve_order=r.get("serve_order"),
        status=r["status"],
        previous_status=r.get("previous_status"),
        cancelled_at=r["cancelled_at"].isoformat()
        if r.get("cancelled_at") and hasattr(r["cancelled_at"], "isoformat")
        else r.get("cancelled_at"),
        cancelled_by=r.get("cancelled_by"),
        cancel_reason=r.get("cancel_reason"),
        created_at=r["created_at"].isoformat()
        if hasattr(r["created_at"], "isoformat")
        else r["created_at"],
        updated_at=r["updated_at"].isoformat()
        if hasattr(r["updated_at"], "isoformat")
        else r["updated_at"],
    )


def to_order(r: dict) -> Order:
    return Order(
        id=r["id"],
        order_no=r["order_no"],
        order_type=r.get("order_type", "dine_in"),
        table_number=r["table_number"],
        customer_name=r.get("customer_name"),
        zone=r.get("zone"),
        items=r["items"],
        subtotal=float(r["subtotal"]),
        tax=float(r["tax"]),
        total=float(r["total"]),
        currency=r["currency"] or settings.currency,
        status=r["status"],
        payment_status=r["payment_status"],
        created_at=r["created_at"].isoformat()
        if hasattr(r["created_at"], "isoformat")
        else r["created_at"],
    )