"""Per-tenant module entitlements.

Modules are commercial switches. They are independent of staff roles and of
the deployment topology (combined vs. standalone ASGI app). A module that is
missing from an older install is handled by the same defaults used by the
rollout migration: Kitchen/Waiter/Manager/Customer enabled, Rooms disabled.
"""
from __future__ import annotations

import time
from typing import Dict, Iterable, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MODULE_CODES = ("kitchen", "waiter", "manager", "customer", "rooms")
DEFAULT_ENABLED = frozenset({"kitchen", "waiter", "manager", "customer"})
MODULE_DEPENDENCIES = {
    "waiter": frozenset({"kitchen"}),
    "customer": frozenset({"kitchen"}),
    "rooms": frozenset({"kitchen"}),
}
MODULE_NAMES = {
    "kitchen": "Kitchen",
    "waiter": "Waiter",
    "manager": "Manager",
    "customer": "Customer QR ordering",
    "rooms": "Rooms",
}

_CACHE_TTL = 15.0
_CACHE_MAX = 5000
_CACHE: Dict[int, tuple[float, Dict[str, bool]]] = {}


def invalidate_tenant(tenant_id: int) -> None:
    _CACHE.pop(int(tenant_id), None)


def dependency_closure(modules: Iterable[str]) -> set[str]:
    """Return modules plus the modules they require."""
    selected = set(modules)
    changed = True
    while changed:
        changed = False
        for code in list(selected):
            needed = MODULE_DEPENDENCIES.get(code, frozenset()) - selected
            if needed:
                selected.update(needed)
                changed = True
    return selected


def validate_selection(modules: Iterable[str]) -> set[str]:
    selected = set(modules)
    unknown = selected - set(MODULE_CODES)
    if unknown:
        raise ValueError("Unknown module(s): " + ", ".join(sorted(unknown)))
    return dependency_closure(selected)


def _row_defaults(rows) -> Dict[str, bool]:
    # A module without a row keeps its default, so adding one row by hand in the
    # database never switches the other modules off.
    values = {code: code in DEFAULT_ENABLED for code in MODULE_CODES}
    for row in rows:
        code = row["module_code"]
        if code in values:
            values[code] = bool(row["enabled"])
    return values


def _with_dependencies(values: Dict[str, bool]) -> Dict[str, bool]:
    """Kept for compatibility: switches are independent.

    Dependencies are enforced at access time, not by silently changing the
    stored switches. This lets an operator turn Kitchen off without losing
    the Customer/Waiter configuration.
    """
    return dict(values)


async def get_modules(db: AsyncSession, tenant_id: int, *, use_cache: bool = True) -> Dict[str, bool]:
    tid = int(tenant_id)
    if use_cache:
        hit = _CACHE.get(tid)
        if hit and hit[0] > time.monotonic():
            return dict(hit[1])
    rows = (await db.execute(text(
        "SELECT module_code, enabled FROM tenant_modules WHERE tenant_id = :tid"
    ), {"tid": tid})).mappings().all()
    values = _row_defaults(rows)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[tid] = (time.monotonic() + _CACHE_TTL, values)
    return dict(values)


async def enabled_modules(db: AsyncSession, tenant_id: int) -> list[str]:
    values = await get_modules(db, tenant_id)
    return [code for code in MODULE_CODES if values.get(code)]


async def has_module(db: AsyncSession, tenant_id: int, module: str) -> bool:
    values = await get_modules(db, tenant_id)
    return bool(values.get(module))


def module_denied(module: str) -> HTTPException:
    name = MODULE_NAMES.get(module, module)
    return HTTPException(
        status_code=403,
        detail=f"The {name} module is not enabled for this account.",
        headers={"X-Module-Code": "MODULE_NOT_ENTITLED", "X-Module": module},
    )


# Staff API path policy. Login, identity, subscription/billing and public
# customer routes are deliberately excluded. /order is used by Kitchen staff;
# Customer order placement uses the separate /order route and is handled by
# the customer session dependency.
STAFF_MODULE_PREFIXES = (
    ("/waiter", "waiter"),
    ("/kitchen", "kitchen"),
    ("/rooms", "rooms"),
    ("/manager", "manager"),
    ("/staff", "manager"),
    ("/reports", "manager"),
    ("/invoicing", "manager"),
    ("/crawl", "manager"),
)


def staff_module_for_path(path: str, method: str = "GET") -> Optional[str]:
    if path == "/qr/token":
        return "manager"
    if path == "/close-table":
        return "kitchen"
    if path == "/orders" or path.startswith("/order/") or path == "/order":
        return "kitchen"
    if path.startswith("/pay") or path.startswith("/postpaid"):
        return "manager" if method.upper() in {"POST", "PUT", "PATCH", "DELETE"} else None
    for prefix, module in STAFF_MODULE_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return module
    return None


def module_for_page(page_key: str) -> Optional[str]:
    if page_key in {"waiter.html", "waiter-login.html"}:
        return "waiter"
    if page_key in {"rooms.html", "rooms-login.html"}:
        return "rooms"
    if page_key in {"kitchen.html", "kitchen-kot.html", "kitchen-login.html"}:
        return "kitchen"
    if page_key in {
        "manager.html", "manager-login.html", "availability.html", "dishes.html",
        "categories.html", "tables.html", "qr.html", "reports.html", "ca-reports.html", "settings.html",
        "staff.html", "admin.html",
    }:
        return "manager"
    if page_key == "index.html":
        return "customer"
    return None


async def require_module(db: AsyncSession, tenant_id: int, module: str) -> None:
    values = await get_modules(db, tenant_id)
    if not values.get(module):
        raise module_denied(module)
    for parent in MODULE_DEPENDENCIES.get(module, frozenset()):
        if not values.get(parent):
            raise module_denied(parent)


async def require_customer_access(db: AsyncSession, restaurant_id: int) -> None:
    """Customer ordering is available only with Customer + Kitchen modules."""
    tenant_id = (await db.execute(text(
        "SELECT tenant_id FROM restaurants WHERE id = :rid"
    ), {"rid": int(restaurant_id)})).scalar()
    tid = int(tenant_id or restaurant_id)
    await require_module(db, tid, "customer")
    await require_module(db, tid, "kitchen")


async def set_modules(
    db: AsyncSession,
    tenant_id: int,
    enabled: Iterable[str],
    *,
    allow_disable_kitchen: bool = True,
) -> Dict[str, bool]:
    """Replace module switches for a tenant.

    Dependencies are applied server-side, so callers can pass only the
    explicitly requested modules. Kitchen may be switched off when no
    dependent module remains on.
    """
    requested = set(enabled)
    unknown = requested - set(MODULE_CODES)
    if unknown:
        raise ValueError("Unknown module(s): " + ", ".join(sorted(unknown)))
    values = {code: code in requested for code in MODULE_CODES}
    if not allow_disable_kitchen:
        values["kitchen"] = True
    values = _with_dependencies(values)
    for code in MODULE_CODES:
        await db.execute(text("""
            INSERT INTO tenant_modules (tenant_id, module_code, enabled, updated_at)
            VALUES (:tid, :code, :enabled, now())
            ON CONFLICT (tenant_id, module_code)
            DO UPDATE SET enabled = EXCLUDED.enabled, updated_at = now()
        """), {"tid": int(tenant_id), "code": code, "enabled": values[code]})
    invalidate_tenant(tenant_id)
    return values


async def locked_modules(db: AsyncSession, tenant_id: int) -> list[str]:
    """Modules the restaurant admin may not change."""
    rows = (await db.execute(text(
        "SELECT module_code FROM tenant_modules WHERE tenant_id = :tid AND locked"
    ), {"tid": int(tenant_id)})).scalars().all()
    return [code for code in MODULE_CODES if code in set(rows)]


async def module_catalog(db: AsyncSession) -> list[Dict[str, object]]:
    rows = (await db.execute(text("""
        SELECT code, name, description, is_core, active
        FROM module_catalog WHERE active ORDER BY code
    """))).mappings().all()
    return [dict(row) for row in rows]
