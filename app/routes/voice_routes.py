"""Kitchen voice input.

Phase 1: record -> transcribe -> return text.
Phase 2: interpret the text into a structured command (dish, quantity,
portion, action) and return it for display.
Phase 3: a VALID command comes back with a signed confirmation token; only
POST /kitchen/voice/execute, after the cook taps Confirm, changes KOT lines
(see app/services/voice_kot.py).

Transcribe and interpret never write to the database. Audio is held in memory for the duration of the request
and is never stored or logged.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.routes.deps import get_db, require_staff
from app.services import kitchen_commands, speech, voice_kot

logger = logging.getLogger("waiter.voice")

router = APIRouter(tags=["kitchen-voice"])

# Load the command word lists at startup (not on the first cook's request).
# A broken lexicon file is logged; voice commands then fail, nothing else does.
try:
    kitchen_commands.get_lexicon()
except Exception:
    logger.exception("Voice command lexicon failed to load.")

_ALLOWED_ROLES = {"admin", "manager", "kitchen"}
# A tap-and-release with no speech is a few hundred bytes of container
# headers; real 1-second Opus speech is several KB.
MIN_AUDIO_BYTES = 1_000
# 15 s auto-stop at ~32-128 kbps stays well under this.
MAX_AUDIO_BYTES = 3 * 1024 * 1024
MAX_DEPARTMENT_LEN = 64


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"success": False, "error": {"code": code, "message": message}},
    )


def _clean_department(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip()
    return value[:MAX_DEPARTMENT_LEN] or None


async def _load_menu(db: AsyncSession, restaurant_id: int):
    """The restaurant's menu rows (in-process cache, usually no DB round-trip)."""
    try:
        return await repo.get_menu_items(db, restaurant_id)
    except Exception:
        logger.exception("Menu lookup for voice failed; continuing without menu.")
        return []


async def _interpret(transcript: str, principal: Dict[str, Any], items, department):
    ctx = kitchen_commands.RestaurantContext(
        id=int(principal["outletId"]),
        slug=principal.get("restaurantSlug"),
        menu_items=items,
    )
    return await kitchen_commands.interpret_kitchen_command_async(transcript, ctx, department)


async def _confirmation(db: AsyncSession, principal: Dict[str, Any], command: Dict[str, Any],
                        department: Optional[str]) -> Optional[Dict[str, Any]]:
    """Read-only eligibility check + signed token for a VALID command."""
    if command.get("status") != kitchen_commands.VALID:
        return None
    try:
        return await voice_kot.preview(db, principal, command, department)
    except Exception:
        logger.exception("Voice confirmation preview failed.")
        return {"canConfirm": False, "message": "Could not check the kitchen queue. Please try again."}
    finally:
        await db.rollback()


@router.post("/kitchen/voice/transcribe")
async def transcribe_voice(
    request: Request,
    department: Optional[str] = None,
    principal: Dict[str, Any] = Depends(require_staff),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    t_start = time.perf_counter()

    if principal.get("role") not in _ALLOWED_ROLES:
        return _error(403, "forbidden", "Kitchen access required.")

    content_type = request.headers.get("content-type", "")
    if speech.extension_for(content_type) is None:
        return _error(415, "unsupported_audio", "This audio format is not supported.")

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_AUDIO_BYTES:
        return _error(413, "audio_too_large", "Recording is too long. Please keep it short.")

    # Read with a hard cap so a missing/false Content-Length can't push a
    # large body into memory.
    buf = bytearray()
    try:
        async for chunk in request.stream():
            buf.extend(chunk)
            if len(buf) > MAX_AUDIO_BYTES:
                return _error(413, "audio_too_large", "Recording is too long. Please keep it short.")
    except Exception:
        return _error(400, "upload_interrupted", "Upload was interrupted. Please try again.")
    if len(buf) < MIN_AUDIO_BYTES:
        return _error(422, "empty_audio", "No speech was recorded. Please try again.")
    t_received = time.perf_counter()

    # Menu names are the vocabulary hints and the interpreter's dish list.
    restaurant_id = int(principal["outletId"])
    items = await _load_menu(db, restaurant_id)
    # Read-only request: end the transaction now so no DB connection is held
    # while waiting on the speech API.
    await db.rollback()
    keywords = speech.build_keywords(i.get("name") for i in items)
    t_menu = time.perf_counter()

    try:
        result = await speech.transcribe(bytes(buf), content_type, keywords)
    except speech.SpeechError as exc:
        return _error(exc.status, exc.code, exc.message)
    finally:
        buf.clear()
    t_done = time.perf_counter()

    if not result.text:
        return _error(422, "no_speech", "No speech was recognised. Please try again.")

    dept = _clean_department(department)
    command = await _interpret(result.text, principal, items, dept)
    t_interp = time.perf_counter()
    confirmation = await _confirmation(db, principal, command, dept)
    t_end = time.perf_counter()

    def ms(a: float, b: float) -> int:
        return int((b - a) * 1000)

    return {
        "success": True,
        "transcript": result.text,
        "languages": result.languages,
        "command": command,
        "confirmation": confirmation,
        "timings": {
            "receive_ms": ms(t_start, t_received),
            "menu_ms": ms(t_received, t_menu),
            "transcribe_ms": result.model_ms,
            "interpret_ms": command.get("interpretMs"),
            "preview_ms": ms(t_interp, t_end),
            "server_ms": ms(t_start, t_end),
        },
    }


class InterpretIn(BaseModel):
    transcript: str = Field(..., max_length=500)
    department: Optional[str] = Field(default=None, max_length=MAX_DEPARTMENT_LEN)


@router.post("/kitchen/voice/interpret")
async def interpret_voice_text(
    body: InterpretIn,
    principal: Dict[str, Any] = Depends(require_staff),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Interpret already-transcribed text (no audio). Read-only, never executes."""
    t_start = time.perf_counter()
    if principal.get("role") not in _ALLOWED_ROLES:
        return _error(403, "forbidden", "Kitchen access required.")
    items = await _load_menu(db, int(principal["outletId"]))
    await db.rollback()
    dept = _clean_department(body.department)
    command = await _interpret(body.transcript, principal, items, dept)
    t_interp = time.perf_counter()
    confirmation = await _confirmation(db, principal, command, dept)
    return {
        "success": True,
        "transcript": body.transcript,
        "command": command,
        "confirmation": confirmation,
        "timings": {
            "interpret_ms": command.get("interpretMs"),
            "preview_ms": int((time.perf_counter() - t_interp) * 1000),
            "server_ms": int((time.perf_counter() - t_start) * 1000),
        },
    }


class ExecuteIn(BaseModel):
    token: str = Field(..., min_length=10, max_length=2000)
    # True = only report whether this command already ran (after a lost
    # response). Never executes.
    checkOnly: bool = False


@router.post("/kitchen/voice/execute")
async def execute_voice_command(
    body: ExecuteIn,
    principal: Dict[str, Any] = Depends(require_staff),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Apply a confirmed voice command to KOT lines (Phase 3).

    The body is only the signed token from the confirmation; the server
    re-validates everything against the live menu and KOT state. Repeating
    the same token returns the first result (idempotent).
    """
    t_start = time.perf_counter()
    if principal.get("role") not in _ALLOWED_ROLES:
        return _error(403, "forbidden", "Kitchen access required.")
    try:
        if body.checkOnly:
            result = await voice_kot.check_result(db, principal, body.token)
        else:
            # Auth is done: release this request's read session so the
            # command's own transaction is the only one doing work.
            await db.rollback()
            result = await voice_kot.execute(principal, body.token)
    except voice_kot.VoiceKotError as exc:
        resp = _error(exc.status, exc.code, exc.message)
        return resp
    result.setdefault("timings", {})["server_ms"] = int((time.perf_counter() - t_start) * 1000)
    return {"success": True, "result": result}
