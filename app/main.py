"""FastAPI application entrypoint."""
from __future__ import annotations

import json
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, RedirectResponse, FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.db import repository as repo
from app.db.database import dispose_db, init_db
from app.routes.deps import get_db
from app.services import subscription
from app.services.realtime_hub import hub as realtime_hub
from app.routes import (
    ask_routes,
    auth_routes,
    bill_routes,
    crawl_routes,
    department_routes,
    events_routes,
    manager_routes,
    menu_routes,
    order_routes,
    pay_routes,
    postpaid_routes,
    qr_routes,
    report_routes,
    session_routes,
    staff_routes,
    subscription_routes,
    voice_routes,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("waiter")

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await init_db()
        logger.info("Database schema ready.")
    except Exception:
        # Never serve an application with a partially-created security schema.
        # Startup DDL runs in a transaction; failing fast makes the migration
        # error visible instead of allowing requests against missing tables.
        logger.exception("DB init failed at startup; refusing to start.")
        raise
    # Server-side Supabase Realtime relay (browsers never talk to Supabase).
    realtime_hub.start()
    yield
    await realtime_hub.stop()
    await dispose_db()


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def protect_admin_pages(request: Request, call_next):
    # API routes are authenticated by the require_staff dependency — running a
    # duplicate DB query here for every API call adds a full round-trip with no
    # security benefit.  Only gate actual HTML page loads.
    path = request.url.path
    page = path.rsplit("/", 1)[-1]

    # Fast-path: skip non-HTML requests immediately (no DB, no overhead).
    clean_aliases = {
        "dashboard", "setup", "subscription", "subscription-success", "subscription-failed", "billing", "admin", "manager",
        "kitchen", "sales", "reports", "dishes", "categories", "tables",
        "settings", "staff", "availability", "qr",
    }
    is_html_page = page.endswith(".html") or page in clean_aliases
    if not is_html_page:
        return await call_next(request)

    protected = {
        "dashboard.html", "setup.html", "menu.html", "subscription.html",
        "subscription-success.html", "subscription-failed.html",
        "billing.html", "admin.html", "manager.html", "kitchen.html",
        "sales.html", "reports.html", "dishes.html", "categories.html",
        "tables.html", "settings.html", "staff.html", "availability.html",
        "qr.html", "departments.html",
    }
    page_key = page if page.endswith(".html") else (page + ".html")
    if page_key not in protected:
        return await call_next(request)

    # Protected HTML page: validate the JWT and check role.
    # We do NOT open a DB connection here — the JWT already contains role,
    # tenantId and outletId signed by the server.  A stolen/forged token is
    # rejected by the HMAC check; a revoked account will be caught on the next
    # API call by require_staff (which uses the 30-second in-process cache).
    # This trades one DB round-trip per page load for a pure-CPU HMAC verify,
    # which is negligible and keeps page navigation snappy.
    from app.services.auth import decode_token, token_from_request
    token = token_from_request(request)
    try:
        if not token:
            raise ValueError("no token")
        payload = decode_token(token)   # raises on bad HMAC or expiry
        role = payload.get("role", "")
        allowed = {
            "admin.html":        {"admin"},
            "manager.html":      {"admin", "manager"},
            "reports.html":      {"admin", "manager"},
            "kitchen.html":      {"admin", "manager", "kitchen"},
            "availability.html": {"admin", "manager"},
            "qr.html":           {"admin", "manager"},
            "dishes.html":       {"admin", "manager"},
            "categories.html":   {"admin", "manager"},
            "tables.html":       {"admin", "manager"},
            "settings.html":     {"admin"},
            "staff.html":        {"admin"},
            "sales.html":        {"admin", "manager"},
        }
        if role not in allowed.get(page_key, {"admin"}):
            raise ValueError(f"role {role!r} not allowed for {page_key}")
    except Exception as guard_exc:
        import logging as _log
        _log.getLogger("waiter.guard").warning(
            "Page guard blocked %s: %s", page_key, guard_exc
        )
        return RedirectResponse(url="/login.html", status_code=302)

    # Subscription is a tenant property: an expired tenant gets no admin pages
    # except the billing pages (_BILLING_PAGES), where it can see why and pay.
    # Uses the shared per-tenant cache, so this is normally no DB round-trip.
    # Infra errors fail open here; the API layer (middleware + require_staff)
    # still rejects the data calls the page would make.
    try:
        sub = await subscription.get_state_standalone(int(payload["tenantId"]))
    except Exception:
        logger.exception("Subscription page check failed; deferring to API layer.")
        sub = None
    if sub is not None and sub.blocked and page_key not in _BILLING_PAGES:
        # The admin is the one who can fix it, so send them to the plans page.
        if payload.get("role") == "admin":
            slug = payload.get("restaurantSlug") or ""
            target = "/subscription.html" + (("?r=" + quote(slug)) if slug else "")
            return RedirectResponse(url=target, status_code=302)
        return RedirectResponse(url="/login.html?reason=subscription_expired", status_code=302)

    return await call_next(request)


# Pages an EXPIRED tenant must still reach in order to see its status and pay.
# (Defined at module level; used by protect_admin_pages at request time.)
_BILLING_PAGES = {"subscription.html", "subscription-success.html", "subscription-failed.html"}

# Staff-only API areas. Matching is segment-aware so "/manager" does not catch
# "/manager-login". Routes that also depend on require_staff (e.g. POST
# /pay/upi) are covered there as well; this is the early, global gate.
_STAFF_API_PREFIXES = (
    "/manager", "/reports", "/crawl", "/staff", "/orders", "/close-table",
    "/qr/token", "/events/board", "/kitchen",
)


def _is_staff_api(path: str, method: str) -> bool:
    if any(path == p or path.startswith(p + "/") for p in _STAFF_API_PREFIXES):
        return True
    # Guest endpoints share the /order prefix: POST /order and /order/parse.
    if path.startswith("/order/") and path != "/order/parse":
        return True
    if method == "POST" and path in ("/pay/upi", "/pay/mode", "/postpaid/settle"):
        return True
    return False


@app.middleware("http")
async def subscription_guard(request: Request, call_next):
    """Block staff API calls from tenants whose subscription has lapsed.

    Runs for already-logged-in users too, since it re-evaluates the tenant on
    every request instead of trusting the JWT. Requests without a valid token
    pass through untouched and get their 401 from require_staff.
    """
    if not _is_staff_api(request.url.path, request.method):
        return await call_next(request)

    from app.services.auth import decode_token, token_from_request
    token = token_from_request(request)
    if not token:
        return await call_next(request)
    try:
        tenant_id = int(decode_token(token)["tenantId"])
    except Exception:
        return await call_next(request)

    try:
        sub = await subscription.get_state_standalone(tenant_id)
    except Exception:
        logger.exception("Subscription check failed; deferring to require_staff.")
        return await call_next(request)

    if sub is not None and sub.blocked:
        code = subscription.block_code(sub)
        return JSONResponse(
            status_code=402,
            content={"detail": sub.message, "code": code, "status": sub.effective_status},
            headers={"X-Subscription-Code": code},
        )

    response = await call_next(request)
    if sub is not None and sub.warning:
        response.headers["X-Subscription-Warning"] = sub.warning
    return response

app.include_router(session_routes.router)
app.include_router(auth_routes.router)
app.include_router(qr_routes.router)
app.include_router(crawl_routes.router)
app.include_router(menu_routes.router)
app.include_router(department_routes.router)
app.include_router(ask_routes.router)
app.include_router(bill_routes.router)
app.include_router(pay_routes.router)
app.include_router(postpaid_routes.router)
app.include_router(order_routes.router)
app.include_router(events_routes.router)
app.include_router(report_routes.router)
app.include_router(manager_routes.router)
app.include_router(staff_routes.router)
app.include_router(subscription_routes.router)
app.include_router(voice_routes.router)

@app.get("/login", include_in_schema=False)
async def login_page_alias():
    return RedirectResponse(url="/login.html")

@app.get("/forgot-password", include_in_schema=False)
async def forgot_password_page():
    return FileResponse(os.path.join(STATIC_DIR, "forgot-password.html"))

@app.get("/reset-password", include_in_schema=False)
async def reset_password_page():
    return FileResponse(os.path.join(STATIC_DIR, "reset-password.html"))

@app.get("/manager-login", include_in_schema=False)
@app.get("/manager-login.html", include_in_schema=False)
async def manager_login_page():
    return FileResponse(os.path.join(STATIC_DIR, "manager-login.html"))

@app.get("/kitchen-login", include_in_schema=False)
@app.get("/kitchen-login.html", include_in_schema=False)
async def kitchen_login_page():
    return FileResponse(os.path.join(STATIC_DIR, "kitchen-login.html"))


@app.get("/health", tags=["meta"])
async def health():
    return {"status": "ok", "llm_enabled": settings.llm_enabled}


@app.get("/config.js", tags=["meta"])
async def widget_config(request: Request, db: AsyncSession = Depends(get_db)):
    """Expose public widget config and resolve a slug to its display name."""
    display_name = settings.restaurant_name
    slug = (request.query_params.get("r") or "").strip().lower()
    if slug:
        rest = await repo.get_restaurant_by_slug(db, slug)
        if rest:
            display_name = rest.get("name") or display_name
    body = "window.WAITER_CONFIG = " + json.dumps({
        "apiBase": "", "restaurant": slug or "demo", "currency": settings.currency,
        "name": display_name,
    }) + ";"
    return Response(content=body, media_type="application/javascript")


@app.get("/widget.js", tags=["meta"])
async def widget_js():
    """Serve the widget with no-cache headers.

    The embeddable widget changes often and must never be stale in a guest's
    browser, so we disable caching here instead of relying on StaticFiles
    (which sends cacheable responses).
    """
    path = os.path.join(STATIC_DIR, "widget.js")
    if not os.path.isfile(path):
        return Response(status_code=404)
    with open(path, "r", encoding="utf-8") as fh:
        body = fh.read()
    return Response(
        content=body,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


# Serve the embeddable widget + demo pages (mounted last so API wins).
if os.path.isdir(STATIC_DIR):
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
