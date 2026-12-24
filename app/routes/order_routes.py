"""Backward-compatible aggregate of the order-owning modules.

Customer, Kitchen, Manager and Waiter each own their order routes under
``app.modules``. This aggregate exists only for callers that still import the
old combined router; the standalone apps never mount it.
"""
from fastapi import APIRouter

from app.modules.customer.order_routes import router as customer_router
from app.modules.kitchen.order_routes import router as kitchen_router
from app.modules.manager.order_routes import router as manager_router
from app.modules.waiter.order_routes import router as waiter_router

router = APIRouter(tags=["orders"])
router.include_router(customer_router)
router.include_router(kitchen_router)
router.include_router(manager_router)
router.include_router(waiter_router)