"""Standalone Kitchen / KOT ASGI application.

Run: uvicorn app.modules.kitchen.app:app --port 8002
"""
from app.modules.registry import kitchen_routers
from app.runtime import create_app

app = create_app("kitchen", kitchen_routers(), title="DineOS Kitchen")