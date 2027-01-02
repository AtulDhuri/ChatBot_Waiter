"""/pay — build a UPI display-payment deep link for the session's bill total.

This returns a UPI URI (and amount) the frontend renders as a QR. It is a
display payment: there is no gateway and no confirmation callback.
"""
from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.routes.deps import get_db, require_staff, resolve_cart, resolve_session, tenant_matches
from app.schemas import (
    PaymentModeInfo,
    PaymentModeUpdate,
    PayRequest,
    PayResponse,
    UpiInfo,
    UpiUpdate,
)
from app.services import billing, payments, tax_profile

router = APIRouter(prefix="/pay", tags=["pay"])
customer_router = APIRouter(prefix="/pay", tags=["customer-pay"])
staff_router = APIRouter(prefix="/pay", tags=["staff-pay"])


async def _own_restaurant(db: AsyncSession, slug: str, principal: Dict[str, Any]) -> Dict[str, Any]:
    """The caller's restaurant, for managers and admins only."""
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")
    rest = await repo.get_restaurant_by_slug(db, slug)
    if rest is None or not tenant_matches(principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    return rest


@staff_router.get("/upi", response_model=UpiInfo)
async def get_upi(restaurant: str = "demo", db: AsyncSession = Depends(get_db, scope="function"), response: Response = None,
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Return the UPI payee configured for a restaurant (admin convenience)."""
    rest = await _own_restaurant(db, restaurant, _principal)
    vpa, name = await payments.outlet_upi(db, rest)
    vpa, name = vpa or None, name or None
    if response:
        response.headers["Cache-Control"] = "private, max-age=30"
    return UpiInfo(
        restaurant=restaurant,
        upi_vpa=vpa,
        upi_name=name,
        configured=payments.is_valid_vpa(vpa),
    )


@staff_router.post("/upi", response_model=UpiInfo)
async def set_upi(
    body: UpiUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Set/update a restaurant's UPI payee without re-uploading the menu."""
    if not payments.is_valid_vpa(body.upi_vpa):
        raise HTTPException(
            status_code=400,
            detail="Invalid UPI ID. Expected format: name@bank",
        )
    existing = await repo.get_restaurant_by_slug(db, body.restaurant)
    if existing is None or not tenant_matches(_principal, existing["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    await repo.set_restaurant_upi(db, body.restaurant, body.upi_vpa, body.upi_name)
    return UpiInfo(
        restaurant=body.restaurant,
        upi_vpa=body.upi_vpa,
        upi_name=body.upi_name or None,
        configured=True,
    )


@staff_router.get("/mode", response_model=PaymentModeInfo)
async def get_payment_mode(
    restaurant: str = "demo", db: AsyncSession = Depends(get_db, scope="function"), response: Response = None,
    _principal: Dict[str, Any] = Depends(require_staff),
):
    rest = await _own_restaurant(db, restaurant, _principal)
    mode = (rest or {}).get("payment_mode") or "prepaid"
    if response:
        response.headers["Cache-Control"] = "private, max-age=30"
    return PaymentModeInfo(restaurant=restaurant, payment_mode=mode)


@staff_router.post("/mode", response_model=PaymentModeInfo)
async def set_payment_mode(
    body: PaymentModeUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    existing = await repo.get_restaurant_by_slug(db, body.restaurant)
    if existing is None or not tenant_matches(_principal, existing["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    await repo.set_restaurant_payment_mode(db, body.restaurant, body.payment_mode)
    return PaymentModeInfo(
        restaurant=body.restaurant, payment_mode=body.payment_mode
    )


@customer_router.post("", response_model=PayResponse)
async def pay(
    body: PayRequest, request: Request, db: AsyncSession = Depends(get_db, scope="function")
):
    row = await resolve_session(body.session_id, db, request)

    # Re-price against the stored menu; client prices are never trusted.
    cart, dropped = await resolve_cart(db, row, body.cart)
    if not cart:
        raise HTTPException(status_code=400, detail="Cart is empty.")

    rules = await tax_profile.rules_for(db, row["restaurant_id"])
    bill = billing.calculate_bill(cart, rules)
    amount = tax_profile.payable(bill["total"], rules)

    restaurant = await repo.get_restaurant_by_id(db, row["restaurant_id"])

    vpa, payee_name = await payments.outlet_upi(db, restaurant)
    payee_name = payee_name or (restaurant or {}).get("name") or settings.restaurant_name
    configured = payments.is_valid_vpa(vpa)
    # Build a human note that fits the order type.
    if (row.get("order_type") or "dine_in") == "takeaway":
        who = row.get("customer_name") or "Takeaway"
        note = f"{who} (Takeaway) - {payee_name}"
    else:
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
        dropped=dropped,
    )


# The combined app keeps the historical /pay surface. Standalone customer and
# staff apps mount only the router they own.
router.include_router(customer_router)
router.include_router(staff_router)