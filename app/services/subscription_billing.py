"""Razorpay billing for tenant subscriptions.

Flow
----
1. ``create_order``: the server prices the plan from ``subscription_plans``
   (the browser never sends an amount), creates a Razorpay order and stores a
   ``payment_orders`` row.
2. The browser pays through Razorpay Checkout.
3. Razorpay calls our webhook (``payment.captured`` / ``order.paid``). The
   signature is verified over the raw body, then ``apply_payment`` renews the
   subscription. The webhook is the source of truth for granting access.
4. The checkout page also posts Razorpay's signed result to /subscription/verify
   so the user does not wait on webhook latency (and local dev works without a
   public URL). Both paths call ``apply_payment``.

``apply_payment`` is idempotent: the ``payment_orders`` row flips to 'paid'
exactly once (a conditional UPDATE under the row lock), and only that flip
renews the tenant. Webhook retries and the verify/webhook race therefore
cannot renew twice.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from decimal import Decimal
from typing import Any, Dict, Optional

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services import subscription as subscription_service

logger = logging.getLogger("waiter.billing")

RAZORPAY_API = "https://api.razorpay.com/v1"


class BillingError(Exception):
    """Raised for configuration or gateway problems (mapped to 5xx by routes)."""


# ---------------------------------------------------------------------------
# Signatures (pure)
# ---------------------------------------------------------------------------

def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify_webhook_signature(raw_body: bytes, signature: Optional[str], secret: Optional[str] = None) -> bool:
    """Razorpay signs the exact raw request body with the webhook secret."""
    secret = settings.razorpay_webhook_secret if secret is None else secret
    if not secret or not signature:
        return False
    return hmac.compare_digest(_hmac_hex(secret, raw_body), signature.strip())


def verify_checkout_signature(order_id: str, payment_id: str, signature: Optional[str], secret: Optional[str] = None) -> bool:
    """Checkout's signature is HMAC(order_id|payment_id) with the API key secret."""
    secret = settings.razorpay_key_secret if secret is None else secret
    if not secret or not signature:
        return False
    return hmac.compare_digest(_hmac_hex(secret, f"{order_id}|{payment_id}".encode()), signature.strip())


def _paise(price: Decimal) -> int:
    return int((Decimal(price) * 100).to_integral_value())


# ---------------------------------------------------------------------------
# Order creation
# ---------------------------------------------------------------------------

async def create_order(db: AsyncSession, tenant_id: int, plan_code: str, user_id: Optional[int]) -> Dict[str, Any]:
    if not (settings.razorpay_key_id and settings.razorpay_key_secret):
        raise BillingError("Online payments are not configured.")
    plan = (await db.execute(text("""
        SELECT code, name, duration_months, price, currency
        FROM subscription_plans WHERE code=:c AND active AND code <> 'TRIAL'"""),
        {"c": plan_code.strip().upper()})).mappings().first()
    if plan is None:
        raise LookupError("Plan not found.")
    amount = _paise(plan["price"])
    if amount < 100:  # Razorpay minimum is INR 1
        raise BillingError("This plan is not available for online payment.")

    receipt = f"t{tenant_id}-{secrets.token_hex(6)}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                f"{RAZORPAY_API}/orders",
                auth=(settings.razorpay_key_id, settings.razorpay_key_secret),
                json={"amount": amount, "currency": plan["currency"], "receipt": receipt,
                      "notes": {"tenant_id": str(tenant_id), "plan_code": plan["code"]}},
            )
    except httpx.HTTPError as exc:
        logger.error("Razorpay order request failed: %s", exc)
        raise BillingError("Payment gateway is unreachable. Please try again.") from exc
    if resp.status_code != 200:
        logger.error("Razorpay order rejected (%s): %s", resp.status_code, resp.text[:300])
        raise BillingError("Payment gateway rejected the request.")
    order_id = resp.json()["id"]

    await db.execute(text("""
        INSERT INTO payment_orders
          (tenant_id, plan_code, duration_months, amount_paise, currency, provider_order_id, created_by)
        VALUES (:t,:p,:m,:a,:c,:o,:u)"""), {
        "t": tenant_id, "p": plan["code"], "m": plan["duration_months"], "a": amount,
        "c": plan["currency"], "o": order_id, "u": user_id})
    return {
        "orderId": order_id, "keyId": settings.razorpay_key_id, "amount": amount,
        "currency": plan["currency"], "planCode": plan["code"], "planName": plan["name"],
        "durationMonths": plan["duration_months"],
    }


# ---------------------------------------------------------------------------
# Applying results
# ---------------------------------------------------------------------------

async def apply_payment(
    db: AsyncSession, *, order_id: str, payment_id: str,
    amount_paise: Optional[int] = None, currency: Optional[str] = None, source: str,
) -> Dict[str, Any]:
    """Mark the order paid and renew the tenant, once.

    ``amount_paise``/``currency`` are passed by the webhook (taken from the
    gateway payload) and must match what we charged. The verify endpoint omits
    them because the signed order id already pins the amount we created.
    Returns {"applied": bool, "reason": str}.
    """
    order = (await db.execute(text("""
        SELECT id, tenant_id, plan_code, duration_months, amount_paise, currency, status
        FROM payment_orders WHERE provider_order_id=:o FOR UPDATE"""), {"o": order_id})).mappings().first()
    if order is None:
        return {"applied": False, "reason": "unknown_order"}
    if order["status"] == "paid":
        return {"applied": False, "reason": "already_paid", "tenantId": order["tenant_id"]}
    if (amount_paise is not None and int(amount_paise) != int(order["amount_paise"])) or \
       (currency is not None and currency != order["currency"]):
        logger.error("Payment %s for order %s does not match: got %s %s, expected %s %s",
                     payment_id, order_id, amount_paise, currency, order["amount_paise"], order["currency"])
        await db.execute(text("UPDATE payment_orders SET status='failed', failure_reason='amount_mismatch' WHERE id=:i"),
                         {"i": order["id"]})
        return {"applied": False, "reason": "amount_mismatch", "tenantId": order["tenant_id"]}

    await db.execute(text("""
        UPDATE payment_orders SET status='paid', provider_payment_id=:p, paid_at=now(), failure_reason=NULL
        WHERE id=:i"""), {"p": payment_id, "i": order["id"]})
    state = await subscription_service.renew_subscription(
        db, order["tenant_id"], int(order["duration_months"]), plan_code=order["plan_code"],
        amount=float(Decimal(order["amount_paise"]) / 100), currency=order["currency"],
        payment_ref=payment_id, performed_by=source)
    return {"applied": True, "reason": "renewed", "tenantId": order["tenant_id"], "endDate": state.end_date.isoformat()}


async def record_failure(db: AsyncSession, *, order_id: str, reason: str) -> None:
    """Remember the latest failure. Never downgrades a paid order, and a later
    successful retry on the same Razorpay order still turns it 'paid'."""
    await db.execute(text("""
        UPDATE payment_orders SET status='failed', failure_reason=:r
        WHERE provider_order_id=:o AND status <> 'paid'"""), {"r": (reason or "payment_failed")[:200], "o": order_id})


async def get_order(db: AsyncSession, tenant_id: int, order_id: str) -> Optional[Dict[str, Any]]:
    row = (await db.execute(text("""
        SELECT provider_order_id, plan_code, amount_paise, currency, status, failure_reason, paid_at
        FROM payment_orders WHERE provider_order_id=:o AND tenant_id=:t"""),
        {"o": order_id, "t": tenant_id})).mappings().first()
    if row is None:
        return None
    return {"orderId": row["provider_order_id"], "planCode": row["plan_code"],
            "amount": float(Decimal(row["amount_paise"]) / 100), "currency": row["currency"],
            "status": row["status"], "failureReason": row["failure_reason"],
            "paidAt": row["paid_at"].isoformat() if row["paid_at"] else None}
