"""Is a row visible in the database when the client receives the 2xx response?"""
import asyncio
import uuid

import asyncpg
import httpx
from sqlalchemy.engine import make_url

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import settings  # noqa: E402

URL = make_url(settings.database_url)
assert URL.port == 5499, "Run through stress/sandbox.py"


async def main():
    conn = await asyncpg.connect(host=URL.host, port=URL.port, user=URL.username,
                                 password=URL.password, database=URL.database)
    slug = f"stress-probe-{uuid.uuid4().hex[:6]}"
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8010", timeout=30) as c:
        r = await c.post("/auth/register", json={"email": f"{slug}@example.test", "password": "Stress-Test-Pass-1",
                                                 "restaurant": slug, "name": slug})
        auth = {"Authorization": "Bearer " + r.cookies["dineos_access"]}
        c.cookies.clear()
        await asyncio.sleep(0.5)
        missing = login_failed = 0
        for i in range(50):
            name = f"k{i}-{slug}"
            r = await c.post("/staff", headers=auth, json={"name": name, "username": name,
                             "email": f"{name}@example.test", "password": "Stress-Test-Pass-1", "role": "kitchen"})
            assert r.status_code == 200, r.text
            if i % 2:
                missing += not await conn.fetchval("SELECT 1 FROM users WHERE username=$1", name)
            else:
                r = await c.post("/auth/kitchen-login", json={"username": name, "password": "Stress-Test-Pass-1"})
                c.cookies.clear()
                login_failed += r.status_code != 200
        print(f"row not yet committed when 200 arrived: {missing}/25")
        print(f"immediate login with the new account failed: {login_failed}/25")
    await conn.close()


asyncio.run(main())
