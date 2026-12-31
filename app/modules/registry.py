"""Router manifests for each independently deployable product module.

Imports are intentionally local to each manifest. Starting one product app
must not import another product's route code.
"""
from __future__ import annotations

from fastapi import APIRouter


def customer_routers() -> list[APIRouter]:
    """Guest menu, session, payment and ordering surface only."""
    from app.modules.customer.order_routes import router as customer_order_router
    from app.routes import (
        ask_routes,
        bill_routes,
        events_routes,
        menu_routes,
        pay_routes,
        postpaid_routes,
        qr_routes,
        session_routes,
    )

    return [
        session_routes.router,
        qr_routes.customer_router,
        menu_routes.router,
        ask_routes.router,
        bill_routes.router,
        pay_routes.customer_router,
        postpaid_routes.customer_router,
        customer_order_router,
        events_routes.customer_router,
    ]


def kitchen_routers() -> list[APIRouter]:
    """Kitchen queue, item lifecycle, voice and staff realtime surface."""
    from app.modules.kitchen.order_routes import router as kitchen_order_router
    from app.routes import (
        auth_routes,
        events_routes,
        menu_routes,
        subscription_routes,
        voice_routes,
    )

    return [
        auth_routes.staff_router,
        menu_routes.router,
        kitchen_order_router,
        voice_routes.router,
        events_routes.staff_router,
        subscription_routes.router,
    ]


def manager_routers() -> list[APIRouter]:
    """Manager orders, menu, reports, payments and staff realtime surface."""
    from app.modules.manager.order_routes import router as manager_order_router
    from app.routes import (
        auth_routes,
        department_routes,
        events_routes,
        invoice_routes,
        manager_routes,
        menu_routes,
        pay_routes,
        postpaid_routes,
        qr_routes,
        report_routes,
        staff_routes,
        subscription_routes,
    )

    return [
        auth_routes.staff_router,
        menu_routes.router,
        manager_routes.router,
        manager_order_router,
        report_routes.router,
        invoice_routes.router,
        department_routes.router,
        qr_routes.staff_router,
        pay_routes.staff_router,
        postpaid_routes.staff_router,
        staff_routes.router,
        events_routes.staff_router,
        subscription_routes.router,
    ]


def waiter_routers() -> list[APIRouter]:
    """Waiter table service, order taking, serving and settlement."""
    from app.modules.waiter.order_routes import router as waiter_order_router
    from app.routes import auth_routes, events_routes

    return [
        auth_routes.staff_router,
        waiter_order_router,
        events_routes.staff_router,
    ]


def rooms_routers() -> list[APIRouter]:
    """Booking-level room-service food orders and separate food bills."""
    from app.modules.rooms.order_routes import router as rooms_order_router
    from app.routes import auth_routes

    return [
        auth_routes.staff_router,
        rooms_order_router,
    ]


def combined_routers() -> list[APIRouter]:
    """All modules plus admin-only platform routes, for the existing deploy."""
    from app.routes import auth_routes, crawl_routes, staff_routes

    groups = [
        customer_routers(),
        kitchen_routers(),
        manager_routers(),
        waiter_routers(),
        rooms_routers(),
        [auth_routes.admin_router, crawl_routes.router, staff_routes.router],
    ]
    seen: set[int] = set()
    combined: list[APIRouter] = []
    for group in groups:
        for router in group:
            if id(router) in seen:
                continue
            seen.add(id(router))
            combined.append(router)
    return combined