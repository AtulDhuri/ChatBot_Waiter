"""Phase 2 voice commands: end-to-end checks against the running HTTPS server.

1. Text interpretation via POST /kitchen/voice/interpret on the real menu.
2. Audio -> transcript -> command via POST /kitchen/voice/transcribe, using
   TTS clips cached by voice_phase1_test.py (%TEMP%\\dineos-voice).
3. Error handling, tenant scoping and a DB fingerprint before/after showing
   that no order/KOT/menu row changed.

Usage:
    $env:PYTHONPATH='d:\\CHATBOT-WAITER'
    .\\.venv\\Scripts\\python.exe scripts\\voice_phase2_test.py --base https://127.0.0.1:8444
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time

import httpx

sys.path.insert(0, os.path.dirname(__file__))
from voice_phase1_test import CACHE, add_kitchen_noise, db_fingerprint  # noqa: E402

TEXT_CASES = [
    # (transcript, expected status, expected dish name or reason)
    ("2 Chicken Soup ready", "VALID", "Chicken Souo"),
    ("Chicken Soup 2 ready", "VALID", "Chicken Souo"),
    ("Ready 2 Chicken Soup", "VALID", "Chicken Souo"),
    ("Do Chicken Soup ready", "VALID", "Chicken Souo"),
    ("Chicken Soup do ban gaye", "VALID", "Chicken Souo"),
    ("Two Chicken Soup start", "VALID", "Chicken Souo"),
    ("Chicken Soup do chalu karo", "VALID", "Chicken Souo"),
    ("Don Chicken Soup tayar", "VALID", "Chicken Souo"),
    ("दान चिकन सूप तैयार।", "VALID", "Chicken Souo"),
    ("चिकन सूप दो बन गए।", "VALID", "Chicken Souo"),
    ("teen paneer tikka shuru karo", "VALID", "Paneer Tikka"),
    ("2 medu vada ready", "VALID", "Medu wada"),
    ("ek pahadi kabab tayar zala", "VALID", "Pahadi Kabab"),
    ("2 paneer ready", "AMBIGUOUS", "DISH_AMBIGUOUS"),
    ("chicken soup ready", "AMBIGUOUS", "QUANTITY_REQUIRED"),
    ("2 pizza ready", "INVALID", "DISH_NOT_FOUND"),
    ("2 tamatar shorba ready", "INVALID", "DISH_NOT_FOUND"),
    ("Duck adobo 2 ready", "INVALID", "DISH_UNAVAILABLE"),
    ("2 chicken soup served", "UNSUPPORTED", "UNSUPPORTED_ACTION"),
    ("2 chicken soup and 3 tomato soup ready", "UNSUPPORTED", "MULTIPLE_COMMANDS"),
    ("2 half chicken soup ready", "INVALID", "PORTION_NOT_AVAILABLE"),
    ("", "INVALID", "EMPTY_TRANSCRIPT"),
]
AUDIO = [("en", "Two Chicken Soup ready"), ("hi", "Do Chicken Soup ready"),
         ("mr", "Don Chicken Soup tayar"), ("hi2", "Chicken Soup do ban gaye")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="https://127.0.0.1:8444")
    args = ap.parse_args()
    report = {"db_before": asyncio.run(db_fingerprint())}

    anon = httpx.Client(base_url=args.base, verify=False, timeout=30)
    report["interpret_no_login"] = anon.post("/kitchen/voice/interpret", json={"transcript": "x"}).status_code

    c = httpx.Client(base_url=args.base, verify=False, timeout=30)
    assert c.post("/auth/kitchen-login", json={"username": "anjali", "password": "Kit@123456"}).status_code == 200

    c.post("/kitchen/voice/interpret", json={"transcript": "warm up"})
    text_rows, server_ms, interp_ms, passed = [], [], [], 0
    for transcript, want_status, want in TEXT_CASES:
        t0 = time.perf_counter()
        r = c.post("/kitchen/voice/interpret", json={"transcript": transcript})
        rt = (time.perf_counter() - t0) * 1000
        cmd = r.json()["command"]
        got = cmd["dishName"] if cmd["status"] == "VALID" else cmd["reason"]
        good = cmd["status"] == want_status and got == want
        passed += good
        server_ms.append(r.json()["timings"]["server_ms"])
        interp_ms.append(cmd["interpretMs"])
        text_rows.append({"t": transcript, "ok": good, "status": cmd["status"], "got": got,
                          "id": cmd["dishId"], "q": cmd["quantity"], "a": cmd["action"],
                          "interpret_ms": cmd["interpretMs"], "roundtrip_ms": round(rt)})
    report["text"] = {"passed": passed, "total": len(TEXT_CASES), "rows": text_rows,
                      "interpret_ms_median": statistics.median(interp_ms),
                      "interpret_ms_max": max(interp_ms),
                      "server_ms_median": statistics.median(server_ms)}

    # Department scoping through the API.
    d1 = c.post("/kitchen/voice/interpret", json={"transcript": "2 chicken ready", "department": "Soup"}).json()["command"]
    d2 = c.post("/kitchen/voice/interpret", json={"transcript": "2 paneer tikka ready", "department": "Soup"}).json()["command"]
    report["department"] = [(d1["status"], d1["dishName"]), (d2["status"], d2["reason"])]
    report["validation_422"] = c.post("/kitchen/voice/interpret", json={"transcript": "x" * 600}).status_code

    # Audio end to end.
    audio_rows = []
    for clip, spoken in AUDIO:
        ogg = open(os.path.join(CACHE, clip + ".ogg"), "rb").read()
        wav = open(os.path.join(CACHE, clip + ".wav"), "rb").read()
        for label, body, ctype in (("clean", ogg, "audio/ogg"), ("noise10", add_kitchen_noise(wav, 10), "audio/wav")):
            t0 = time.perf_counter()
            r = c.post("/kitchen/voice/transcribe", content=body, headers={"Content-Type": ctype})
            rt = (time.perf_counter() - t0) * 1000
            d = r.json()
            cmd = d.get("command") or {}
            audio_rows.append({"clip": clip, "v": label, "spoken": spoken, "heard": d.get("transcript"),
                               "status": cmd.get("status"), "reason": cmd.get("reason"),
                               "dish": cmd.get("dishName"), "q": cmd.get("quantity"), "a": cmd.get("action"),
                               "transcribe_ms": d.get("timings", {}).get("transcribe_ms"),
                               "interpret_ms": d.get("timings", {}).get("interpret_ms"),
                               "roundtrip_ms": round(rt)})
    report["audio"] = audio_rows

    report["kitchen_page"] = c.get("/kitchen.html?r=pari").status_code
    report["orders_api"] = c.get("/orders?restaurant=pari").status_code
    report["production_api"] = c.get("/kitchen/production?restaurant=pari").status_code
    report["db_after"] = asyncio.run(db_fingerprint())
    report["db_unchanged"] = report["db_before"] == report["db_after"]
    out = os.path.join(os.environ.get("TEMP", "."), "voice_phase2_report.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1, default=str)
    print(out)


if __name__ == "__main__":
    main()
