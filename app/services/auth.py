"""JWT authentication, password hashing, and audit helpers for merchant users."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Optional

from fastapi import HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.config import settings


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str) -> str:
    if len(password) < 10:
        raise ValueError("Password must be at least 10 characters.")
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256$310000${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, rounds, salt, expected = encoded.split("$", 3)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(rounds))
        return algo == "pbkdf2_sha256" and hmac.compare_digest(_b64(actual), expected)
    except (ValueError, TypeError):
        return False


def issue_token(*, user_id: int, tenant_id: int, outlet_id: int, role: str, subscription_status: str, restaurant_slug: str = "") -> str:
    now = int(time.time())
    payload = {"userId": user_id, "tenantId": tenant_id, "outletId": outlet_id, "restaurantSlug": restaurant_slug, "role": role,
               "subscriptionStatus": subscription_status, "exp": now + settings.auth_token_ttl_seconds}
    header = {"alg": "HS256", "typ": "JWT"}
    encoded = f"{_b64(json.dumps(header, separators=(',', ':')).encode())}.{_b64(json.dumps(payload, separators=(',', ':')).encode())}"
    signature = hmac.new(settings.auth_jwt_secret.encode(), encoded.encode(), hashlib.sha256).digest()
    return f"{encoded}.{_b64(signature)}"


def create_reset_token() -> tuple[str, str]:
    raw = secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode()).hexdigest()

def decode_token(token: str) -> dict[str, Any]:
    try:
        head, body, signature = token.split(".", 2)
        expected = hmac.new(settings.auth_jwt_secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(_unb64(signature), expected):
            raise ValueError
        payload = json.loads(_unb64(body))
        if int(payload["exp"]) <= int(time.time()):
            raise HTTPException(status_code=401, detail="Token expired.")
        return payload
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid authentication token.") from exc


def _is_waiter_path(path: str) -> bool:
    return (
        path == "/waiter" or path == "/waiter.html" or path.startswith("/waiter/")
        or path == "/rooms" or path == "/rooms.html" or path.startswith("/rooms/")
    )


def _is_waiter_request(request: Request) -> bool:
    """True for waiter pages/APIs, including identity calls made by them."""
    if _is_waiter_path(request.url.path):
        return True
    if request.url.path not in {"/auth/me", "/auth/logout"}:
        return False
    from urllib.parse import urlsplit

    try:
        referer_path = urlsplit(request.headers.get("referer", "")).path
    except ValueError:
        return False
    return _is_waiter_path(referer_path)


def waiter_cookie_name() -> str:
    """Separate cookie so another portal login cannot replace a waiter session."""
    return settings.auth_cookie_name + "_waiter"


def auth_cookie_name_for_request(request: Request) -> str:
    if request.url.path in {"/auth/me", "/auth/logout"}:
        if (
            not request.cookies.get(settings.auth_cookie_name)
            and request.cookies.get(waiter_cookie_name())
        ):
            return waiter_cookie_name()
    return waiter_cookie_name() if _is_waiter_request(request) else settings.auth_cookie_name


def token_from_request(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if request.url.path == "/events/board":
        # Kitchen, manager and waiter share this SSE endpoint. A waiter
        # session may be the only staff cookie in this browser.
        return (
            request.cookies.get(settings.auth_cookie_name)
            or request.cookies.get(waiter_cookie_name())
        )
    cookie_name = auth_cookie_name_for_request(request)
    token = request.cookies.get(cookie_name)
    if token is None and cookie_name != settings.auth_cookie_name:
        # Managers/admins may still use the waiter surface through the shared
        # staff cookie when they have not created a separate waiter session.
        token = request.cookies.get(settings.auth_cookie_name)
    if token is None and cookie_name == settings.auth_cookie_name:
        # Identity/logout fallback for a browser with only a waiter session.
        token = request.cookies.get(waiter_cookie_name())
    return token


async def audit(db: AsyncSession, event_type: str, *, user_id: Optional[int] = None, tenant_id: Optional[int] = None, detail: Optional[dict] = None, request: Optional[Request] = None) -> None:
    await db.execute(text("INSERT INTO audit_logs (event_type, user_id, tenant_id, detail, client_ip) VALUES (:event, :uid, :tid, CAST(:detail AS JSONB), :ip)"), {
        "event": event_type, "uid": user_id, "tid": tenant_id, "detail": json.dumps(detail or {}),
        "ip": request.client.host if request and request.client else None,
    })
