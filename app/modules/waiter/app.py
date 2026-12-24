"""Standalone Waiter ASGI application.

Run: uvicorn app.modules.waiter.app:app --port 8004
"""
from app.modules.registry import waiter_routers
from app.runtime import create_app

app = create_app("waiter", waiter_routers(), title="DineOS Waiter")