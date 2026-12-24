"""Standalone customer ordering ASGI application.

Run: uvicorn app.modules.customer.app:app --port 8001
"""
from app.modules.registry import customer_routers
from app.runtime import create_app

app = create_app("customer", customer_routers(), title="DineOS Customer Ordering")