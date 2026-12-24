"""Combined DineOS application entrypoint.

The four product modules also have independent ASGI entry points:

    app.modules.customer.app:app
    app.modules.kitchen.app:app
    app.modules.manager.app:app
    app.modules.waiter.app:app

This combined app remains for the existing single-service deployment.
"""
from app.modules.registry import combined_routers
from app.runtime import create_app

app = create_app("combined", combined_routers(), title="DineOS")