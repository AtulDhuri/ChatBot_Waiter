"""Apply a SQL migration file against DATABASE_URL.

Usage:  python -m scripts.run_migration migrations/001_create_departments.sql
        python -m scripts.run_migration migrations/001_create_departments.down.sql
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from sqlalchemy import text

from app.db.database import dispose_db, engine


def _statements(sql: str) -> list[str]:
    lines = [ln for ln in sql.splitlines() if not ln.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]


async def main(path: str) -> None:
    stmts = _statements(Path(path).read_text(encoding="utf-8"))
    try:
        async with engine.begin() as conn:
            for stmt in stmts:
                await conn.execute(text(stmt))
        print(f"Applied {len(stmts)} statement(s) from {path}")
    finally:
        await dispose_db()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1]))
