"""Shared route dependencies: resolving and validating sessions."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.db.database import get_session
from app.services import pricing, sessions as sess
from app.services import security, subscription
from app.services import entitlements

logger = logging.getLogger("waiter.security")

# ---------------------------------------------------------------------------
# DB session helper — defined early so require_staff (below) can reference it
# ---------------------------------------------------------------------------

async def get_db() -> AsyncSession:
    # Always use Depends(get_db, scope="function"): it commits before the reply
    # is sent, so a failed save is reported and the next request sees the data.
    async for s in get_session():
        yield s


# ---------------------------------------------------------------------------
# Staff authentication dependency
# ---------------------------------------------------------------------------

# Single SQL that joins only users + restaurants (tenants/outlets tables are
# not needed here — tenant_id == outlet_id == restaurant.id in this schema).
_AUTH_QUERY = text("""
    SELECT u.active, u.status, u.role, u.tenant_id, u.outlet_id,
           r.subscription_status, r.slug AS restaurant_slug
    FROM   users u
    JOIN   restaurants r ON r.id = u.outlet_id
    WHERE  u.id = :uid
""")


async def require_staff(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Dict[str, Any]:
    """Authenticate staff and enforce the tenant's subscription (402 if blocked)."""
    return await _authenticate_staff(request, db, enforce_subscription=True)


async def require_staff_allow_expired(
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
) -> Dict[str, Any]:
    """Like ``require_staff`` but lets an expired tenant through.

    Only for endpoints an expired tenant must still reach, such as reading
    its own subscription status so the UI can show a renewal prompt.
    """
    return await _authenticate_staff(request, db, enforce_subscription=False)


async def _authenticate_staff(
    request: Request,
    db: AsyncSession,
    *,
    enforce_subscription: bool,
) -> Dict[str, Any]:
    """Authenticate an admin/staff request.

    Uses the request's own DB session. The user row is read on every request,
    not cached, so disabling an account takes effect at once in every server
    process.
    """
    from app.services.auth import decode_token, token_from_request

    token = token_from_request(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.")

    payload = decode_token(token)   # verifies HMAC + expiry (pure CPU, no DB)

    try:
        user = (
            await db.execute(_AUTH_QUERY, {"uid": payload.get("userId")})
        ).mappings().first()
    except Exception:
        # Fallback: retry without the tenants/outlets join (legacy schema).
        user = (
            await db.execute(
                text("""SELECT u.active, u.status, u.role, u.tenant_id,
                               u.outlet_id, r.subscription_status,
                               r.slug AS restaurant_slug
                        FROM   users u
                        JOIN   restaurants r ON r.id = u.outlet_id
                        WHERE  u.id = :uid"""),
                {"uid": payload.get("userId")},
            )
        ).mappings().first()

    if not user or not user["active"] or user.get("status", "ACTIVE") != "ACTIVE":
        raise HTTPException(status_code=401, detail="Account is disabled.")
    if (
        int(user["tenant_id"]) != int(payload.get("tenantId", -1))
        or int(user["outlet_id"]) != int(payload.get("outletId", -1))
    ):
        raise HTTPException(
            status_code=403, detail="Authentication tenant mismatch."
        )

    # Merge the DB fields into the decoded JWT payload.
    payload["role"] = user["role"]
    payload["restaurantSlug"] = user["restaurant_slug"]
    # Subscription is owned by the tenant (tenants table), not the user, and is
    # re-evaluated on every request so expiry also blocks already-logged-in
    # users. The JWT claim is informational only.
    sub_state = await subscription.get_state(db, int(payload["tenantId"]))
    if sub_state is None:
        raise HTTPException(status_code=401, detail="Account is disabled.")
    payload["subscriptionStatus"] = sub_state.effective_status
    payload["subscriptionWarning"] = sub_state.warning
    if enforce_subscription:
        subscription.ensure_allowed(sub_state)

    # Module entitlement is enforced here so direct API calls cannot bypass
    # the UI. Login, identity and subscription/billing endpoints stay reachable.
    module = entitlements.staff_module_for_path(request.url.path, request.method)
    if module:
        await entitlements.require_module(db, int(payload["tenantId"]), module)

    # Path-based role enforcement.
    role = payload["role"]
    path = request.url.path
    if path.startswith("/reports") and role not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Reports require manager access.")
    if path.startswith("/manager") and role not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")
    if path.startswith("/crawl") and role != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required.")
    if path == "/qr/token" and role not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")
    if path.startswith("/order") and role not in {"admin", "manager", "kitchen"}:
        raise HTTPException(status_code=403, detail="Kitchen access required.")
    if path.startswith("/waiter") and role not in {"admin", "manager", "waiter"}:
        raise HTTPException(status_code=403, detail="Waiter access required.")
    if path.startswith("/staff") and role not in {"admin", "manager"}:
        raise HTTPException(
            status_code=403,
            detail="Staff management requires manager access.",
        )
    if path == "/close-table" and role not in {"admin", "manager"}:
        raise HTTPException(
            status_code=403, detail="Table closing requires manager access."
        )
    if path.startswith("/postpaid") and request.method == "POST" and role not in {
        "admin",
        "manager",
    }:
        raise HTTPException(
            status_code=403, detail="Postpaid settlement requires manager access."
        )
    if path.startswith("/pay") and request.method == "POST" and role not in {
        "admin",
        "manager",
    }:
        raise HTTPException(status_code=403, detail="Manager access required.")

    return payload


def tenant_matches(principal: Dict[str, Any], outlet_id: int) -> bool:
    return int(principal.get("outletId", -1)) == int(outlet_id) and int(
        principal.get("tenantId", -1)
    ) == int(outlet_id)


async def require_role(
    principal: Dict[str, Any], roles: set[str]
) -> Dict[str, Any]:
    if principal.get("role") not in roles:
        raise HTTPException(status_code=403, detail="Insufficient permissions.")
    return principal


def check_cart_size(quantities: List[int]) -> None:
    if len(quantities) > pricing.MAX_CART_LINES or sum(quantities) > pricing.MAX_CART_QTY:
        raise HTTPException(
            status_code=422,
            detail=f"One order can have up to {pricing.MAX_CART_LINES} lines and "
            f"{pricing.MAX_CART_QTY} items. Please split it.",
        )
async def resolve_cart(
    db: AsyncSession, row: Dict[str, Any], client_cart
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Pick the cart (client override or stored) and re-price it from the DB."""
    if client_cart is not None:
        cart = [
            c.model_dump() if hasattr(c, "model_dump") else dict(c)
            for c in client_cart
        ]
        for c in cart:
            if int(c.get("quantity") or 0) > pricing.MAX_QTY_PER_ITEM:
                raise HTTPException(
                    status_code=422,
                    detail=f"You can order up to {pricing.MAX_QTY_PER_ITEM} of one dish.",
                )
    else:
        cart = row["cart"] or []
    check_cart_size([int(c.get("quantity") or 1) for c in cart])
    lookup = await repo.get_price_lookup(db, row["restaurant_id"])
    zone = row.get("zone")
    return pricing.reprice_cart(cart, lookup, zone=zone)


SESSION_TTL_SECONDS = settings.session_ttl_seconds


async def resolve_session(
    token: str,
    db: AsyncSession,
    request: Optional[Request] = None,
) -> Dict[str, Any]:
    """Validate a signed token, pin it to device+UA, enforce expiry, load row."""
    session_id = sess.verify(token)
    if session_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing session token.",
        )
    row = await repo.get_session_row(db, session_id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found. Please scan your table's QR code again.",
        )
    await entitlements.require_customer_access(db, int(row["restaurant_id"]))
    if row.get("is_expired"):
        raise HTTPException(
            status_code=440,
            detail="Your session expired. Please scan your table's QR code again.",
        )

    if request is not None:
        caller_device = (request.headers.get("x-device-id") or "").strip()[:128]
        caller_ua_hash = sess.hash_ua(request.headers.get("user-agent"))
        bound_device = row.get("device_id")
        bound_ua = row.get("ua_hash")

        mismatch_fields: List[str] = []
        if bound_device and caller_device != bound_device:
            mismatch_fields.append("device_id")
        if bound_ua and caller_ua_hash != bound_ua:
            mismatch_fields.append("user_agent")

        if mismatch_fields:
            client_ip = request.client.host if request.client else None
            logger.warning(
                "Session pinning mismatch (possible replay): session=%s "
                "fields=%s ip=%s bound_device=%s caller_device=%s",
                session_id,
                ",".join(mismatch_fields),
                client_ip,
                _mask(bound_device),
                _mask(caller_device),
            )
            await security.record_replay_attempt(
                db,
                session_id=session_id,
                restaurant_id=row.get("restaurant_id"),
                table_number=row.get("table_number"),
                mismatch_fields=mismatch_fields,
                client_ip=client_ip,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This session can't be used from here. Please scan "
                "your table's QR code again.",
            )

    await repo.touch_session(db, session_id, SESSION_TTL_SECONDS)
    return row


def _mask(value: Optional[str]) -> str:
    if not value:
        return "-"
    return value[:6] + "…" if len(value) > 6 else value
