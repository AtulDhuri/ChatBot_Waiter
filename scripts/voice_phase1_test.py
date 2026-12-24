"""Phase 1 voice input: end-to-end checks against the running HTTPS server.

Generates spoken test clips with OpenAI TTS (cached in %TEMP%\\dineos-voice),
optionally mixes in synthetic kitchen noise, posts them to
POST /kitchen/voice/transcribe as the kitchen user, and prints transcripts and
timings. Also checks error responses and that no order/KOT data changed.

Usage:
    $env:PYTHONPATH='d:\\CHATBOT-WAITER'
    .\\.venv\\Scripts\\python.exe scripts\\voice_phase1_test.py [--base https://127.0.0.1:8443]
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import statistics
import sys
import time
import wave

import httpx
import numpy as np
from sqlalchemy import text

from app.config import settings

CLIPS = [
    # (id, text, accent instructions, expected key words)
    ("en", "Two Chicken Soup ready",
     "Indian English accent, a busy cook speaking quickly and plainly."),
    ("hi", "Do Chicken Soup ready",
     "Hindi speaker from Mumbai, casual and quick, like a cook in a kitchen."),
    ("mr", "Don Chicken Soup tayar",
     "Marathi speaker from Pune, casual and quick, like a cook in a kitchen."),
    ("hi2", "Chicken Soup do ban gaye",
     "Hindi speaker, casual and quick, like a cook in a kitchen."),
]
CACHE = os.path.join(os.environ.get("TEMP", "."), "dineos-voice")


def tts(client, clip_id, phrase, instructions, fmt):
    os.makedirs(CACHE, exist_ok=True)
    ext = "ogg" if fmt == "opus" else fmt
    path = os.path.join(CACHE, f"{clip_id}.{ext}")
    if not os.path.exists(path):
        r = client.audio.speech.create(
            model="gpt-4o-mini-tts", voice="alloy", input=phrase,
            response_format=fmt, extra_body={"instructions": instructions},
        )
        with open(path, "wb") as f:
            f.write(r.content)
    with open(path, "rb") as f:
        return f.read()


def add_kitchen_noise(wav_bytes: bytes, snr_db: float, seed: int = 7) -> bytes:
    """Mix hiss, a 50 Hz exhaust-fan hum and random metal clangs into speech."""
    with wave.open(io.BytesIO(wav_bytes)) as w:
        rate, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        frames = w.readframes(w.getnframes())
    x = np.frombuffer(frames, dtype=np.int16).astype(np.float32)
    rng = np.random.default_rng(seed)
    n = len(x)
    tt = np.arange(n) / rate
    noise = rng.normal(0, 1, n) + 0.6 * np.sin(2 * np.pi * 50 * tt) + 0.3 * np.sin(2 * np.pi * 150 * tt)
    for _ in range(max(1, n // rate * 2)):           # ~2 clangs per second
        start = rng.integers(0, max(1, n - rate // 5))
        length = rate // 5
        env = np.exp(-np.linspace(0, 8, length))
        f = rng.uniform(1500, 4000)
        clang = 6 * env * np.sin(2 * np.pi * f * np.arange(length) / rate)
        noise[start:start + length] += clang[: n - start]
    p_sig = np.mean(x ** 2) + 1e-9
    p_noise = np.mean(noise ** 2) + 1e-9
    noise *= np.sqrt(p_sig / (p_noise * 10 ** (snr_db / 10)))
    y = np.clip(x + noise, -32768, 32767).astype(np.int16)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(ch); w.setsampwidth(width); w.setframerate(rate)
        w.writeframes(y.tobytes())
    return out.getvalue()


async def db_fingerprint():
    from app.db.database import engine
    async with engine.connect() as conn:
        rows = {}
        for name, q in {
            "orders": "SELECT count(*), md5(coalesce(string_agg(id::text||status||coalesce(payment_status,'')||coalesce(updated_at::text,''), ',' ORDER BY id),'')) FROM orders",
            "order_items": "SELECT count(*), md5(coalesce(string_agg(id::text||status||quantity::text||coalesce(updated_at::text,''), ',' ORDER BY id),'')) FROM order_items",
            "ready_inventory": "SELECT count(*), md5(coalesce(string_agg(t::text, ',' ORDER BY t::text),'')) FROM ready_inventory t",
            "menu_items": "SELECT count(*), md5(coalesce(string_agg(id::text||name||available::text, ',' ORDER BY id),'')) FROM menu_items",
        }.items():
            try:
                r = (await conn.execute(text(q))).first()
                rows[name] = (int(r[0]), r[1])
            except Exception as exc:  # table may not exist in every env
                rows[name] = ("n/a", type(exc).__name__)
                await conn.rollback()
    await engine.dispose()
    return rows


def post(c, body, ctype, cookies=True):
    t0 = time.perf_counter()
    r = c.post("/kitchen/voice/transcribe", content=body,
               headers={"Content-Type": ctype},
               **({} if cookies else {"cookies": {}}))
    ms = int((time.perf_counter() - t0) * 1000)
    try:
        data = r.json()
    except Exception:
        data = {"raw": r.text[:200]}
    return r.status_code, data, ms


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="https://127.0.0.1:8443")
    ap.add_argument("--repeat", type=int, default=3)
    args = ap.parse_args()

    from openai import OpenAI
    oc = OpenAI(api_key=settings.openai_api_key)

    before = asyncio.run(db_fingerprint())
    report = {"cases": [], "errors": [], "db_before": before}

    anon = httpx.Client(base_url=args.base, verify=False, timeout=30)
    st, data, _ = post(anon, b"\0" * 5000, "audio/webm")
    report["errors"].append(("no login", st, data))

    c = httpx.Client(base_url=args.base, verify=False, timeout=30)
    lr = c.post("/auth/kitchen-login", json={"username": "anjali", "password": "Kit@123456"})
    assert lr.status_code == 200, lr.text

    # Warm-up (first call pays TLS + menu cache fill).
    ogg = tts(oc, "en", CLIPS[0][1], CLIPS[0][2], "opus")
    post(c, ogg, "audio/ogg")

    for clip_id, phrase, instr in CLIPS:
        ogg = tts(oc, clip_id, phrase, instr, "opus")
        wav = tts(oc, clip_id, phrase, instr, "wav")
        variants = [
            ("clean ogg/opus", ogg, "audio/ogg;codecs=opus"),
            ("noise 10dB wav", add_kitchen_noise(wav, 10), "audio/wav"),
            ("noise 3dB wav", add_kitchen_noise(wav, 3), "audio/wav"),
        ]
        for label, body, ctype in variants:
            runs = []
            for i in range(args.repeat if label.startswith("clean") else 1):
                st, data, ms = post(c, body, ctype)
                runs.append((st, data, ms))
            texts = [d.get("transcript") or d.get("error", {}).get("code") for _, d, _ in runs]
            tm = [d.get("timings", {}) for _, d, _ in runs]
            report["cases"].append({
                "clip": clip_id, "spoken": phrase, "variant": label, "bytes": len(body),
                "status": [s for s, _, _ in runs], "transcripts": texts,
                "languages": [d.get("languages") for _, d, _ in runs],
                "roundtrip_ms": [m for _, _, m in runs],
                "transcribe_ms": [x.get("transcribe_ms") for x in tm],
                "server_ms": [x.get("server_ms") for x in tm],
            })

    # Error handling.
    report["errors"].append(("text/plain", *post(c, b"x" * 5000, "text/plain")[:2]))
    report["errors"].append(("tiny body", *post(c, b"\x1aE\xdf\xa3" * 10, "audio/webm")[:2]))
    report["errors"].append(("4 MB body", *post(c, b"\0" * (4 * 1024 * 1024), "audio/webm")[:2]))
    report["errors"].append(("garbage webm", *post(c, os.urandom(8000), "audio/webm")[:2]))
    silence = io.BytesIO()
    with wave.open(silence, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\0\0" * 16000 * 2)
    report["errors"].append(("2 s silence wav", *post(c, silence.getvalue(), "audio/wav")[:2]))
    report["errors"].append(("GET method", c.get("/kitchen/voice/transcribe").status_code, None))

    # Rapid duplicate submissions must each get a clean, independent answer.
    ogg = tts(oc, "en", CLIPS[0][1], CLIPS[0][2], "opus")
    async def burst():
        async with httpx.AsyncClient(base_url=args.base, verify=False, timeout=30,
                                     cookies=c.cookies) as ac:
            rs = await asyncio.gather(*[
                ac.post("/kitchen/voice/transcribe", content=ogg,
                        headers={"Content-Type": "audio/ogg"}) for _ in range(3)])
            return [(r.status_code, r.json().get("transcript")) for r in rs]
    report["burst_parallel_3"] = asyncio.run(burst())

    report["kitchen_page"] = c.get("/kitchen.html?r=pari").status_code
    report["kitchen_production_api"] = c.get("/kitchen/production?restaurant=pari").status_code
    report["kitchen_items_api"] = c.get("/kitchen/items?restaurant=pari").status_code

    after = asyncio.run(db_fingerprint())
    report["db_after"] = after
    report["db_unchanged"] = before == after

    clean = [m for case in report["cases"] if case["variant"].startswith("clean")
             for m in case["roundtrip_ms"]]
    stt = [m for case in report["cases"] if case["variant"].startswith("clean")
           for m in case["transcribe_ms"] if m is not None]
    report["latency_clean"] = {
        "roundtrip_median_ms": statistics.median(clean) if clean else None,
        "roundtrip_max_ms": max(clean) if clean else None,
        "transcribe_median_ms": statistics.median(stt) if stt else None,
        "n": len(clean),
    }
    print(json.dumps(report, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
