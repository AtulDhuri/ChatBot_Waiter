"""Capture current guest-UI screenshots into demo-recording/new-ui/.

Read-only: it starts a guest session, asks a question, browses the menu and
fills a cart, but never places an order.

Env: DINEOS_BASE (default http://127.0.0.1:8000), DINEOS_SLUG (default asm),
CHROME_PATH (optional Chromium executable).
"""
import os, sys
from pathlib import Path
from playwright.sync_api import sync_playwright

sys.stdout.reconfigure(encoding="utf-8")
BASE = os.environ.get("DINEOS_BASE", "http://127.0.0.1:8000")
SLUG = os.environ.get("DINEOS_SLUG", "asm")
OUT = Path(__file__).resolve().parent.parent / "demo-recording" / "new-ui"
OUT.mkdir(parents=True, exist_ok=True)
PHONE = {"viewport": {"width": 400, "height": 820}, "device_scale_factor": 2, "is_mobile": True, "has_touch": True}


def shot(page, name, wait=1200):
    page.wait_for_timeout(wait)
    page.screenshot(path=str(OUT / f"{name}.png"))
    print("saved", name)


def say(page, msg, wait):
    box = page.locator("input.wa-input").last
    box.fill(msg)
    box.press("Enter")
    page.wait_for_timeout(wait)


with sync_playwright() as pw:
    b = pw.chromium.launch(executable_path=os.environ.get("CHROME_PATH") or None)
    page = b.new_context(**PHONE).new_page()
    page.goto(f"{BASE}/?r={SLUG}", wait_until="networkidle")
    shot(page, "guest-01-welcome")
    page.get_by_text("Eat-in").first.click()
    page.wait_for_timeout(600)
    page.locator("input").first.fill("5")
    page.locator("input").first.press("Enter")
    page.get_by_text("You're at table 5").wait_for(timeout=60000)

    say(page, "What vegetarian starters do you recommend?", 20000)
    shot(page, "guest-02-chat-answer")

    page.get_by_role("button", name="Show Menu").first.click()
    page.wait_for_timeout(3000)
    page.get_by_role("button", name="Starters").first.click()
    page.wait_for_timeout(1500)
    page.locator(".wa-body, [class*=body]").first.evaluate("e => e.scrollTop = e.scrollHeight") if page.locator(".wa-body").count() else None
    shot(page, "guest-03-menu")

    say(page, "2 paneer tikka", 15000)
    shot(page, "guest-04-nl-order")
    for msg in ["1 dal tadka", "2 butter naan", "1 gulab jamun"]:
        say(page, msg, 12000)

    say(page, "cart", 3000)
    page.locator(".wa-serve-chip").last.evaluate("e => e.scrollIntoView({block: 'end'})")
    shot(page, "guest-05b-cart-bottom", 600)
    page.get_by_text("Your order").last.evaluate("e => e.scrollIntoView({block: 'start'})")
    shot(page, "guest-05-cart-serving-order", 600)
    b.close()
