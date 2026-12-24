"""Versioned database migrations for local, offline and cloud deployments.

Usage:
    python -m scripts.migrate up       # apply baseline + pending migrations
    python -m scripts.migrate status   # show applied/pending versions

The baseline (000_baseline) is the idempotent schema used by the original
application. Subsequent changes live in migrations/NNN_name.sql and are
recorded in schema_migrations with a checksum. A changed checksum is an error,
not something to silently re-apply.
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import sys
from pathlib import Path

from sqlalchemy import text

from app.config import settings
from app.db.database import _SCHEMA_STATEMENTS, dispose_db, engine

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
LOCK_KEY = 7_426_190_332
BASELINE_VERSION = "000_baseline"
_FILE_RE = re.compile(r"^(\d{3}_[a-z0-9_]+)\.sql$")


def _checksum(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _baseline_checksum() -> str:
    return _checksum("\n".join(_SCHEMA_STATEMENTS))


def _migration_files() -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if path.name.endswith(".down.sql"):
            continue
        match = _FILE_RE.match(path.name)
        if not match:
            continue
        files.append((match.group(1), path))
    return files


async def _applied(conn) -> dict[str, str]:
    await conn.execute(text("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    TEXT PRIMARY KEY,
            checksum   TEXT NOT NULL,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """))
    rows = (await conn.execute(
        text("SELECT version, checksum FROM schema_migrations")
    )).all()
    return {row[0]: row[1] for row in rows}


async def _apply_baseline(conn) -> None:
    for statement in _SCHEMA_STATEMENTS:
        sql = (
            statement.format(dim=settings.embedding_dim)
            if "{dim}" in statement
            else statement
        )
        await conn.execute(text(sql))


async def _apply_file(conn, path: Path) -> None:
    # SQLAlchemy's asyncpg dialect prepares statements even for
    # exec_driver_sql, and PostgreSQL rejects multiple commands in a prepared
    # statement. Use the underlying asyncpg connection, whose simple-query
    # path accepts a complete .sql file with several statements.
    sql = path.read_text(encoding="utf-8")
    raw = await conn.get_raw_connection()
    driver = getattr(raw, "driver_connection", None)
    if driver is None:
        raise RuntimeError("Could not access the native asyncpg connection.")
    await driver.execute(sql)


async def up() -> int:
    files = _migration_files()
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})
        applied = await _applied(conn)

        baseline_checksum = _baseline_checksum()
        if BASELINE_VERSION not in applied:
            print(f"Applying {BASELINE_VERSION} ...", flush=True)
            await _apply_baseline(conn)
            await conn.execute(
                text(
                    "INSERT INTO schema_migrations (version, checksum) "
                    "VALUES (:version, :checksum)"
                ),
                {"version": BASELINE_VERSION, "checksum": baseline_checksum},
            )
        else:
            # The baseline is a snapshot for fresh installs. Existing installs
            # are brought forward by the versioned migrations below, so a
            # newer baseline snapshot is not an error.
            print(
                f"{BASELINE_VERSION} already applied; "
                "versioned migrations will bring the schema current.",
                flush=True,
            )

        for version, path in files:
            checksum = _checksum(path.read_text(encoding="utf-8"))
            if version in applied:
                if applied[version] != checksum:
                    raise RuntimeError(
                        f"{path.name} changed after it was applied. "
                        "Create a new migration instead of editing history."
                    )
                continue
            print(f"Applying {version} ...", flush=True)
            await _apply_file(conn, path)
            await conn.execute(
                text(
                    "INSERT INTO schema_migrations (version, checksum) "
                    "VALUES (:version, :checksum)"
                ),
                {"version": version, "checksum": checksum},
            )

    print("Database migrations complete.")
    return 0


async def status() -> int:
    files = _migration_files()
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK_KEY})
        applied = await _applied(conn)
        print(f"{BASELINE_VERSION}: {'applied' if BASELINE_VERSION in applied else 'pending'}")
        for version, _path in files:
            print(f"{version}: {'applied' if version in applied else 'pending'}")
    return 0


async def main(command: str) -> int:
    try:
        if command == "up":
            return await up()
        if command == "status":
            return await status()
        print(__doc__)
        return 2
    finally:
        await dispose_db()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "up"
    raise SystemExit(asyncio.run(main(cmd)))