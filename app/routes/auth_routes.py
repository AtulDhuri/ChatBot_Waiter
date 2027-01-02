from datetime import datetime, timedelta, timezone
import hashlib
import re
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.config import settings
from app.services import login_throttle
from app.routes.deps import get_db, require_staff
from app.services import subscription as subscription_service
from app.services.auth import (
    audit,
    auth_cookie_name_for_request,
    create_reset_token,
    decode_token,
    hash_password,
    issue_token,
    token_from_request,
    verify_password,
    waiter_cookie_name,
)

router = APIRouter(prefix="/auth", tags=["auth"])

class RegisterIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=10, max_length=128)
    restaurant: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    name: str = Field(min_length=1, max_length=120)
    skipTrial: bool = False

class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str

class KitchenLoginIn(BaseModel):
    username: str = Field(min_length=3, max_length=80)
    password: str
    portal: str = Field(default="", max_length=16)

class ForgotPasswordIn(BaseModel):
    identifier: str = Field(min_length=3, max_length=254)

class ResetPasswordIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=10, max_length=128)

async def _check_subscription_for_login(db: AsyncSession, tenant_id: int, *, allow_expired: bool = False):
    """Run after credentials are verified, so subscription state is never
    revealed to someone who has not authenticated. Skips the cache: a tenant
    that just renewed must be able to sign in immediately.

    ``allow_expired`` lets the admin of an EXPIRED / no-plan tenant in so they can pay. The
    session it gets is useless elsewhere: every staff API and page still
    returns 402 until the plan is renewed. SUSPENDED is never let through."""
    state = await subscription_service.get_state(db, int(tenant_id), use_cache=False)
    if state is None:
        raise HTTPException(status_code=401, detail="Account is disabled.")
    if allow_expired and state.effective_status in ("EXPIRED", "NO_PLAN"):
        return state
    return subscription_service.ensure_allowed(state)

def _cookie(request: Request, response: Response, token: str, cookie_name: str | None = None) -> None:
    response.set_cookie(
        cookie_name or settings.auth_cookie_name,
        token,
        httponly=True,
        # Always over HTTPS; in production even if a proxy hides the scheme.
        secure=settings.auth_cookie_secure and (
            settings.is_production or request.url.scheme == "https"),
        samesite="lax",
        max_age=settings.auth_token_ttl_seconds,
        path="/",
    )

@router.post("/register")
async def register(body: RegisterIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    existing = await repo.get_restaurant_by_slug(db, body.restaurant)
    if existing:
        raise HTTPException(status_code=409, detail="Restaurant slug is already in use.")
    rid = await repo.get_or_create_restaurant(db, body.restaurant, body.name, start_trial=not body.skipTrial)

    # Derive a username from the email local-part (before @).
    # Make it unique by appending a suffix when the base is already taken.
    base_username = body.email.lower().split("@")[0]
    # Strip anything that isn't alphanumeric, dot, underscore, hyphen
    base_username = re.sub(r"[^a-z0-9._-]", "", base_username) or "admin"

    # Check for conflicts explicitly so every constraint violation has a
    # precise, user-facing message instead of a blanket "email registered" lie.
    existing_email = (await db.execute(
        text("SELECT id FROM users WHERE lower(email) = :email"),
        {"email": body.email.lower()}
    )).first()
    if existing_email:
        raise HTTPException(status_code=409, detail="Email is already registered.")

    # Find a free username: try base, then base2, base3, â€¦
    username = base_username
    for suffix in range(2, 100):
        taken = (await db.execute(
            text("SELECT id FROM users WHERE lower(username) = :u"),
            {"u": username.lower()}
        )).first()
        if not taken:
            break
        username = base_username + str(suffix)

    try:
        row = (await db.execute(text(
            "INSERT INTO users (email,password_hash,tenant_id,outlet_id,name,username,role,status) "
            "VALUES (:email,:hash,:tid,:oid,:name,:username,'admin','ACTIVE') RETURNING id"
        ), {
            "email":    body.email.lower(),
            "hash":     hash_password(body.password),
            "tid":      rid,
            "oid":      rid,
            "name":     body.name,
            "username": username,
        })).first()
    except Exception as exc:
        err = str(exc).lower()
        if "users_email" in err or ("unique" in err and "email" in err):
            raise HTTPException(status_code=409, detail="Email is already registered.") from exc
        if "unique" in err and "username" in err:
            raise HTTPException(status_code=409, detail="Username conflict. Please try again.") from exc
        raise HTTPException(status_code=500, detail="Registration failed. Please try again.") from exc
    # The trial window (start now, end now + SUBSCRIPTION_TRIAL_DAYS) was
    # written to the tenants row by get_or_create_restaurant above.
    sub = await subscription_service.get_state(db, rid, use_cache=False)
    token = issue_token(user_id=row[0], tenant_id=rid, outlet_id=rid, role="admin", subscription_status=sub.effective_status, restaurant_slug=body.restaurant)
    _cookie(request, response, token)
    await audit(db, "USER_CREATED", user_id=row[0], tenant_id=rid, request=request)
    await audit(db, "LOGIN", user_id=row[0], tenant_id=rid, request=request)
    info = sub.to_dict()
    # No plan yet (the default): the admin must pick one before anything else.
    return {"ok": True, "role": "admin", "subscriptionStatus": sub.effective_status,
            "subscriptionStartDate": info["startDate"], "subscriptionEndDate": info["endDate"],
            "redirect": ("/subscription.html?r=" if sub.blocked else "/admin.html?r=") + body.restaurant}

@router.get("/check-slug")
async def check_slug(slug: str, db: AsyncSession = Depends(get_db, scope="function")):
    """Availability check for merchant setup; the unique DB index remains authoritative."""
    normalized = slug.strip().lower()
    available = bool(normalized) and await repo.get_restaurant_by_slug(db, normalized) is None
    return {"slug": normalized, "available": available}

@router.get("/login", include_in_schema=False)
async def login_page_alias():
    return RedirectResponse(url="/login.html")

@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    await login_throttle.check(db, request, body.email)
    row = (await db.execute(text("SELECT id,email,password_hash,tenant_id,outlet_id,role,active,status FROM users WHERE lower(email)=:identifier OR lower(username)=:identifier"), {"identifier": body.email.strip().lower()})).mappings().first()
    if not row or not row["active"] or row.get("status", "ACTIVE") != "ACTIVE" or not verify_password(body.password, row["password_hash"]):
        await login_throttle.record_failure(db, request, body.email, email=body.email.lower())
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if row["role"] not in {"admin", "kitchen"}:
        await audit(db, "FAILED_LOGIN", request=request, detail={"email": body.email.lower(), "reason": "wrong_portal"})
        await db.commit()
        raise HTTPException(status_code=403, detail="Use the Manager Portal or Kitchen Portal login.")
    sub = await _check_subscription_for_login(
        db,
        row["tenant_id"],
        allow_expired=row["role"] == "admin" and settings.subscription_admin_login_when_expired,
    )
    await db.execute(text("UPDATE users SET last_login = now() WHERE id = :id"), {"id": row["id"]})
    tenant = await repo.get_restaurant_by_id(db, row["outlet_id"])
    subscription = sub.effective_status
    slug = (tenant or {}).get("slug", "")
    token = issue_token(user_id=row["id"], tenant_id=row["tenant_id"], outlet_id=row["outlet_id"], role=row["role"], subscription_status=subscription, restaurant_slug=slug)
    _cookie(request, response, token)
    await audit(db, "LOGIN", user_id=row["id"], tenant_id=row["tenant_id"], request=request)
    if row["role"] == "kitchen":
        landing = "/kitchen-kot.html?r=" + slug
    else:
        landing = ("/subscription.html?r=" if sub.blocked else "/admin.html?r=") + slug
    return {"ok": True, "role": row["role"], "subscriptionStatus": subscription, "subscriptionWarning": sub.warning, "redirect": landing}

@router.post("/forgot-password", status_code=202)
async def forgot_password(body: ForgotPasswordIn, request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    """Start a reset without revealing whether an account exists.

    No email delivery is connected. The one-time token is returned only when
    PASSWORD_RESET_EXPOSE_TOKEN=true (never in production), because anyone who
    receives it can take over the account.
    """
    identifier = body.identifier.strip().lower()
    row = (await db.execute(text("""SELECT id,tenant_id FROM users
        WHERE lower(email)=:identifier OR lower(username)=:identifier"""), {"identifier": identifier})).mappings().first()
    response = {"ok": True, "message": "Password reset by email is not set up. Ask your administrator to reset your password."}
    if row:
        raw, token_hash = create_reset_token()
        await db.execute(text("UPDATE password_reset_tokens SET used_at=now() WHERE user_id=:uid AND used_at IS NULL"), {"uid": row["id"]})
        await db.execute(text("""INSERT INTO password_reset_tokens (user_id,token_hash,expires_at)
            VALUES (:uid,:hash,now() + interval '15 minutes')"""), {"uid": row["id"], "hash": token_hash})
        await audit(db, "PASSWORD_RESET_REQUEST", user_id=row["id"], tenant_id=row["tenant_id"], request=request)
        if settings.password_reset_expose_token and not settings.is_production:
            response["reset_token"] = raw
            response["reset_url"] = "/reset-password?token=" + raw
    else:
        await audit(db, "PASSWORD_RESET_REQUEST", request=request, detail={"unknown_identifier": True})
    return response

@router.post("/reset-password")
async def reset_password(body: ResetPasswordIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    row = (await db.execute(text("""SELECT pr.id,pr.user_id,u.tenant_id FROM password_reset_tokens pr
        JOIN users u ON u.id=pr.user_id
        WHERE pr.token_hash=:hash AND pr.used_at IS NULL AND pr.expires_at > now()"""), {"hash": token_hash})).mappings().first()
    if not row:
        raise HTTPException(status_code=400, detail="Reset link is invalid or expired.")
    await db.execute(text("UPDATE users SET password_hash=:password WHERE id=:id"), {"password": hash_password(body.password), "id": row["user_id"]})
    await db.execute(text("UPDATE password_reset_tokens SET used_at=now() WHERE id=:id"), {"id": row["id"]})
    await audit(db, "PASSWORD_RESET", user_id=row["user_id"], tenant_id=row["tenant_id"], request=request)
    response.delete_cookie(settings.auth_cookie_name, path="/")
    response.delete_cookie(waiter_cookie_name(), path="/")
    return {"ok": True, "message": "Password reset successfully. Please sign in."}

@router.post("/logout")
async def logout(request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    cookie_name = auth_cookie_name_for_request(request)
    token = token_from_request(request)
    if token:
        try:
            payload = decode_token(token)
            await audit(db, "LOGOUT", user_id=payload.get("userId"), tenant_id=payload.get("tenantId"), request=request)
        except HTTPException:
            pass
    response.delete_cookie(cookie_name, path="/")
    return {"ok": True}

@router.get("/me")
async def me(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    token = token_from_request(request)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required.")
    payload = decode_token(token)
    # The slug is embedded in the JWT at issue time â€” no DB needed in the
    # common case.  Only fall back to a DB lookup for old tokens that were
    # issued before the restaurantSlug claim was added.
    slug = payload.get("restaurantSlug") or payload.get("outletSlug")
    if not slug:
        outlet = await repo.get_restaurant_by_id(db, payload.get("outletId"))
        slug = (outlet or {}).get("slug")
    payload["outletSlug"] = slug
    # The JWT claim is frozen at login; report the live tenant subscription.
    sub = await subscription_service.get_state(db, int(payload.get("tenantId", -1)))
    if sub is not None:
        payload["subscriptionStatus"] = sub.effective_status
        payload["subscriptionWarning"] = sub.warning
    return payload

# Realtime is relayed server-side via /events/* (app/routes/events_routes.py);
# no Supabase URL, key or token is ever handed to a browser.


@router.post("/kitchen-login")
async def kitchen_login(body: KitchenLoginIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    await login_throttle.check(db, request, body.username)
    row = (await db.execute(text("""SELECT id,tenant_id,outlet_id,role,password_hash,status,active
        FROM users WHERE lower(username)=:identifier OR lower(email)=:identifier"""), {"identifier": body.username.strip().lower()})).mappings().first()
    if not row or row["role"] != "kitchen" or row.get("status", "ACTIVE") != "ACTIVE" or not row["active"] or not verify_password(body.password, row["password_hash"]):
        await login_throttle.record_failure(db, request, body.username, username=body.username.strip())
        raise HTTPException(status_code=401, detail="Invalid kitchen username or password.")
    sub = await _check_subscription_for_login(db, row["tenant_id"])
    await db.execute(text("UPDATE users SET last_login=now() WHERE id=:id"), {"id": row["id"]})
    tenant = await repo.get_restaurant_by_id(db, row["outlet_id"])
    subscription = sub.effective_status
    token = issue_token(user_id=row["id"], tenant_id=row["tenant_id"], outlet_id=row["outlet_id"], role="kitchen", subscription_status=subscription, restaurant_slug=(tenant or {}).get("slug", ""))
    _cookie(request, response, token)
    await audit(db, "LOGIN", user_id=row["id"], tenant_id=row["tenant_id"], request=request)
    return {"ok": True, "role": "kitchen", "subscriptionStatus": subscription, "subscriptionWarning": sub.warning, "redirect": "/kitchen-kot.html?r=" + (tenant or {}).get("slug", "")}

@router.post("/waiter-login")
async def waiter_login(body: KitchenLoginIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    await login_throttle.check(db, request, body.username)
    row = (await db.execute(text("""SELECT id,tenant_id,outlet_id,role,password_hash,status,active
        FROM users WHERE lower(username)=:identifier OR lower(email)=:identifier"""), {"identifier": body.username.strip().lower()})).mappings().first()
    if not row or row["role"] not in {"waiter", "admin", "manager"} or row.get("status", "ACTIVE") != "ACTIVE" or not row["active"] or not verify_password(body.password, row["password_hash"]):
        await login_throttle.record_failure(db, request, body.username, username=body.username.strip(), portal="waiter")
        raise HTTPException(status_code=401, detail="Invalid waiter username or password.")
    sub = await _check_subscription_for_login(db, row["tenant_id"])
    await db.execute(text("UPDATE users SET last_login=now() WHERE id=:id"), {"id": row["id"]})
    tenant = await repo.get_restaurant_by_id(db, row["outlet_id"])
    subscription = sub.effective_status
    token = issue_token(user_id=row["id"], tenant_id=row["tenant_id"], outlet_id=row["outlet_id"], role=row["role"], subscription_status=subscription, restaurant_slug=(tenant or {}).get("slug", ""))
    _cookie(request, response, token, cookie_name=waiter_cookie_name())
    await audit(db, "LOGIN", user_id=row["id"], tenant_id=row["tenant_id"], request=request, detail={"portal": body.portal or "waiter"})
    return {"ok": True, "role": row["role"], "subscriptionStatus": subscription, "subscriptionWarning": sub.warning, "redirect": "/waiter.html?r=" + (tenant or {}).get("slug", "")}

@router.post("/manager-login")
async def manager_login(body: LoginIn, request: Request, response: Response, db: AsyncSession = Depends(get_db, scope="function")):
    await login_throttle.check(db, request, body.email)
    row = (await db.execute(text("""SELECT id,tenant_id,outlet_id,role,password_hash,status,active
        FROM users WHERE lower(email)=:email"""), {"email": body.email.lower()})).mappings().first()
    if not row or row["role"] != "manager" or row.get("status", "ACTIVE") != "ACTIVE" or not row["active"] or not verify_password(body.password, row["password_hash"]):
        await login_throttle.record_failure(db, request, body.email, email=body.email.lower(), portal="manager")
        raise HTTPException(status_code=401, detail="Invalid manager email or password.")
    sub = await _check_subscription_for_login(db, row["tenant_id"])
    await db.execute(text("UPDATE users SET last_login=now() WHERE id=:id"), {"id": row["id"]})
    tenant = await repo.get_restaurant_by_id(db, row["outlet_id"])
    subscription = sub.effective_status
    token = issue_token(user_id=row["id"], tenant_id=row["tenant_id"], outlet_id=row["outlet_id"], role="manager", subscription_status=subscription, restaurant_slug=(tenant or {}).get("slug", ""))
    _cookie(request, response, token)
    await audit(db, "LOGIN", user_id=row["id"], tenant_id=row["tenant_id"], request=request, detail={"portal": "manager"})
    return {"ok": True, "role": "manager", "subscriptionStatus": subscription, "subscriptionWarning": sub.warning, "redirect": "/manager.html?r=" + (tenant or {}).get("slug", "")}


# Standalone product modules mount staff authentication only. Registration and
# slug discovery belong to the combined admin onboarding surface.
staff_router = APIRouter(tags=["staff-auth"])
admin_router = APIRouter(tags=["admin-auth"])
for _route in router.routes:
    _path = getattr(_route, "path", "")
    if _path in {"/auth/register", "/auth/check-slug"}:
        admin_router.routes.append(_route)
    else:
        staff_router.routes.append(_route)