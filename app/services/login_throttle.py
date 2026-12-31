"""Limit password guessing, using the FAILED_LOGIN rows in audit_logs.

Stored in the database so every process and module app shares one count.
Keyed on the client address too, so a stranger cannot lock a user out from
their own device.
"""
from __future__ import annotations

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.auth import audit

WINDOW_MINUTES = 15
MAX_PER_ACCOUNT = 5   # one address guessing one account
MAX_PER_ADDRESS = 30  # one address trying many accounts


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


async def check(db: AsyncSession, request: Request, identifier: str) -> None:
    """Raise 429 once the limit is reached. Call before verifying a password."""
    ip = _ip(request)
    # Serialise attempts from one address so parallel guesses cannot all pass
    # the count before any of them is recorded. Released at commit/rollback.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": "login:" + ip})
    row = (await db.execute(text("""
        SELECT count(*) AS by_address,
               count(*) FILTER (WHERE detail->>'throttle_key' = :key) AS by_account
          FROM audit_logs
         WHERE event_type = 'FAILED_LOGIN'
           AND created_at > now() - make_interval(mins => :mins)
           AND coalesce(client_ip, '') = :ip
           AND detail->>'throttle_key' IS NOT NULL
    """), {"key": identifier.strip().lower(), "ip": ip, "mins": WINDOW_MINUTES})).mappings().one()
    if row["by_account"] >= MAX_PER_ACCOUNT or row["by_address"] >= MAX_PER_ADDRESS:
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed sign-ins. Try again in {WINDOW_MINUTES} minutes.",
            headers={"Retry-After": str(WINDOW_MINUTES * 60)},
        )


async def record_failure(db: AsyncSession, request: Request, identifier: str, **detail) -> None:
    """Save a wrong-password attempt. Commits, because the 401 raised next
    would otherwise roll the record back."""
    await audit(db, "FAILED_LOGIN", request=request,
                detail={**detail, "throttle_key": identifier.strip().lower()})
    await db.commit()
