"""Voice KOT execution (Phase 3): apply a confirmed voice command to KOT lines.

Flow
  interpret (Phase 2) -> sign_confirmation() -> the cook taps Confirm ->
  execute() -> one DB transaction -> commit -> realtime (Supabase WAL) pings.

Rules
  * Only START_PREPARING (pending/accepted -> preparing) and MARK_READY
    (preparing -> ready).
  * The command reaches the server as a signed token issued at interpretation
    time. Restaurant, user, dish, quantity and action come from the token and
    the authenticated principal, never from free client fields; the dish is
    re-checked against the live menu at execution.
  * FIFO: eligible lines oldest first (created_at, then id: the order the
    Production view already uses). The newest line touched may be split so
    only the spoken quantity moves.
  * The status change itself goes through repo.bulk_update_item_status, the
    same function the KOT "all" buttons use (history, ready stock, order
    status/total recompute).
  * Idempotent per execution id: a repeated Confirm returns the first result.
  * All-or-nothing: any failure rolls the whole command back.

No AI is called here, and nothing is executed without a confirmed token.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.db.database import session_scope
from app.services.auth import audit
from app.services.kitchen_commands import MARK_READY, START_PREPARING

logger = logging.getLogger("waiter.voice.kot")

TOKEN_VERSION = 1
TOKEN_TTL_S = 120                     # confirm within 2 minutes of speaking

SOURCE_STATUSES = {
    START_PREPARING: (repo.ITEM_PENDING, repo.ITEM_ACCEPTED),
    MARK_READY: (repo.ITEM_PREPARING,),
}
TARGET_STATUS = {START_PREPARING: repo.ITEM_PREPARING, MARK_READY: repo.ITEM_READY}
STATUS_LABEL = {START_PREPARING: ("Pending", "Preparing"), MARK_READY: ("Preparing", "Ready")}
_SOURCE_WORD = {START_PREPARING: "pending", MARK_READY: "preparing"}


class VoiceKotError(Exception):
    """A rejected command. ``message`` is safe to show to kitchen staff."""

    def __init__(self, code: str, message: str, status: int = 409, **extra):
        super().__init__(code)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra


# ── Signed confirmation token ──────────────────────────────────────────────

def _key() -> bytes:
    secret = (settings.auth_jwt_secret or "") + "|" + (settings.session_secret or "")
    return hmac.new(secret.encode(), b"dineos-voice-kot-v1", hashlib.sha256).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sign_confirmation(principal: Dict[str, Any], command: Dict[str, Any],
                      department: Optional[str], now: Optional[float] = None) -> Dict[str, Any]:
    """Create the confirmation token for a VALID interpreted command."""
    now = time.time() if now is None else now
    payload = {
        "v": TOKEN_VERSION,
        "eid": uuid.uuid4().hex,
        "rid": int(principal["outletId"]),
        "tid": int(principal["tenantId"]),
        "uid": principal.get("userId"),
        "mid": int(command["dishId"]),
        "q": int(command["quantity"]),
        "a": command["action"],
        "p": command.get("portion"),
        "d": department or None,
        "exp": int(now + TOKEN_TTL_S),
    }
    body = _b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    sig = _b64e(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
    return {"token": f"{body}.{sig}", "executionId": payload["eid"], "expiresAt": payload["exp"]}


def verify_token(token: str, principal: Dict[str, Any]) -> Dict[str, Any]:
    """Return the token payload, or raise VoiceKotError. Expiry is checked later."""
    try:
        body, sig = (token or "").split(".", 1)
        good = _b64e(hmac.new(_key(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(good, sig):
            raise ValueError("signature")
        payload = json.loads(_b64d(body))
    except Exception:
        raise VoiceKotError("invalid_command", "This command can't be used. Please say it again.", 400)
    if payload.get("v") != TOKEN_VERSION or payload.get("a") not in TARGET_STATUS:
        raise VoiceKotError("invalid_command", "This command can't be used. Please say it again.", 400)
    # Bound to the person and outlet that spoke it.
    if (int(payload.get("rid", -1)) != int(principal.get("outletId", -2))
            or int(payload.get("tid", -1)) != int(principal.get("tenantId", -2))
            or payload.get("uid") != principal.get("userId")):
        raise VoiceKotError("forbidden", "This command belongs to another user or restaurant.", 403)
    q = payload.get("q")
    if not isinstance(q, int) or q <= 0:
        raise VoiceKotError("invalid_command", "This command can't be used. Please say it again.", 400)
    return payload


def _request_hash(payload: Dict[str, Any]) -> str:
    core = {k: payload.get(k) for k in ("rid", "tid", "uid", "mid", "q", "a", "p", "d")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()


# ── Eligible lines ─────────────────────────────────────────────────────────

_DISH_SQL = text(
    """
    SELECT m.id, m.name, m.available,
           COALESCE(NULLIF(btrim(m.department), ''), NULLIF(btrim(m.category), ''), 'General') AS department,
           (SELECT count(*) FROM menu_items m2
             WHERE m2.restaurant_id = m.restaurant_id
               AND lower(btrim(m2.name)) = lower(btrim(m.name))) AS same_name
    FROM menu_items m
    WHERE m.id = :mid AND m.restaurant_id = :rid
    """
)


def _lines_sql(lock: bool) -> Any:
    # Lines whose menu_item_id was cleared (menu re-upload sets it NULL) are
    # matched by name, but only when that name is unique on the menu, so two
    # dishes called "Tea" in different sections never pick up each other's lines.
    return text(
        f"""
        SELECT id, order_id, menu_item_id, name, price, quantity, status,
               previous_status, instructions, serve_order, item_type, created_at
        FROM order_items
        WHERE restaurant_id = :rid
          AND status = ANY(:src)
          AND quantity > 0
          AND (menu_item_id = :mid
               OR (:by_name AND menu_item_id IS NULL AND lower(btrim(name)) = :key))
        ORDER BY id
        {'FOR UPDATE' if lock else ''}
        """
    )


_CLAIM_SQL = text(
    """
    WITH ins AS (
        INSERT INTO voice_command_executions
            (execution_id, restaurant_id, user_id, request_hash, status)
        VALUES (:eid, :rid, :uid, :h, 'processing')
        ON CONFLICT (execution_id) DO NOTHING
        RETURNING execution_id
    )
    SELECT (SELECT execution_id FROM ins) AS claimed, d.*
    FROM (SELECT 1) one
    LEFT JOIN (
        SELECT m.id, m.name, m.available,
               COALESCE(NULLIF(btrim(m.department), ''), NULLIF(btrim(m.category), ''), 'General') AS department,
               (SELECT count(*) FROM menu_items m2
                 WHERE m2.restaurant_id = m.restaurant_id
                   AND lower(btrim(m2.name)) = lower(btrim(m.name))) AS same_name
        FROM menu_items m WHERE m.id = :mid AND m.restaurant_id = :rid
    ) d ON true
    """
)


def _check_dish(dish: Optional[Dict[str, Any]], department: Optional[str]) -> Dict[str, Any]:
    if dish is None:
        raise VoiceKotError("dish_not_found", "Dish not found in the current menu.", 404)
    if not dish["available"]:
        raise VoiceKotError("dish_unavailable", "This dish is marked unavailable on the menu.")
    if department and dish["department"].casefold() != department.casefold():
        raise VoiceKotError("department_not_authorized", "This dish is not prepared in this section.", 403)
    return {k: dish[k] for k in ("id", "name", "available", "department", "same_name")}


async def _load_dish(session: AsyncSession, rid: int, mid: int,
                     department: Optional[str]) -> Dict[str, Any]:
    dish = (await session.execute(_DISH_SQL, {"mid": mid, "rid": rid})).mappings().first()
    if dish is None:
        raise VoiceKotError("dish_not_found", "Dish not found in the current menu.", 404)
    if not dish["available"]:
        raise VoiceKotError("dish_unavailable", "This dish is marked unavailable on the menu.")
    if department and dish["department"].casefold() != department.casefold():
        raise VoiceKotError("department_not_authorized", "This dish is not prepared in this section.", 403)
    return dict(dish)


def _line_params(rid: int, dish: Dict[str, Any], action: str) -> Dict[str, Any]:
    return {
        "rid": rid,
        "src": list(SOURCE_STATUSES[action]),
        "mid": dish["id"],
        "by_name": int(dish["same_name"]) == 1,
        "key": dish["name"].strip().lower(),
    }


def _fifo(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(lines, key=lambda r: (r["created_at"], r["id"]))


def _shortage_message(action: str, name: str, available: int) -> str:
    word = _SOURCE_WORD[action]
    if available <= 0:
        return f"No {name} is currently {word}."
    return f"Only {available} {name} {'is' if available == 1 else 'are'} currently {word}."


def allocate_fifo(lines: List[Dict[str, Any]], quantity: int) -> Tuple[List[int], Optional[Tuple[Dict[str, Any], int]]]:
    """Oldest first. Returns (whole line ids, (line_to_split, qty_to_move) or None).

    Raises ValueError when fewer than ``quantity`` units are eligible.
    Pure function (no DB), so FIFO behaviour is unit-tested directly.
    """
    whole: List[int] = []
    need = quantity
    for ln in _fifo(lines):
        if need <= 0:
            break
        q = int(ln["quantity"])
        if q <= need:
            whole.append(int(ln["id"]))
            need -= q
        else:
            return whole, (ln, need)
    if need > 0:
        raise ValueError("insufficient")
    return whole, None


async def preview(session: AsyncSession, principal: Dict[str, Any], command: Dict[str, Any],
                  department: Optional[str]) -> Dict[str, Any]:
    """Read-only check shown with the confirmation (no locks, no writes)."""
    rid = int(principal["outletId"])
    action = command["action"]
    frm, to = STATUS_LABEL[action]
    out: Dict[str, Any] = {"fromStatus": frm, "toStatus": to, "available": None, "canConfirm": False}
    try:
        dish = await _load_dish(session, rid, int(command["dishId"]), department)
    except VoiceKotError as exc:
        out.update(message=exc.message, code=exc.code)
        return out
    rows = (await session.execute(_lines_sql(False), _line_params(rid, dish, action))).mappings().all()
    available = sum(int(r["quantity"]) for r in rows)
    out["available"] = available
    if available < int(command["quantity"]):
        out.update(code="insufficient_quantity",
                   message=_shortage_message(action, dish["name"], available))
        return out
    out.update(sign_confirmation(principal, command, department), canConfirm=True)
    return out


# ── Execution ──────────────────────────────────────────────────────────────

async def _split_line(session: AsyncSession, line: Dict[str, Any], move: int,
                      eid: str, changed_by: Optional[int], role: Optional[str],
                      rid: int) -> int:
    """Move ``move`` units of a line into a new row (same status for now).

    The original row keeps the rest. Both rows keep the order, dish, price,
    instructions, serving sequence and created_at (so FIFO age is unchanged).
    Returns the new row id; the caller then transitions it.
    """
    keep = int(line["quantity"]) - move
    if move <= 0 or keep <= 0:
        raise RuntimeError("bad split")
    price = float(line["price"] or 0)
    # One round trip: shrink the original, copy the moved part (only if the
    # shrink matched the locked state), and log the split on the original.
    new_id = (await session.execute(_SPLIT_SQL, {
        "id": line["id"], "old": int(line["quantity"]), "st": line["status"],
        "keep": keep, "keep_lt": round(price * keep, 2),
        "move": move, "move_lt": round(price * move, 2),
        "rid": rid, "by": changed_by, "role": role,
        "reason": f"voice split: {move} of {int(line['quantity'])} moved to a new line",
        "meta": json.dumps({"action": "voice_split", "execution_id": eid,
                            "previous_quantity": int(line["quantity"]),
                            "new_quantity": keep, "moved_quantity": move}),
    })).scalar()
    if new_id is None:
        raise RuntimeError("line changed during split")
    return int(new_id)


_SPLIT_SQL = text(
    """
    WITH shrunk AS (
        UPDATE order_items
           SET quantity = :keep, line_total = :keep_lt, updated_at = now()
         WHERE id = :id AND restaurant_id = :rid AND quantity = :old AND status = :st
        RETURNING id, order_id, restaurant_id, menu_item_id, name, price, instructions,
                  status, previous_status, serve_order, item_type, created_at
    ),
    copied AS (
        INSERT INTO order_items
            (order_id, restaurant_id, menu_item_id, name, price, quantity, line_total,
             instructions, status, previous_status, serve_order, item_type,
             created_at, updated_at)
        SELECT order_id, restaurant_id, menu_item_id, name, price, :move, :move_lt,
               instructions, status, previous_status, serve_order, item_type,
               created_at, now()
        FROM shrunk
        RETURNING id
    ),
    hist AS (
        INSERT INTO item_status_history
            (order_item_id, order_id, restaurant_id, from_status, to_status,
             changed_by, changed_by_role, reason, metadata, created_at)
        SELECT s.id, s.order_id, s.restaurant_id, s.status, s.status, :by, :role, :reason,
               CAST(:meta AS JSONB) || jsonb_build_object('new_order_item_id', c.id), now()
        FROM shrunk s CROSS JOIN copied c
    )
    SELECT id FROM copied
    """
)


async def execute_in_session(session: AsyncSession, principal: Dict[str, Any],
                             payload: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """Run one confirmed command inside the caller's transaction.

    Raises VoiceKotError to reject; the caller must roll back. Returns the
    result dict (``duplicate`` True when this execution id already ran).
    """
    t0 = time.perf_counter()
    now = time.time() if now is None else now
    rid = int(payload["rid"])
    eid = str(payload["eid"])
    action = payload["a"]
    qty = int(payload["q"])
    uid = principal.get("userId")
    role = principal.get("role")
    rhash = _request_hash(payload)
    # Same per-outlet lock as the manual kitchen actions.
    await repo.lock_kitchen(session, rid)

    # 1. Idempotency claim + live menu check in ONE round trip.
    #    ON CONFLICT waits for a concurrent transaction holding the same id,
    #    then sees its committed row. Only successful commands are ever
    #    committed here; a rejected one rolls this insert back.
    row = (await session.execute(_CLAIM_SQL, {
        "eid": eid, "rid": rid, "uid": uid, "h": rhash, "mid": int(payload["mid"]),
    })).mappings().first()
    if row["claimed"] is None:
        prev = (await session.execute(
            text("SELECT restaurant_id, user_id, request_hash, status, result "
                 "FROM voice_command_executions WHERE execution_id = :eid"),
            {"eid": eid},
        )).mappings().first()
        if (prev is None or int(prev["restaurant_id"]) != rid or prev["user_id"] != uid
                or prev["request_hash"] != rhash):
            raise VoiceKotError("execution_id_conflict", "This command can't be used. Please say it again.", 409)
        result = dict(prev["result"] or {})
        result["duplicate"] = True
        return result
    if now > float(payload["exp"]):
        raise VoiceKotError("command_expired", "Command expired. Please say it again.", 410)

    # 2. Re-validate the dish against the live menu (not the cache).
    dish = _check_dish(row if row["id"] is not None else None, payload.get("d"))
    t_valid = time.perf_counter()

    # 3. Lock every eligible line (id order: same as the bulk endpoint, so
    #    voice and manual taps cannot deadlock), then allocate FIFO. A line
    #    another device changed meanwhile is re-read after its lock is freed
    #    (READ COMMITTED re-check), so its new status/quantity is what counts.
    lines = [dict(r) for r in (await session.execute(
        _lines_sql(True), _line_params(rid, dish, action))).mappings().all()]
    available = sum(int(r["quantity"]) for r in lines)
    try:
        whole, split = allocate_fifo(lines, qty)
    except ValueError:
        raise VoiceKotError("insufficient_quantity", _shortage_message(action, dish["name"], available),
                            409, available=available)
    t_alloc = time.perf_counter()

    reason = f"voice command {eid}"
    move_ids = list(whole)
    allocations = [{"order_item_id": i, "quantity": next(int(l["quantity"]) for l in lines if l["id"] == i),
                    "order_id": next(l["order_id"] for l in lines if l["id"] == i), "split": False}
                   for i in whole]
    if split:
        line, move = split
        new_id = await _split_line(session, line, move, eid, uid, role, rid)
        move_ids.append(new_id)
        allocations.append({"order_item_id": new_id, "split_from": int(line["id"]),
                            "quantity": move, "order_id": line["order_id"], "split": True})

    # 4. The same transition the manual KOT buttons use.
    target = TARGET_STATUS[action]
    updated = await repo.bulk_update_item_status(
        session, rid, move_ids, target, changed_by=uid, changed_by_role=role, reason=reason)

    # 5. Invariants: exactly the planned lines moved, exactly qty units, and
    #    the dish's total on the touched lines is unchanged by the split.
    moved_ids = {int(u["id"]) for u in updated}
    moved_qty = sum(int(u["quantity"]) for u in updated)
    if moved_ids != set(move_ids) or moved_qty != qty:
        raise RuntimeError(f"voice KOT invariant failed: moved {moved_qty}/{qty}")
    if any(int(u["quantity"]) <= 0 for u in updated):
        raise RuntimeError("voice KOT produced a non-positive quantity")
    touched = [int(l["id"]) for l in lines] + ([move_ids[-1]] if split else [])
    t_exec = time.perf_counter()
    frm, to = STATUS_LABEL[action]
    done_word = "marked Ready" if action == MARK_READY else "started"
    result = {
        "executed": True,
        "executionId": eid,
        "dishId": dish["id"],
        "dishName": dish["name"],
        "portion": payload.get("p"),
        "quantity": qty,
        "action": action,
        "fromStatus": frm,
        "toStatus": to,
        "message": f"{qty} {dish['name']} {done_word}",
        "allocations": allocations,
        "timings": {
            "validate_ms": round((t_valid - t0) * 1000, 1),
            "allocate_ms": round((t_alloc - t_valid) * 1000, 1),
            "update_ms": round((t_exec - t_alloc) * 1000, 1),
        },
    }
    # One round trip: conservation check, the execution record, the voice
    # audit row and (for Ready) the same waiter-alert rows the manual Ready
    # buttons write. If the dish total on the touched lines changed, nothing
    # is recorded and the whole command is rolled back below.
    ready_alerts = [
        {"order_id": u["order_id"], "order_item_id": u["id"], "action": "item_ready_notify_waiter"}
        for u in updated
    ] if target == repo.ITEM_READY else []
    total_after = (await session.execute(_FINISH_SQL, {
        "ids": touched, "expected": available, "eid": eid,
        "r": json.dumps(result, default=str), "uid": uid, "tid": principal.get("tenantId"),
        "detail": json.dumps(_audit_detail(payload, "succeeded", affected=sorted(moved_ids))),
        "alerts": json.dumps(ready_alerts),
    })).scalar_one()
    if int(total_after) != available:
        raise RuntimeError("voice KOT quantity conservation failed")
    result["timings"]["finish_ms"] = round((time.perf_counter() - t_exec) * 1000, 1)
    result["duplicate"] = False
    return result


_FINISH_SQL = text(
    """
    WITH total AS (
        SELECT COALESCE(sum(quantity), 0) AS q FROM order_items WHERE id = ANY(:ids)
    ),
    rec AS (
        UPDATE voice_command_executions
           SET status = 'succeeded', result = CAST(:r AS JSONB), updated_at = now()
         WHERE execution_id = :eid AND (SELECT q FROM total) = :expected
        RETURNING 1
    ),
    aud AS (
        INSERT INTO audit_logs (event_type, user_id, tenant_id, detail)
        SELECT 'VOICE_KOT_EXECUTED', :uid, :tid, CAST(:detail AS JSONB)
        WHERE (SELECT q FROM total) = :expected
    ),
    alerts AS (
        INSERT INTO audit_logs (event_type, user_id, tenant_id, detail)
        SELECT 'ITEM_READY', :uid, :tid, a
        FROM jsonb_array_elements(CAST(:alerts AS JSONB)) a
        WHERE (SELECT q FROM total) = :expected
    )
    SELECT q FROM total
    """
)


def _audit_detail(payload: Dict[str, Any], result: str, affected: Optional[List[int]] = None,
                  reason: Optional[str] = None) -> Dict[str, Any]:
    # No transcript, audio or personal data: ids and the command only.
    return {
        "execution_id": payload.get("eid"),
        "restaurant_id": payload.get("rid"),
        "department": payload.get("d"),
        "menu_item_id": payload.get("mid"),
        "portion": payload.get("p"),
        "quantity": payload.get("q"),
        "action": payload.get("a"),
        "result": result,
        "affected_order_item_ids": affected or [],
        "error_reason": reason,
    }


async def execute(principal: Dict[str, Any], token: str) -> Dict[str, Any]:
    """Verify, run in its own transaction, commit, and audit rejections."""
    payload = verify_token(token, principal)
    t0 = time.perf_counter()
    try:
        async with session_scope() as session:   # commit on success, rollback on error
            result = await execute_in_session(session, principal, payload)
            t_body = time.perf_counter()
        # Leaving the block committed: realtime pings fire only now.
        t_commit = time.perf_counter()
        result.setdefault("timings", {})
        result["timings"]["transaction_ms"] = round((t_commit - t0) * 1000, 1)
        result["timings"]["commit_ms"] = round((t_commit - t_body) * 1000, 1)
        return result
    except VoiceKotError as exc:
        await _audit_rejection(principal, payload, exc.code)
        raise
    except Exception:
        logger.exception("Voice KOT execution failed; rolled back.")
        await _audit_rejection(principal, payload, "internal_error")
        raise VoiceKotError("failed", "Could not update the KOT. Nothing was changed. Please try again.", 500)


async def _audit_rejection(principal: Dict[str, Any], payload: Dict[str, Any], code: str) -> None:
    try:
        async with session_scope() as s:
            await audit(s, "VOICE_KOT_REJECTED", user_id=principal.get("userId"),
                        tenant_id=principal.get("tenantId"),
                        detail=_audit_detail(payload, "rejected", reason=code))
    except Exception:
        logger.exception("Could not write voice rejection audit.")


async def check_result(session: AsyncSession, principal: Dict[str, Any], token: str) -> Dict[str, Any]:
    """Safe status check after a lost response. Never executes anything."""
    payload = verify_token(token, principal)
    row = (await session.execute(
        text("SELECT status, result, request_hash FROM voice_command_executions "
             "WHERE execution_id = :eid AND restaurant_id = :rid"),
        {"eid": payload["eid"], "rid": int(payload["rid"])},
    )).mappings().first()
    if row and row["status"] == "succeeded" and row["request_hash"] == _request_hash(payload):
        result = dict(row["result"] or {})
        result["duplicate"] = True
        return result
    return {"executed": False, "executionId": payload["eid"],
            "expired": time.time() > float(payload["exp"]),
            "message": "This command was not applied."}
