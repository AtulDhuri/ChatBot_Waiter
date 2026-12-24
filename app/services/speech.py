"""Speech-to-text for kitchen voice input (Phase 1: transcription only).

The audio is passed to OpenAI exactly as the browser recorded it (no
re-encoding). Nothing here stores or logs the audio bytes or the transcript.
Menu dish names are sent as keyword hints so the model spells them the way
the restaurant's menu does; they are hints only, never forced into the text.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Iterable, List, Optional

from app.config import settings
from app.services.llm import _get_client

logger = logging.getLogger("waiter.speech")

# Browser recorder MIME (base type, lower-case) -> filename extension the
# transcription API recognises. Anything else is rejected before upload.
AUDIO_TYPES = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
}

# Expected spoken languages: English, Hindi, Marathi (often mixed).
LANGUAGES = ["en", "hi", "mr"]

_PROMPT = (
    "Short command spoken by a cook in an Indian restaurant kitchen, with "
    "background noise. It may mix English, Hindi and Marathi. It usually "
    "names a dish, a quantity and a status such as ready, started, preparing "
    "or served. Write dish names as on the menu and quantities as digits."
)

# Common status words; menu names are added per restaurant.
_STATUS_KEYWORDS = ["ready", "started", "preparing", "served", "tayar", "ban gaye"]

_MAX_KEYWORDS = 100
_MAX_KEYWORD_LEN = 60


class SpeechError(Exception):
    """A transcription failure with a stable code for the API response."""

    def __init__(self, code: str, status: int, message: str):
        super().__init__(code)
        self.code = code
        self.status = status
        self.message = message


@dataclass
class Transcript:
    text: str
    languages: List[str] = field(default_factory=list)
    model_ms: int = 0


def extension_for(content_type: Optional[str]) -> Optional[str]:
    """Return the file extension for an allowed audio MIME type, else None."""
    if not content_type:
        return None
    base = content_type.split(";", 1)[0].strip().lower()
    return AUDIO_TYPES.get(base)


def build_keywords(menu_names: Iterable[str]) -> List[str]:
    """Clean menu names into valid keyword hints.

    The API rejects the whole request if a keyword spans lines or contains
    '<' or '>', so such names are cleaned or skipped here.
    """
    seen = set()
    out: List[str] = []
    for raw in list(menu_names) + _STATUS_KEYWORDS:
        if not raw:
            continue
        kw = " ".join(str(raw).replace("<", " ").replace(">", " ").split())
        if not kw or len(kw) > _MAX_KEYWORD_LEN:
            continue
        key = kw.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(kw)
        if len(out) >= _MAX_KEYWORDS:
            break
    return out


def _hints(keywords: List[str]) -> dict:
    body: dict = {}
    if keywords:
        body["keywords"] = keywords
    if LANGUAGES:
        body["languages"] = LANGUAGES
    return body


async def transcribe(
    audio: bytes, content_type: str, keywords: List[str]
) -> Transcript:
    """Transcribe one short recording. Raises SpeechError on failure."""
    ext = extension_for(content_type)
    if ext is None:
        raise SpeechError("unsupported_audio", 415, "This audio format is not supported.")

    client = _get_client()
    if client is None:
        raise SpeechError(
            "not_configured", 503, "Voice input is not available right now."
        )

    import openai  # local import keeps module load light

    base_type = content_type.split(";", 1)[0].strip().lower()
    t0 = time.perf_counter()
    try:
        # One attempt only: a retry after a slow call would blow the latency
        # budget, and the cook can simply tap Try Again.
        resp = await client.with_options(max_retries=0).audio.transcriptions.create(
            model=settings.transcribe_model,
            file=(f"voice.{ext}", audio, base_type),
            prompt=_PROMPT,
            response_format="json",
            extra_body=_hints(keywords),
            timeout=settings.transcribe_timeout_s,
        )
    except openai.APITimeoutError:
        raise SpeechError("timeout", 504, "Voice service took too long. Please try again.")
    except openai.APIConnectionError:
        raise SpeechError("upstream_unreachable", 502, "Voice service is unreachable. Please try again.")
    except openai.RateLimitError:
        raise SpeechError("busy", 503, "Voice service is busy. Please try again.")
    except openai.BadRequestError as exc:
        # Usually unreadable/too-short audio. Log the API message, not audio.
        logger.warning("Transcription rejected: %s", getattr(exc, "message", exc))
        raise SpeechError("unreadable_audio", 422, "Could not understand the recording. Please try again.")
    except openai.APIStatusError as exc:
        logger.error("Transcription API error status=%s", exc.status_code)
        raise SpeechError("upstream_error", 502, "Voice service failed. Please try again.")
    model_ms = int((time.perf_counter() - t0) * 1000)

    text = (getattr(resp, "text", "") or "").strip()
    langs: List[str] = []
    extra = getattr(resp, "model_extra", None) or {}
    for item in extra.get("languages") or []:
        code = item.get("code") if isinstance(item, dict) else None
        if code:
            langs.append(str(code))
    return Transcript(text=text, languages=langs, model_ms=model_ms)
