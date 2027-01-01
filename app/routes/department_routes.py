"""/departments — department master (Soup, Tandoor, Main Course, ...).

Reads: admin or manager. Writes (add / edit / disable): admin only.
"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.routes.deps import get_db, require_role, require_staff, tenant_matches
from app.services.department_icons import icon_for_department

router = APIRouter(prefix="/departments", tags=["departments"])


class DepartmentOut(BaseModel):
    id: int
    name: str
    display_order: int
    is_active: bool
    icon: str = ""


class DepartmentIn(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    name: str = Field(..., min_length=1, max_length=80)
    display_order: int = Field(default=0, ge=0, le=100000)
    icon: str = Field(default="", max_length=16)


class DepartmentStatus(BaseModel):
    restaurant: str = Field(default="demo", max_length=64)
    is_active: bool


def _out(r: Dict[str, Any]) -> DepartmentOut:
    return DepartmentOut(
        id=r["id"],
        name=r["name"],
        display_order=r["display_order"],
        is_active=r["is_active"],
        icon=r.get("icon") or icon_for_department(r["name"]),
    )


def _clean_icon(icon: str, name: str) -> str:
    return (icon or "").strip()[:16] or icon_for_department(name)


async def _outlet(db: AsyncSession, slug: str, principal: Dict[str, Any]):
    rest = await repo.get_restaurant_by_slug(db, slug)
    if rest is None:
        raise HTTPException(status_code=404, detail="Unknown restaurant.")
    if not tenant_matches(principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    return rest


def _clean_name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise HTTPException(status_code=422, detail="Name is required.")
    return name


_DUPLICATE = "A department with this name already exists."


@router.get("", response_model=List[DepartmentOut])
async def list_departments(
    restaurant: str = "demo",
    include_inactive: bool = True,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    await require_role(principal, {"admin", "manager"})
    rest = await _outlet(db, restaurant, principal)
    rows = await repo.list_departments(db, rest["id"], include_inactive)
    return [_out(r) for r in rows]


@router.post("", response_model=DepartmentOut, status_code=201)
async def add_department(
    body: DepartmentIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    await require_role(principal, {"admin"})
    rest = await _outlet(db, body.restaurant, principal)
    try:
        row = await repo.create_department(
            db, rest["id"], _clean_name(body.name), body.display_order,
            _clean_icon(body.icon, body.name),
        )
    except IntegrityError:
        raise HTTPException(status_code=409, detail=_DUPLICATE)
    return _out(row)


@router.put("/{dept_id}", response_model=DepartmentOut)
async def edit_department(
    dept_id: int,
    body: DepartmentIn,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    await require_role(principal, {"admin"})
    rest = await _outlet(db, body.restaurant, principal)
    try:
        row = await repo.update_department(
            db, rest["id"], dept_id, _clean_name(body.name), body.display_order,
            _clean_icon(body.icon, body.name),
        )
    except IntegrityError:
        raise HTTPException(status_code=409, detail=_DUPLICATE)
    if row is None:
        raise HTTPException(status_code=404, detail="Department not found.")
    return _out(row)


@router.patch("/{dept_id}/status", response_model=DepartmentOut)
async def set_department_status(
    dept_id: int,
    body: DepartmentStatus,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    """Disable (is_active=false) or re-enable a department. Never deletes."""
    await require_role(principal, {"admin"})
    rest = await _outlet(db, body.restaurant, principal)
    row = await repo.set_department_active(db, rest["id"], dept_id, body.is_active)
    if row is None:
        raise HTTPException(status_code=404, detail="Department not found.")
    return _out(row)
