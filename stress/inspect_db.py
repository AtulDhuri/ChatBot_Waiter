"""Read-only inspection of a database. Usage: python stress/inspect_db.py [dbname]

Every session is opened with default_transaction_read_only=on, so the server
rejects any write. No credentials are printed.
"""
import asyncio
import os
import sys

import asyncpg
from sqlalchemy.engine import make_url

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config import settings  # noqa: E402


async def main() -> None:
    url = make_url(settings.database_url)
    assert url.host in ("127.0.0.1", "localhost"), "Not a local server"
    name = sys.argv[1] if len(sys.argv) > 1 else url.database
    conn = await asyncpg.connect(
        host=url.host, port=url.port, user=url.username, password=url.password,
        database=name, server_settings={"default_transaction_read_only": "on"},
    )
    try:
        print("database:", name)
        print("server:", await conn.fetchval("SHOW server_version"),
              "| timezone:", await conn.fetchval("SHOW timezone"),
              "| max_connections:", await conn.fetchval("SHOW max_connections"))
        print("size:", await conn.fetchval("SELECT pg_size_pretty(pg_database_size(current_database()))"))
        print("can create db:", await conn.fetchval(
            "SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user"))
        print("other databases:", [r[0] for r in await conn.fetch(
            "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY 1")])
        print("other sessions on this db:", await conn.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()"))
        tables = [r[0] for r in await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1")]
        print("row counts:")
        for t in tables:
            print(f"  {t}: {await conn.fetchval(f'SELECT count(*) FROM public.{chr(34)}{t}{chr(34)}')}")
        if "schema_migrations" in tables:
            print("migrations:", [r[0] for r in await conn.fetch("SELECT version FROM schema_migrations ORDER BY 1")])

        print("integrity checks:")
        checks = {
            "duplicate order_no per outlet per day": """
                SELECT count(*) FROM (SELECT 1 FROM orders
                GROUP BY restaurant_id, order_no, created_at::date HAVING count(*) > 1) d""",
            "orders where subtotal+tax differs from total by > 1": """
                SELECT count(*) FROM orders WHERE abs(subtotal + tax - total) > 1""",
            "orders with no order_items": """
                SELECT count(*) FROM orders o WHERE NOT EXISTS
                (SELECT 1 FROM order_items i WHERE i.order_id = o.id)""",
            "negative order totals": "SELECT count(*) FROM orders WHERE total < 0",
            "PAID orders with no invoice, placed after the outlet's first invoice": """
                SELECT count(*) FROM orders o WHERE o.payment_status = 'verified' AND o.status <> 'cancelled'
                AND o.created_at > (SELECT min(issued_at) FROM invoices i WHERE i.restaurant_id = o.restaurant_id)
                AND NOT EXISTS (SELECT 1 FROM invoice_orders io WHERE io.order_id = o.id)""",
            "room bookings CLOSED with unpaid food": """
                SELECT count(DISTINCT b.id) FROM room_bookings b JOIN orders o ON o.booking_id = b.id
                WHERE b.status = 'CLOSED' AND o.status <> 'cancelled' AND o.payment_status <> 'verified'""",
        }
        for label, sql in checks.items():
            try:
                print(f"  {label}: {await conn.fetchval(sql)}")
            except Exception as exc:
                print(f"  {label}: could not run ({type(exc).__name__}: {exc})")
    finally:
        await conn.close()


asyncio.run(main())
