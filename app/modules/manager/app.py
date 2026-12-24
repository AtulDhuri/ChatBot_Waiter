"""Standalone Manager ASGI application.

Run: uvicorn app.modules.manager.app:app --port 8003
"""
from app.modules.registry import manager_routers
from app.runtime import create_app

app = create_app("manager", manager_routers(), title="DineOS Manager")