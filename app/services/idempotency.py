"""Idempotency keys for order submission.

Both calls run in the caller's transaction, so a failed order releases its key.
A concurrent request with the same key waits on the insert until the first one
commits, then receives the stored response.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def claim(
    db: AsyncSession, restaurant_id: int, key: str, payload: Any
) -> Optional[Dict[str, Any]]:
    """Reserve ``key``. Returns the earlier response if it was already used."""
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    params = {"rid": restaurant_id, "key": key, "hash": digest}
    claimed = (await db.execute(text(
        "INSERT INTO order_requests (restaurant_id, request_key, request_hash) "
        "VALUES (:rid, :key, :hash) ON CONFLICT DO NOTHING RETURNING 1"
    ), params)).first()
    if claimed:
        return None
    previous = (await db.execute(text(
        "SELECT request_hash, response FROM order_requests "
        "WHERE restaurant_id = :rid AND request_key = :key"
    ), params)).mappings().first()
    if previous["request_hash"] != digest:
        raise HTTPException(status_code=409, detail="This request ID was already used for a different order.")
    return previous["response"]


async def save(db: AsyncSession, restaurant_id: int, key: str, response: Dict[str, Any]) -> None:
    await db.execute(text(
        "UPDATE order_requests SET response = CAST(:response AS JSONB) "
        "WHERE restaurant_id = :rid AND request_key = :key"
    ), {"rid": restaurant_id, "key": key, "response": json.dumps(response, default=str)})
