"""Standalone Rooms ASGI application.

Run: uvicorn app.modules.rooms.app:app --port 8005
"""
from app.modules.registry import rooms_routers
from app.runtime import create_app

app = create_app("rooms", rooms_routers(), title="DineOS Rooms")
