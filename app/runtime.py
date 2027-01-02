"""Shared ASGI runtime for the combined app and standalone modules.

Module entry points choose their own routers and HTML pages. Database,
authentication, subscription and realtime infrastructure stays shared so an
order placed by a customer is immediately visible to Kitchen, Waiter and
Manager.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Iterable, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.gzip import GZipMiddleware

from app.config import settings
from app.db import repository as repo
from app.db.database import (
    applied_migrations,
    check_db,
    dispose_db,
)
from app.logging_config import configure_logging
from app.routes.deps import get_db
from app.services import subscription
from app.services import entitlements
from app.services.realtime_hub import hub as realtime_hub

configure_logging(settings.log_level, settings.log_json)
logger = logging.getLogger("waiter")

STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")

# HTML pages owned by each standalone product. Shared JS/CSS/images are still
# served by every app; only product pages are blocked across module boundaries.
MODULE_PAGES = {
    "customer": {"index.html", "modules.html"},
    "kitchen": {
        "kitchen.html", "kitchen-kot.html", "kitchen-login.html", "login.html",
        "forgot-password.html", "reset-password.html", "modules.html",
    },
    "manager": {
        "manager.html", "manager-login.html", "login.html",
        "forgot-password.html", "reset-password.html",
        "availability.html", "dishes.html", "categories.html",
        "tables.html", "qr.html", "reports.html", "ca-reports.html",
        "subscription.html", "subscription-success.html",
        "subscription-failed.html",
        "settings.html", "staff.html", "modules.html",
    },
    "waiter": {
        "waiter.html", "waiter-login.html",
        "forgot-password.html", "reset-password.html", "modules.html",
    },
    "rooms": {
        "rooms.html", "rooms-login.html",
        "forgot-password.html", "reset-password.html", "modules.html",
    },
}

_BILLING_PAGES = {
    "subscription.html", "subscription-success.html", "subscription-failed.html"
}

_STAFF_API_PREFIXES = (
    "/manager", "/reports", "/invoicing", "/crawl", "/staff", "/orders", "/close-table",
    "/qr/token", "/events/board", "/kitchen",
    "/waiter",
)


def _is_staff_api(path: str, method: str) -> bool:
    if any(path == p or path.startswith(p + "/") for p in _STAFF_API_PREFIXES):
        return True
    if path.startswith("/order/") and path != "/order/parse":
        return True
    if method == "POST" and path in ("/pay/upi", "/pay/mode", "/postpaid/settle"):
        return True
    return False


class _GZipSkipEvents:
    """Compress normal responses without buffering SSE event streams."""

    def __init__(self, app):
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1000, compresslevel=5)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path", "").startswith("/events/"):
            await self.app(scope, receive, send)
        else:
            await self.gzip(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        if settings.db_auto_migrate:
            # Apply the baseline plus every versioned migration. The
            # migration runner takes a PostgreSQL advisory lock, so several
            # IIS module processes can start concurrently without racing.
            from scripts.migrate import up as run_migrations

            await run_migrations()
            logger.info("Database migrations applied at startup.")
        elif settings.db_startup_check:
            await check_db()
            logger.info(
                "Database reachable; automatic migrations disabled. "
                "Run scripts/migrate.py during deployment."
            )
        else:
            logger.warning("Database startup check disabled by configuration.")
    except Exception:
        logger.exception("DB startup failed; refusing to start.")
        raise
    realtime_hub.start()
    yield
    await realtime_hub.stop()
    await dispose_db()


# PostgreSQL "data exception" codes that only unusable input produces: wrong or
# out-of-range values, bad dates, and characters the database cannot store.
_BAD_INPUT_SQLSTATES = {"22000", "22003", "22007", "22008", "22021", "22P02", "22P05"}
async def _bad_data_handler(request: Request, exc: DBAPIError):
    if getattr(exc.orig, "sqlstate", None) not in _BAD_INPUT_SQLSTATES:
        raise exc
    logger.warning("Rejected invalid input on %s: %s", request.url.path, str(exc.orig)[:200])
    return JSONResponse(
        status_code=422,
        content={"detail": "The request contains a value that is invalid or out of range."},
    )
def create_app(
    module: str,
    routers: Iterable[APIRouter],
    *,
    title: Optional[str] = None,
) -> FastAPI:
    """Build one deployable app from module-owned routers."""
    if module != "combined" and module not in MODULE_PAGES:
        raise ValueError(f"Unknown module: {module}")

    app = FastAPI(
        title=title or f"{settings.app_name} ({module})",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.module = module
    app.add_exception_handler(DBAPIError, _bad_data_handler)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        # "*" serves the embedded widget, which sends no cookies. Allowing
        # credentials there would let any site act as a signed-in user.
        allow_credentials=settings.cors_origin_list != ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(_GZipSkipEvents)

    @app.middleware("http")
    async def protect_pages(request: Request, call_next):
        path = request.url.path
        page = path.rsplit("/", 1)[-1]

        clean_aliases = {
            "dashboard", "setup", "subscription", "subscription-success",
            "subscription-failed", "billing", "admin", "manager", "kitchen",
            "sales", "reports", "dishes", "categories", "tables", "settings",
            "staff", "availability", "qr", "ca-reports",
            "waiter", "rooms",
        }
        # Aliases match whole paths only, so API paths such as
        # /reports/dashboard are left alone. /reports and /staff are APIs.
        alias = path.strip("/")
        is_html_page = page.endswith(".html") or (
            alias in clean_aliases - {"reports", "staff"}
        )
        if not is_html_page:
            return await call_next(request)

        page_key = page if page.endswith(".html") else page + ".html"

        # A standalone module must not serve another product's UI, even when
        # the caller has a valid staff cookie.
        if module != "combined" and page_key not in MODULE_PAGES[module]:
            return Response(status_code=404)

        protected = {
            "dashboard.html", "setup.html", "menu.html", "subscription.html",
            "subscription-success.html", "subscription-failed.html",
            "billing.html", "admin.html", "manager.html", "kitchen.html",
            "kitchen-kot.html",
            "sales.html", "reports.html", "dishes.html", "categories.html",
            "tables.html", "settings.html", "staff.html", "availability.html",
            "qr.html", "departments.html", "ca-reports.html",
            "waiter.html", "rooms.html", "modules.html",
        }
        if page_key not in protected:
            return await call_next(request)

        from app.services.auth import decode_token, token_from_request

        login_path = {
            "kitchen": "/kitchen-login",
            "manager": "/manager-login",
            "waiter": "/waiter-login",
            "rooms": "/rooms-login",
        }.get(module, "/login.html")
        token = token_from_request(request)
        try:
            if not token:
                raise ValueError("no token")
            payload = decode_token(token)
            role = payload.get("role", "")
            allowed = {
                "admin.html": {"admin"},
                "manager.html": {"admin", "manager"},
                "reports.html": {"admin", "manager"},
                "ca-reports.html": {"admin", "manager"},
                "kitchen.html": {"admin", "manager", "kitchen"},
                "kitchen-kot.html": {"admin", "manager", "kitchen"},
                "waiter.html": {"admin", "manager", "waiter"},
                "rooms.html": {"admin", "manager", "waiter"},
                "modules.html": {"admin", "manager"},
                "availability.html": {"admin", "manager"},
                "qr.html": {"admin", "manager"},
                "dishes.html": {"admin", "manager"},
                "categories.html": {"admin", "manager"},
                "tables.html": {"admin", "manager"},
                "settings.html": {"admin", "manager"},
                "staff.html": {"admin", "manager"},
                "sales.html": {"admin", "manager"},
            }
            if role not in allowed.get(page_key, {"admin"}):
                raise ValueError(f"role {role!r} not allowed for {page_key}")
        except Exception as guard_exc:
            logging.getLogger("waiter.guard").warning(
                "Page guard blocked %s: %s", page_key, guard_exc
            )
            return RedirectResponse(url=login_path, status_code=302)

        try:
            sub = await subscription.get_state_standalone(int(payload["tenantId"]))
        except Exception:
            logger.exception("Subscription page check failed; deferring to API layer.")
            sub = None
        if sub is not None and sub.blocked and page_key not in _BILLING_PAGES:
            if payload.get("role") == "admin":
                slug = payload.get("restaurantSlug") or ""
                target = "/subscription.html" + (
                    ("?r=" + quote(slug)) if slug else ""
                )
                return RedirectResponse(url=target, status_code=302)
            return RedirectResponse(
                url=login_path + "?reason=subscription_expired", status_code=302
            )

        page_module = entitlements.module_for_page(page_key)
        if page_module:
            from app.db.database import session_scope

            async with session_scope() as db:
                module_enabled = await entitlements.has_module(
                    db, int(payload["tenantId"]), page_module
                )
            if not module_enabled:
                return Response(
                    content=(
                        "<h1>Module not enabled</h1>"
                        f"<p>The {entitlements.MODULE_NAMES[page_module]} module "
                        "is not enabled for this account.</p>"
                    ),
                    status_code=403,
                    media_type="text/html",
                )

        return await call_next(request)

    @app.middleware("http")
    async def subscription_guard(request: Request, call_next):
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
                content={
                    "detail": sub.message,
                    "code": code,
                    "status": sub.effective_status,
                },
                headers={"X-Subscription-Code": code},
            )

        response = await call_next(request)
        if sub is not None and sub.warning:
            response.headers["X-Subscription-Warning"] = sub.warning
        return response

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        request_id = (
            incoming
            if re.fullmatch(r"[A-Za-z0-9-]{8,64}", incoming)
            else uuid.uuid4().hex
        )
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = int((time.perf_counter() - started) * 1000)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), geolocation=(), microphone=(self)"
        )
        if settings.is_production and settings.auth_cookie_secure:
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )
        if not request.url.path.startswith(
            ("/css/", "/js/", "/Images/", "/sounds/")
        ):
            logger.info(
                "http request",
                extra={
                    "app_module": module,
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": duration_ms,
                },
            )
        return response

    for router in routers:
        app.include_router(router)

    @app.get("/health", tags=["meta"])
    @app.get("/health/live", tags=["meta"])
    async def health():
        return {
            "status": "ok",
            "module": module,
            "llm_enabled": settings.llm_enabled,
            "realtime_mode": settings.realtime_mode,
        }

    @app.get("/health/ready", tags=["meta"])
    async def readiness():
        """Readiness for IIS/load-balancer probes: DB reachable and migrated."""
        try:
            await check_db()
            if not settings.db_auto_migrate:
                versions = await applied_migrations()
                if "000_baseline" not in versions:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "status": "not_ready",
                            "module": module,
                            "reason": "database migrations have not been applied",
                        },
                    )
            return {
                "status": "ready",
                "module": module,
                "realtime_live": realtime_hub.live,
            }
        except Exception:
            logger.exception("Readiness check failed for module=%s", module)
            return JSONResponse(
                status_code=503,
                content={
                    "status": "not_ready",
                    "module": module,
                    "reason": "database unavailable",
                },
            )

    @app.get("/config.js", tags=["meta"])
    async def widget_config(
        request: Request, db: AsyncSession = Depends(get_db, scope="function")
    ):
        """Expose public widget config and resolve a slug to its display name."""
        display_name = settings.restaurant_name
        slug = (request.query_params.get("r") or "").strip().lower()
        if slug:
            rest = await repo.get_restaurant_by_slug(db, slug)
            if rest:
                display_name = rest.get("name") or display_name
        body = "window.WAITER_CONFIG = " + json.dumps({
            "apiBase": "",
            "restaurant": slug or "demo",
            "currency": settings.currency,
            "name": display_name,
            "onlinePayments": settings.online_payments_enabled,
        }) + ";"
        return Response(content=body, media_type="application/javascript")

    @app.get("/widget.js", tags=["meta"])
    async def widget_js():
        """Serve the widget with no-cache headers."""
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

    if module in {"combined", "kitchen"}:
        @app.get("/kitchen-login", include_in_schema=False)
        @app.get("/kitchen-login.html", include_in_schema=False)
        async def kitchen_login_page():
            return FileResponse(os.path.join(STATIC_DIR, "kitchen-login.html"))

    if module in {"combined", "manager"}:
        @app.get("/manager-login", include_in_schema=False)
        @app.get("/manager-login.html", include_in_schema=False)
        async def manager_login_page():
            return FileResponse(os.path.join(STATIC_DIR, "manager-login.html"))

    if module in {"combined", "waiter"}:
        @app.get("/waiter-login", include_in_schema=False)
        @app.get("/waiter-login.html", include_in_schema=False)
        async def waiter_login_page():
            return FileResponse(os.path.join(STATIC_DIR, "waiter-login.html"))

    if module in {"combined", "rooms"}:
        @app.get("/rooms-login", include_in_schema=False)
        @app.get("/rooms-login.html", include_in_schema=False)
        async def rooms_login_page():
            return FileResponse(os.path.join(STATIC_DIR, "rooms-login.html"))

    if module != "customer":
        @app.get("/login", include_in_schema=False)
        async def login_page_alias():
            return RedirectResponse(url="/login.html")

        @app.get("/forgot-password", include_in_schema=False)
        async def forgot_password_page():
            return FileResponse(os.path.join(STATIC_DIR, "forgot-password.html"))

        @app.get("/reset-password", include_in_schema=False)
        async def reset_password_page():
            return FileResponse(os.path.join(STATIC_DIR, "reset-password.html"))

    if module == "kitchen":
        @app.get("/", include_in_schema=False)
        async def kitchen_root():
            return RedirectResponse(url="/kitchen.html")
    elif module == "manager":
        @app.get("/", include_in_schema=False)
        async def manager_root():
            return RedirectResponse(url="/manager.html")
    elif module == "waiter":
        @app.get("/", include_in_schema=False)
        async def waiter_root():
            return RedirectResponse(url="/waiter.html")
    elif module == "customer":
        @app.get("/", include_in_schema=False)
        async def customer_root():
            return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    if os.path.isdir(STATIC_DIR):
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")

    return app