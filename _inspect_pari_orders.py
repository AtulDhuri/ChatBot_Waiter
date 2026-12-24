import asyncio
from sqlalchemy import text
from app.db.database import engine


async def main():
    async with engine.connect() as conn:
        restaurants = (await conn.execute(text(
            "SELECT id, slug, name FROM restaurants "
            "WHERE lower(slug) LIKE '%pari%' OR lower(name) LIKE '%pari%' "
            "ORDER BY id"
        ))).mappings().all()
        print("restaurants:", [dict(r) for r in restaurants])
        for restaurant in restaurants:
            rid = restaurant["id"]
            summary = (await conn.execute(text(
                "SELECT count(*) AS total, "
                "count(*) FILTER (WHERE closed_at IS NULL) AS open_orders, "
                "count(*) FILTER (WHERE closed_at IS NULL AND status <> 'cancelled') AS active_orders, "
                "min(created_at) AS oldest, max(created_at) AS newest "
                "FROM orders WHERE restaurant_id = :rid"
            ), {"rid": rid})).mappings().first()
            print("summary:", dict(summary))
            rows = (await conn.execute(text(
                "SELECT id, order_no, table_number, status, payment_status, "
                "created_at, closed_at "
                "FROM orders WHERE restaurant_id = :rid "
                "ORDER BY created_at DESC LIMIT 20"
            ), {"rid": rid})).mappings().all()
            for row in rows:
                print(dict(row))


asyncio.run(main())