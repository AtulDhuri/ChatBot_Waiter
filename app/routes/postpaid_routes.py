"""Postpaid table-bill and settlement endpoints.

Kitchen status and payment closure are intentionally separate: an order may be
served while the tab remains open until staff verifies the final bill payment.
"""
from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.routes.deps import get_db, require_staff, resolve_session, tenant_matches
from app.schemas import (
    PayResponse,
    PostpaidBillRequest,
    PostpaidBillResponse,
    PostpaidSettleRequest,
)
from app.config import settings
from app.services import billing, invoicing, payments, tax_profile
from app.services import sessions as sess
from app.services.payment_modes import is_postpaid

router = APIRouter(prefix="/postpaid", tags=["postpaid"])
customer_router = APIRouter(prefix="/postpaid", tags=["customer-postpaid"])
staff_router = APIRouter(prefix="/postpaid", tags=["staff-postpaid"])


@customer_router.post("/bill", response_model=PostpaidBillResponse)
async def get_postpaid_bill(
    body: PostpaidBillRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    row = await resolve_session(body.session_id, db, request)
    rest = await repo.get_restaurant_by_id(db, row["restaurant_id"])
    if not is_postpaid((rest or {}).get("payment_mode")):
        raise HTTPException(status_code=409, detail="This restaurant uses prepaid checkout.")

    orders = await repo.list_session_orders(db, row["id"])
    active = [o for o in orders if o.get("status") != "cancelled"]
    if not active:
        raise HTTPException(status_code=400, detail="There are no orders to bill.")

    # Food/beverage split from the live item rows so cancelled items are
    # excluded. The totals equal the sum of the stored order totals.
    item_rows = await repo.get_order_items_for_orders(db, [o["id"] for o in active])
    # Live rows, not the order-time snapshot: cancelled items are never listed.
    line_items = [
        {"name": it["name"], "price": float(it["price"]), "quantity": it["quantity"],
         "line_total": float(it["line_total"]), "item_type": it.get("item_type") or "food",
         "instructions": it.get("instructions") or ""}
        for rows in item_rows.values() for it in rows if it["status"] != "cancelled"
    ]
    rules = await tax_profile.rules_for(db, row["restaurant_id"])
    summary = billing.summarize(
        [it for rows in item_rows.values() for it in rows], rules
    )
    subtotal = summary["subtotal"]
    tax = summary["tax"]
    total = tax_profile.payable(summary["total"], rules)

    payment_status = "paid" if all(
        o.get("payment_status") == "verified" for o in active
    ) else "unpaid"
    return PostpaidBillResponse(
        table_number=row["table_number"],
        line_items=line_items,
        subtotal=subtotal,
        tax=tax,
        total=total,
        currency=active[0].get("currency") or "₹",
        tax_rate=summary["tax_rate"],
        food=summary["food"],
        beverage=summary["beverage"],
        alcohol=summary["alcohol"],
        payment_status=payment_status,
    )


@customer_router.post("/pay", response_model=PayResponse)
async def pay_postpaid_bill(
    body: PostpaidBillRequest,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Build the same display-only UPI QR as prepaid, using the open tab total."""
    row = await resolve_session(body.session_id, db, request)
    rest = await repo.get_restaurant_by_id(db, row["restaurant_id"])
    if not is_postpaid((rest or {}).get("payment_mode")):
        raise HTTPException(status_code=409, detail="This restaurant uses prepaid checkout.")

    orders = await repo.list_session_orders(db, row["id"])
    active = [o for o in orders if o.get("status") != "cancelled"]
    if not active:
        raise HTTPException(status_code=400, detail="There are no orders to pay.")

    item_rows = await repo.get_order_items_for_orders(db, [o["id"] for o in active])
    rules = await tax_profile.rules_for(db, row["restaurant_id"])
    amount = tax_profile.payable(billing.summarize(
        [it for rows in item_rows.values() for it in rows], rules
    )["total"], rules)
    due = await invoicing.amount_due(db, row["restaurant_id"], [o["id"] for o in active])
    if due is not None:
        amount = float(due)
    vpa, payee_name = await payments.outlet_upi(db, rest)
    payee_name = payee_name or (rest or {}).get("name") or settings.restaurant_name
    configured = payments.is_valid_vpa(vpa)
    note = f"Table {row['table_number']} - {payee_name}"
    upi_uri = (
        payments.build_upi_uri(
            payee_vpa=vpa,
            payee_name=payee_name,
            amount=amount,
            note=note,
            currency=settings.upi_currency,
        )
        if configured
        else ""
    )
    return PayResponse(
        table_number=row["table_number"],
        payee_name=payee_name,
        amount=amount,
        currency=settings.upi_currency,
        upi_uri=upi_uri,
        configured=configured,
        dropped=[],
    )


@staff_router.post("/settle")
async def settle_postpaid(
    body: PostpaidSettleRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Verify payment for a postpaid session and close it when served."""
    session_id = sess.verify(body.session_id)
    if session_id is None:
        raise HTTPException(status_code=401, detail="Invalid session token.")
    row = await repo.get_session_row(db, session_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Session not found.")
    rest = await repo.get_restaurant_by_slug(db, body.restaurant)
    if rest is None or rest["id"] != row["restaurant_id"] or not tenant_matches(_principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Session does not belong to this tenant.")
    if not is_postpaid(rest.get("payment_mode")):
        raise HTTPException(status_code=409, detail="This restaurant uses prepaid checkout.")

    # No order can be added to this table until the settlement commits.
    await repo.lock_table(db, rest["id"], row["table_number"])
    due = [
        o["id"] for o in await repo.list_session_orders(db, session_id)
        if o.get("status") != "cancelled" and o.get("payment_status") != "verified"
    ]
    settled = await invoicing.settle_orders(db, rest["id"], due, body.payment_method, _principal)
    await repo.mark_session_paid(db, session_id, due)
    changed = len(due)
    closed = await repo.session_orders_all_served_and_paid(db, session_id)
    if closed:
        await repo.close_session_orders(db, session_id)
        await repo.end_session(db, session_id)
    return {
        "session_id": body.session_id,
        "payment_method": body.payment_method,
        "orders_marked_paid": changed,
        "closed": closed,
        "invoices": settled["invoices"] if settled else [],
    }


# The combined app keeps the historical /postpaid surface. Standalone modules
# mount only customer billing or staff settlement.
router.include_router(customer_router)
router.include_router(staff_router)