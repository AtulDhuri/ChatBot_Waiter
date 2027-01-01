"""Subscription visibility (tenant admins) and renewal (platform operator).

There is no super-admin role in this app, so renewal is guarded by a shared
secret (``SUBSCRIPTION_ADMIN_KEY``) sent in the ``X-Admin-Key`` header. With
the key unset, ``/platform/*`` is disabled. When a payment gateway is added,
Online payments (Razorpay checkout, verify and webhook) are also served here;
the shared logic lives in ``app.services.subscription_billing``.
"""
from __future__ import annotations

import hmac
import json
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.routes.deps import get_db, require_staff_allow_expired
from app.services import subscription as svc
from app.services import subscription_billing as billing
from app.services import entitlements
from app.services.auth import audit

logger = logging.getLogger("waiter.billing")
router = APIRouter(tags=["subscription"])


# ---------------------------------------------------------------------------
# Tenant-facing (admin / manager of the tenant)
# ---------------------------------------------------------------------------

@router.get("/subscription/status")
async def my_subscription(
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Reachable even when expired, so the UI can show a renewal prompt."""
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")
    state = await svc.get_state(db, int(principal["tenantId"]), use_cache=False)
    if state is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    return {
        **state.to_dict(),
        "availablePlans": await svc.list_plans(db),
        "modules": await entitlements.enabled_modules(db, int(principal["tenantId"])),
        "history": await svc.get_history(db, int(principal["tenantId"]), limit=20),
    }


@router.get("/subscription/plans")
async def subscription_plans(
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")
    return {"plans": await svc.list_plans(db)}


@router.get("/subscription/modules")
async def subscription_modules(
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")
    tenant_id = int(principal["tenantId"])
    return {
        "enabled": await entitlements.enabled_modules(db, tenant_id),
        "locked": await entitlements.locked_modules(db, tenant_id),
        "modules": await entitlements.module_catalog(db),
        "dependencies": {
            child: sorted(parents)
            for child, parents in entitlements.MODULE_DEPENDENCIES.items()
        },
    }


class ModulesIn(BaseModel):
    enabled: list[str] = Field(default_factory=list)


@router.put("/subscription/modules")
async def update_subscription_modules(
    body: ModulesIn,
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    if principal.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only the restaurant admin can change modules.")
    tenant_id = int(principal["tenantId"])
    locked = await entitlements.locked_modules(db, tenant_id)
    current = await entitlements.get_modules(db, tenant_id, use_cache=False)
    changed = [c for c in locked if (c in body.enabled) != current[c]]
    if changed:
        names = ", ".join(entitlements.MODULE_NAMES[c] for c in changed)
        raise HTTPException(status_code=403, detail=f"{names}: managed by your provider.")
    try:
        values = await entitlements.set_modules(db, tenant_id, body.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await audit(db, "MODULES_UPDATED", tenant_id=tenant_id,
                detail={"enabled": [k for k, v in values.items() if v],
                        "by": principal.get("userId")})
    return {
        "enabled": [code for code in entitlements.MODULE_CODES if values.get(code)],
        "locked": locked,
        "modules": await entitlements.module_catalog(db),
        "dependencies": {
            child: sorted(parents)
            for child, parents in entitlements.MODULE_DEPENDENCIES.items()
        },
    }


class CheckoutIn(BaseModel):
    planCode: str = Field(min_length=1, max_length=32)


class VerifyIn(BaseModel):
    razorpay_order_id: str = Field(min_length=5, max_length=64)
    razorpay_payment_id: str = Field(min_length=5, max_length=64)
    razorpay_signature: str = Field(min_length=10, max_length=128)


def _require_admin(principal: Dict[str, Any]) -> None:
    if principal.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Only the restaurant admin can manage billing.")


@router.post("/subscription/checkout")
async def start_checkout(
    body: CheckoutIn,
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Create a Razorpay order for a plan. Works for expired tenants too."""
    _require_admin(principal)
    if not settings.online_payments_enabled:
        raise HTTPException(
            status_code=503,
            detail="Online payments are disabled in this offline deployment.",
        )
    try:
        order = await billing.create_order(db, int(principal["tenantId"]), body.planCode, principal.get("userId"))
    except LookupError:
        raise HTTPException(status_code=404, detail="Plan not found.")
    except billing.BillingError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    order["name"] = "DineOS subscription"
    return order


@router.post("/subscription/verify")
async def verify_checkout(
    body: VerifyIn,
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Called by the browser right after Checkout succeeds. The signature
    proves Razorpay confirmed this order/payment pair; the webhook may have
    already applied it, in which case this is a harmless no-op."""
    _require_admin(principal)
    if not settings.online_payments_enabled:
        raise HTTPException(
            status_code=503,
            detail="Online payments are disabled in this offline deployment.",
        )
    tenant_id = int(principal["tenantId"])
    if not billing.verify_checkout_signature(body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature):
        raise HTTPException(status_code=400, detail="Payment signature is invalid.")
    if await billing.get_order(db, tenant_id, body.razorpay_order_id) is None:
        raise HTTPException(status_code=404, detail="Order not found.")  # not this tenant's order
    result = await billing.apply_payment(
        db, order_id=body.razorpay_order_id, payment_id=body.razorpay_payment_id, source="razorpay:verify")
    return {"ok": True, **result}


@router.get("/subscription/orders/{order_id}")
async def order_status(
    order_id: str,
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Polled by the success/failure pages."""
    _require_admin(principal)
    order = await billing.get_order(db, int(principal["tenantId"]), order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found.")
    return order


@router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    """Razorpay -> us. Public endpoint, authenticated only by the HMAC signature.

    Status codes matter because Razorpay retries non-2xx responses:
    400 bad signature (never retried usefully), 503 not configured,
    200 for every validly signed event, including ones we ignore,
    500 (via an exception) if our DB fails, so Razorpay retries later.
    """
    if not settings.online_payments_enabled:
        raise HTTPException(status_code=503, detail="Online payments are disabled.")
    if not settings.razorpay_webhook_secret:
        raise HTTPException(status_code=503, detail="Webhook secret is not configured.")
    raw = await request.body()
    if not billing.verify_webhook_signature(raw, request.headers.get("x-razorpay-signature")):
        raise HTTPException(status_code=400, detail="Invalid signature.")
    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON.")

    name = event.get("event", "")
    payload = event.get("payload") or {}
    payment = (payload.get("payment") or {}).get("entity") or {}
    order_entity = (payload.get("order") or {}).get("entity") or {}
    order_id = payment.get("order_id") or order_entity.get("id")

    if name in ("payment.captured", "order.paid") and order_id and payment.get("id"):
        result = await billing.apply_payment(
            db, order_id=order_id, payment_id=payment["id"],
            amount_paise=payment.get("amount"), currency=payment.get("currency"), source="razorpay:webhook")
        logger.info("Razorpay %s order=%s -> %s", name, order_id, result["reason"])
        return {"ok": True, **result}
    if name == "payment.failed" and order_id:
        reason = payment.get("error_description") or payment.get("error_reason") or "payment_failed"
        await billing.record_failure(db, order_id=order_id, reason=reason)
        return {"ok": True, "applied": False, "reason": "failure_recorded"}
    return {"ok": True, "applied": False, "reason": "ignored"}


@router.get("/subscription/history")
async def my_subscription_history(
    principal: Dict[str, Any] = Depends(require_staff_allow_expired),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    if principal.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required.")
    return {"history": await svc.get_history(db, int(principal["tenantId"]))}


# ---------------------------------------------------------------------------
# Platform operator
# ---------------------------------------------------------------------------

async def require_platform_admin(x_admin_key: Optional[str] = Header(default=None)) -> str:
    configured = settings.subscription_admin_key
    if not configured:
        raise HTTPException(status_code=404, detail="Not found.")  # feature disabled
    if not x_admin_key or not hmac.compare_digest(x_admin_key.encode(), configured.encode()):
        raise HTTPException(status_code=401, detail="Invalid admin key.")
    return "platform-admin"


class RenewIn(BaseModel):
    durationInMonths: int = Field(ge=1, le=svc.MAX_RENEWAL_MONTHS)
    planCode: Optional[str] = Field(default=None, max_length=32)
    amount: Optional[float] = Field(default=None, ge=0)
    currency: Optional[str] = Field(default=None, max_length=8)
    paymentRef: Optional[str] = Field(default=None, max_length=128)


class GraceIn(BaseModel):
    # null clears the override and falls back to SUBSCRIPTION_GRACE_DAYS.
    graceDays: Optional[int] = Field(default=None, ge=0, le=60)


class ModulesIn(BaseModel):
    enabled: list[str] = Field(default_factory=list)


@router.get("/platform/tenants/{tenant_id}/modules")
async def platform_get_modules(
    tenant_id: int, _: str = Depends(require_platform_admin), db: AsyncSession = Depends(get_db, scope="function"),
):
    state = await svc.get_state(db, tenant_id, use_cache=False)
    if state is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    return {
        "enabled": await entitlements.enabled_modules(db, tenant_id),
        "modules": await entitlements.module_catalog(db),
        "dependencies": {
            child: sorted(parents)
            for child, parents in entitlements.MODULE_DEPENDENCIES.items()
        },
    }


@router.put("/platform/tenants/{tenant_id}/modules")
async def platform_set_modules(
    tenant_id: int, body: ModulesIn,
    actor: str = Depends(require_platform_admin), db: AsyncSession = Depends(get_db, scope="function"),
):
    state = await svc.get_state(db, tenant_id, use_cache=False)
    if state is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    try:
        values = await entitlements.set_modules(db, tenant_id, body.enabled)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await audit(db, "MODULES_UPDATED", tenant_id=tenant_id,
                detail={"enabled": [k for k, v in values.items() if v], "by": actor})
    return {
        "enabled": [code for code in entitlements.MODULE_CODES if values.get(code)],
        "modules": await entitlements.module_catalog(db),
    }


@router.get("/platform/tenants/{tenant_id}/subscription")
async def platform_get_subscription(
    tenant_id: int, _: str = Depends(require_platform_admin), db: AsyncSession = Depends(get_db, scope="function"),
):
    state = await svc.get_state(db, tenant_id, use_cache=False)
    if state is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    return {**state.to_dict(), "history": await svc.get_history(db, tenant_id)}


@router.post("/platform/tenants/{tenant_id}/subscription/renew")
async def platform_renew(
    tenant_id: int, body: RenewIn,
    actor: str = Depends(require_platform_admin), db: AsyncSession = Depends(get_db, scope="function"),
):
    try:
        state = await svc.renew_subscription(
            db, tenant_id, body.durationInMonths, plan_code=body.planCode, amount=body.amount,
            currency=body.currency, payment_ref=body.paymentRef, performed_by=actor,
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await audit(db, "SUBSCRIPTION_RENEWED", tenant_id=tenant_id,
                detail={"months": body.durationInMonths, "plan": state.plan, "paymentRef": body.paymentRef})
    return state.to_dict()


@router.put("/platform/tenants/{tenant_id}/subscription/grace-period")
async def platform_set_grace(
    tenant_id: int, body: GraceIn,
    _: str = Depends(require_platform_admin), db: AsyncSession = Depends(get_db, scope="function"),
):
    result = await db.execute(
        text("UPDATE tenants SET grace_period_days=:g WHERE id=:tid"),
        {"g": body.graceDays, "tid": tenant_id},
    )
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    svc.invalidate_tenant(tenant_id)
    state = await svc.get_state(db, tenant_id, use_cache=False)
    return state.to_dict()
