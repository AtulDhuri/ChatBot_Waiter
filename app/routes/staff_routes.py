from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.routes.deps import get_db, require_staff, tenant_matches
from app.services.auth import audit, hash_password

router = APIRouter(prefix="/staff", tags=["staff"])


class StaffCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    username: str = Field(min_length=3, max_length=254, pattern=r"^[A-Za-z0-9_.@+-]+$")
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=10, max_length=128)
    role: str = Field(default="kitchen", pattern="^(manager|kitchen|waiter)$")
    sections: List[str] = []


class PasswordChange(BaseModel):
    password: str = Field(min_length=10, max_length=128)


class StatusChange(BaseModel):
    status: str = Field(pattern="^(ACTIVE|DISABLED)$")


class SectionsUpdate(BaseModel):
    sections: List[str] = []


def _require_staff_manager(principal: Dict[str, Any]) -> None:
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager access required.")


def _creatable_roles(principal: Dict[str, Any]) -> list[str]:
    if principal.get("role") == "admin":
        return ["manager", "kitchen", "waiter"]
    if principal.get("role") == "manager":
        return ["waiter"]
    return []


def _require_target_access(principal: Dict[str, Any], target_role: str) -> None:
    """Admins manage non-admin staff; Managers manage waiters only."""
    role = principal.get("role")
    if role == "admin" and target_role != "admin":
        return
    if role == "manager" and target_role == "waiter":
        return
    raise HTTPException(
        status_code=403,
        detail="You can only manage waiter accounts." if role == "manager"
        else "Administrator accounts cannot be managed here.",
    )


async def _target(db: AsyncSession, user_id: int, principal: Dict[str, Any]):
    row = (await db.execute(text(
        "SELECT id,tenant_id,outlet_id,name,username,email,role,status,created_at,last_login "
        "FROM users WHERE id=:id"
    ), {"id": user_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="User not found.")
    if not tenant_matches(principal, row["outlet_id"]):
        raise HTTPException(status_code=403, detail="User is outside your tenant.")
    return row


async def _available_sections(
    db: AsyncSession, restaurant_id: int
) -> List[str]:
    rows = (await db.execute(
        text(
            "SELECT DISTINCT zone FROM restaurant_tables "
            "WHERE restaurant_id = :rid AND zone IS NOT NULL "
            "AND btrim(zone) <> '' ORDER BY zone"
        ),
        {"rid": restaurant_id},
    )).scalars().all()
    return [str(row) for row in rows]


async def _clean_sections(
    db: AsyncSession, principal: Dict[str, Any], sections: List[str]
) -> List[str]:
    available = set(await _available_sections(db, int(principal["outletId"])))
    clean: List[str] = []
    for value in sections:
        section = " ".join(str(value).split())[:40]
        if section and section not in clean:
            clean.append(section)
    invalid = [section for section in clean if section not in available]
    if invalid:
        raise HTTPException(
            status_code=422,
            detail="Unknown section(s): " + ", ".join(invalid),
        )
    return clean


async def _set_sections(
    db: AsyncSession,
    restaurant_id: int,
    user_id: int,
    sections: List[str],
) -> None:
    await db.execute(
        text("DELETE FROM waiter_sections WHERE user_id = :uid"),
        {"uid": user_id},
    )
    for section in sections:
        await db.execute(
            text(
                "INSERT INTO waiter_sections (restaurant_id, user_id, section) "
                "VALUES (:rid, :uid, :section)"
            ),
            {"rid": restaurant_id, "uid": user_id, "section": section},
        )


async def _user_sections(db: AsyncSession, user_id: int) -> List[str]:
    rows = (await db.execute(
        text(
            "SELECT section FROM waiter_sections "
            "WHERE user_id = :uid ORDER BY section"
        ),
        {"uid": user_id},
    )).scalars().all()
    return [str(row) for row in rows]


@router.get("")
async def list_staff(
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    where = "tenant_id=:tid AND outlet_id=:oid"
    params = {"tid": principal["tenantId"], "oid": principal["outletId"]}
    if principal.get("role") == "manager":
        where += " AND role='waiter'"
    rows = (await db.execute(text(
        f"SELECT id,name,username,email,role,status,created_at,last_login "
        f"FROM users WHERE {where} ORDER BY created_at"
    ), params)).mappings().all()
    users = [dict(row) for row in rows]
    section_rows = (await db.execute(
        text(
            "SELECT user_id, section FROM waiter_sections "
            "WHERE restaurant_id = :rid ORDER BY section"
        ),
        {"rid": principal["outletId"]},
    )).mappings().all()
    by_user: Dict[int, List[str]] = {}
    for row in section_rows:
        by_user.setdefault(int(row["user_id"]), []).append(row["section"])
    for user in users:
        user["sections"] = by_user.get(int(user["id"]), [])
    return {
        "users": users,
        "creatable_roles": _creatable_roles(principal),
    }


@router.get("/sections")
async def list_sections(
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    return {
        "sections": await _available_sections(db, int(principal["outletId"]))
    }


@router.post("")
async def create_staff(
    body: StaffCreate,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    role = body.role.lower()
    if role not in _creatable_roles(principal):
        raise HTTPException(
            status_code=403,
            detail="Managers can only create waiter accounts.",
        )
    sections: List[str] = []
    if role == "waiter":
        sections = await _clean_sections(db, principal, body.sections)
        if not sections:
            raise HTTPException(
                status_code=422,
                detail="Select at least one section for the waiter.",
            )
    email = body.email.strip().lower()
    try:
        row = (await db.execute(text("""
            INSERT INTO users
                (tenant_id,outlet_id,name,username,email,password_hash,role,status)
            VALUES
                (:tid,:oid,:name,:username,:email,:hash,:role,'ACTIVE')
            RETURNING id
        """), {
            "tid": principal["tenantId"],
            "oid": principal["outletId"],
            "name": body.name.strip(),
            "username": body.username.strip(),
            "email": email,
            "hash": hash_password(body.password),
            "role": role,
        })).first()
    except Exception as exc:
        raise HTTPException(
            status_code=409, detail="Username or email is already in use."
        ) from exc
    await audit(
        db,
        "USER_CREATED",
        user_id=row[0],
        tenant_id=principal["tenantId"],
        detail={"role": role, "created_by_role": principal.get("role")},
    )
    if role == "waiter":
        await _set_sections(db, int(principal["outletId"]), int(row[0]), sections)
    return {
        "id": row[0],
        "name": body.name.strip(),
        "username": body.username.strip(),
        "role": role,
        "status": "ACTIVE",
        "sections": sections,
    }


@router.get("/{user_id}/sections")
async def get_user_sections(
    user_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    target = await _target(db, user_id, principal)
    _require_target_access(principal, target["role"])
    if target["role"] != "waiter":
        raise HTTPException(status_code=400, detail="User is not a waiter.")
    return {"sections": await _user_sections(db, user_id)}


@router.put("/{user_id}/sections")
async def set_user_sections(
    user_id: int,
    body: SectionsUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    target = await _target(db, user_id, principal)
    _require_target_access(principal, target["role"])
    if target["role"] != "waiter":
        raise HTTPException(status_code=400, detail="User is not a waiter.")
    sections = await _clean_sections(db, principal, body.sections)
    await _set_sections(db, int(principal["outletId"]), user_id, sections)
    await audit(
        db,
        "WAITER_SECTIONS_UPDATED",
        user_id=user_id,
        tenant_id=principal["tenantId"],
        detail={"sections": sections, "updated_by": principal.get("userId")},
    )
    return {"ok": True, "sections": sections}


@router.post("/{user_id}/reset-password")
async def reset_password(
    user_id: int,
    body: PasswordChange,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    target = await _target(db, user_id, principal)
    _require_target_access(principal, target["role"])
    await db.execute(
        text("UPDATE users SET password_hash=:hash WHERE id=:id"),
        {"hash": hash_password(body.password), "id": user_id},
    )
    await audit(
        db, "PASSWORD_RESET", user_id=user_id, tenant_id=principal["tenantId"]
    )
    return {"ok": True}


@router.patch("/{user_id}/status")
async def change_status(
    user_id: int,
    body: StatusChange,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    target = await _target(db, user_id, principal)
    _require_target_access(principal, target["role"])
    await db.execute(
        text("UPDATE users SET status=:status, active=:active WHERE id=:id"),
        {"status": body.status, "active": body.status == "ACTIVE", "id": user_id},
    )
    await audit(
        db,
        "USER_ENABLED" if body.status == "ACTIVE" else "USER_DISABLED",
        user_id=user_id,
        tenant_id=principal["tenantId"],
    )
    return {"id": user_id, "status": body.status}


@router.patch("/{user_id}/password")
async def change_password(
    user_id: int,
    body: PasswordChange,
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_staff_manager(principal)
    target = await _target(db, user_id, principal)
    _require_target_access(principal, target["role"])
    await db.execute(
        text("UPDATE users SET password_hash=:hash WHERE id=:id"),
        {"hash": hash_password(body.password), "id": user_id},
    )
    await audit(
        db, "PASSWORD_CHANGED", user_id=user_id, tenant_id=principal["tenantId"]
    )
    return {"ok": True}