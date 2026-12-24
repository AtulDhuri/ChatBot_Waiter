"""Independently runnable product modules.

Each module owns its HTTP surface and can be started as its own ASGI app.
Shared database, authentication and realtime code remains platform
infrastructure; business data is deliberately not split between databases.
"""