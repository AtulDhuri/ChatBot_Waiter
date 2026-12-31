"""Run a command against a disposable test database.

    python -m scripts.testdb pytest tests -q

Creates ``<DATABASE_URL database>_test`` on the same server if needed, applies
migrations to it, and runs the command with DATABASE_URL pointing there. The
configured database itself is never touched.
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import asyncpg
from sqlalchemy.engine import make_url


def _test_url():
    from app.config import settings

    # TEST_DATABASE_URL points at another local server, for installs whose
    # database role may not create databases.
    url = make_url(os.environ.get("TEST_DATABASE_URL") or settings.database_url)
    if url.host not in ("127.0.0.1", "localhost"):
        raise SystemExit("Refusing: DATABASE_URL is not a local server.")
    name = url.database if url.database.endswith("_test") else url.database + "_test"
    return url.set(database=name)


async def _ensure_database(url) -> None:
    conn = await asyncpg.connect(
        host=url.host, port=url.port, user=url.username,
        password=url.password, database="postgres",
    )
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", url.database):
            await conn.execute(f'CREATE DATABASE "{url.database}"')
            print(f"Created database {url.database}")
    finally:
        await conn.close()


def main() -> int:
    url = _test_url()
    asyncio.run(_ensure_database(url))
    env = {**os.environ, "DATABASE_URL": url.render_as_string(hide_password=False)}
    print(f"Using test database {url.database}")
    code = subprocess.call([sys.executable, "-m", "scripts.migrate", "up"], env=env)
    if code or len(sys.argv) < 2:
        return code
    return subprocess.call([sys.executable, "-m", *sys.argv[1:]], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
