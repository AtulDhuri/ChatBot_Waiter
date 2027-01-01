"""Follow-up checks. Run through stress/sandbox.py with the server up."""
import asyncio
import collections
import importlib.util
import random
import sys
from pathlib import Path

import asyncpg
import httpx

spec = importlib.util.spec_from_file_location("s", Path(__file__).with_name("stress.py"))
source = Path(spec.origin).read_text(encoding="utf-8").replace("\nasyncio.run(main())\n", "\n")
s = importlib.util.module_from_spec(spec)
sys.modules["s"] = s
exec(compile(source, spec.origin, "exec"), s.__dict__)


async def main():
    s.db = await asyncpg.create_pool(host=s.URL.host, port=s.URL.port, user=s.URL.username,
                                     password=s.URL.password, database=s.URL.database, min_size=1, max_size=5)
    s.http = httpx.AsyncClient(base_url=s.BASE, timeout=60)

    print("invoicing on your outlets (copied data):", [tuple(r) for r in await s.db.fetch(
        "SELECT r.id, r.payment_mode, coalesce(x.setting_value::text LIKE '%\"enabled\": true%', false) "
        "FROM restaurants r LEFT JOIN restaurant_settings x ON x.restaurant_id=r.id AND x.setting_key='tax_profile' "
        "WHERE r.slug !~ '^(stress|inv|vt)-' ORDER BY r.id")])

    a = await s.Tenant("d", False).setup()
    await asyncio.sleep(16)

    made = collections.Counter()
    for _ in range(20):
        g = await a.guest()
        rs = await asyncio.gather(*(a.order(g) for _ in range(2)))
        made[sum(r.status_code == 200 for r in rs)] += 1
    print("double-tap with cart in the request (as the widget sends it), orders per trial:", dict(made))

    for screens in (2, 5, 10):
        status = collections.Counter()
        for _ in range(30):
            oid = (await a.waiter_order(a.table(), 6)).json()["order_id"]
            ids = [r["id"] for r in await s.db.fetch("SELECT id FROM order_items WHERE order_id=$1", oid)]

            def tap():
                return s.call("PATCH", f"/order/{oid}/items/{random.choice(ids)}", a.kitchen,
                              json={"status": random.choice(["preparing", "ready"])})

            def bulk():
                return s.call("POST", "/kitchen/items/status", a.kitchen,
                              json={"item_ids": random.sample(ids, len(ids)), "status": "preparing"})

            for r in await asyncio.gather(bulk(), *(tap() for _ in range(screens - 1))):
                status[r.status_code] += 1
        print(f"kitchen: {screens} simultaneous taps on one order, 30 rounds: {dict(status)}")

    await s.http.aclose()
    await s.db.close()


asyncio.run(main())
