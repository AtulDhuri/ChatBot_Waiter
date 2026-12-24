"""Phase 3 voice KOT execution: database tests.

These run against the configured database, but every test works in its own
throwaway restaurants (created at the start, deleted with ON DELETE CASCADE
at the end), so real restaurants' orders are never read or written. Audit
rows written for the throwaway restaurants are deleted too.

Run: .\\.venv\\Scripts\\python.exe -m pytest tests/test_voice_kot.py -q
"""
import asyncio
import json
import statistics
import time
import uuid

import pytest
from sqlalchemy import text

from app.db import repository as repo
from app.db.database import AsyncSessionLocal, engine, session_scope
from app.services import voice_kot as vk
from app.services.kitchen_commands import MARK_READY, START_PREPARING

LOOP = asyncio.new_event_loop()
run = LOOP.run_until_complete
TIMINGS = {"execute_ms": [], "transaction_ms": [], "validate_ms": [], "allocate_ms": [], "update_ms": []}


# ── Fixtures ───────────────────────────────────────────────────────────────

class World:
    def __init__(self):
        self.rids = []
        self.menu = {}
        self.t0 = None

    async def restaurant(self, label):
        async with session_scope() as s:
            rid = (await s.execute(text(
                "INSERT INTO restaurants (slug, name) VALUES (:s, :n) RETURNING id"),
                {"s": f"vt-{label}-{uuid.uuid4().hex[:8]}", "n": f"Voice test {label}"})).scalar_one()
        self.rids.append(rid)
        return rid

    async def dish(self, rid, name, dept, price=100, available=True):
        async with session_scope() as s:
            mid = (await s.execute(text(
                "INSERT INTO menu_items (restaurant_id, name, category, department, price, available) "
                "VALUES (:r, :n, :d, :d, :p, :a) RETURNING id"),
                {"r": rid, "n": name, "d": dept, "p": price, "a": available})).scalar_one()
        return mid

    async def order(self, rid, lines, minutes_ago=0, table="1"):
        """lines: [(menu_id or None, name, qty, status)]. Returns (order_id, [item ids])."""
        async with session_scope() as s:
            oid = (await s.execute(text(
                "INSERT INTO orders (restaurant_id, order_no, table_number, created_at) "
                "VALUES (:r, :no, :t, now() - make_interval(mins => :m)) RETURNING id"),
                {"r": rid, "no": uuid.uuid4().hex[:6], "t": table, "m": minutes_ago})).scalar_one()
            ids = []
            for i, (mid, name, qty, status) in enumerate(lines, start=1):
                ids.append((await s.execute(text(
                    "INSERT INTO order_items (order_id, restaurant_id, menu_item_id, name, price, quantity, "
                    "line_total, status, serve_order, created_at) VALUES (:o, :r, :m, :n, 100, :q, :lt, :st, :so, "
                    "now() - make_interval(mins => :ago)) RETURNING id"),
                    {"o": oid, "r": rid, "m": mid, "n": name, "q": qty, "lt": 100 * qty, "st": status,
                     "so": i, "ago": minutes_ago})).scalar_one())
            await repo._refresh_order_from_items(s, oid, rid)
        return oid, ids

    async def cleanup(self):
        async with session_scope() as s:
            for rid in self.rids:
                await s.execute(text(
                    "DELETE FROM audit_logs WHERE tenant_id = :r AND created_at >= :t0 AND event_type IN "
                    "('VOICE_KOT_EXECUTED','VOICE_KOT_REJECTED','ITEM_READY')"), {"r": rid, "t0": self.t0})
            await s.execute(text("DELETE FROM restaurants WHERE id = ANY(:ids)"), {"ids": self.rids})


@pytest.fixture
def w():
    world = World()
    world.t0 = run(_now())
    yield world
    run(world.cleanup())


async def _now():
    async with engine.connect() as c:
        return (await c.execute(text("SELECT now()"))).scalar_one()


def principal(rid, role="kitchen"):
    return {"outletId": rid, "tenantId": rid, "userId": None, "role": role}


def token(rid, mid, qty, action, dept=None, portion=None, now=None, p=None):
    cmd = {"dishId": mid, "quantity": qty, "action": action, "portion": portion}
    return vk.sign_confirmation(p or principal(rid), cmd, dept, now=now)["token"]


async def state(rid, name=None, mid=None):
    """[(order_id, status, qty, id)] for a dish, FIFO order."""
    async with engine.connect() as c:
        rows = (await c.execute(text(
            "SELECT order_id, status, quantity, id FROM order_items WHERE restaurant_id = :r "
            "AND (CAST(:m AS INTEGER) IS NULL OR menu_item_id = CAST(:m AS INTEGER)) "
            "AND (CAST(:n AS TEXT) IS NULL OR name = CAST(:n AS TEXT)) ORDER BY created_at, id"),
            {"r": rid, "m": mid, "n": name})).all()
    return [tuple(r) for r in rows]


def totals(rows):
    out = {}
    for _, st, q, _ in rows:
        out[st] = out.get(st, 0) + q
    return out


async def execute(rid, tok, p=None):
    t0 = time.perf_counter()
    res = await vk.execute(p or principal(rid), tok)
    TIMINGS["execute_ms"].append((time.perf_counter() - t0) * 1000)
    for k in ("transaction_ms", "validate_ms", "allocate_ms", "update_ms"):
        if k in res.get("timings", {}):
            TIMINGS[k].append(res["timings"][k])
    return res


async def rejected(coro, code):
    with pytest.raises(vk.VoiceKotError) as e:
        await coro
    assert e.value.code == code, (e.value.code, e.value.message)
    return e.value


async def order_row(oid):
    async with engine.connect() as c:
        return dict((await c.execute(text("SELECT status, subtotal, total FROM orders WHERE id = :o"),
                                     {"o": oid})).mappings().first())


async def history(item_ids):
    async with engine.connect() as c:
        return [dict(r) for r in (await c.execute(text(
            "SELECT order_item_id, from_status, to_status, reason, metadata FROM item_status_history "
            "WHERE order_item_id = ANY(:ids) ORDER BY id"), {"ids": item_ids})).mappings().all()]


# ── 1, 2, 4, 20: start / ready / partial quantities / conservation ─────────

def test_start_then_ready_partial(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 10, "pending")], minutes_ago=20)
        await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")], minutes_ago=10)
        assert totals(await state(rid, mid=soup)) == {"pending": 10, "preparing": 2}

        r = await execute(rid, token(rid, soup, 3, START_PREPARING))
        assert r["executed"] and r["message"] == "3 Chicken Soup started"
        assert totals(await state(rid, mid=soup)) == {"pending": 7, "preparing": 5}

        r = await execute(rid, token(rid, soup, 2, MARK_READY))
        assert r["message"] == "2 Chicken Soup marked Ready"
        assert totals(await state(rid, mid=soup)) == {"pending": 7, "preparing": 3, "ready": 2}
        assert sum(totals(await state(rid, mid=soup)).values()) == 12      # nothing created or lost
    run(body())


def test_accepted_counts_as_pending(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 2, "accepted")])
        await execute(rid, token(rid, soup, 2, START_PREPARING))
        assert totals(await state(rid, mid=soup)) == {"preparing": 2}
    run(body())


# ── 3, 19: FIFO across several KOTs (spec example) ─────────────────────────

def test_fifo_spec_example(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        o101, _ = await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")], minutes_ago=30, table="101")
        o102, _ = await w.order(rid, [(soup, "Chicken Soup", 3, "preparing")], minutes_ago=25, table="102")
        o103, _ = await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")], minutes_ago=20, table="103")
        r = await execute(rid, token(rid, soup, 4, MARK_READY))
        by_order = {}
        for oid, st, q, _ in await state(rid, mid=soup):
            by_order.setdefault(oid, {}).setdefault(st, 0)
            by_order[oid][st] += q
        assert by_order[o101] == {"ready": 2}
        assert by_order[o102] == {"ready": 2, "preparing": 1}
        assert by_order[o103] == {"preparing": 2}
        assert [(a["order_id"], a["quantity"]) for a in r["allocations"]] == [(o101, 2), (o102, 2)]
        # Order statuses recomputed by the shared logic.
        assert (await order_row(o101))["status"] == "ready"
        assert (await order_row(o102))["status"] == "preparing"
    run(body())


def test_fifo_same_timestamp_uses_id(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        # Two lines in one order, identical created_at: lower id goes first.
        oid, (a, b) = await w.order(rid, [(soup, "Chicken Soup", 1, "pending"), (soup, "Chicken Soup", 1, "pending")])
        r = await execute(rid, token(rid, soup, 1, START_PREPARING))
        assert [x["order_item_id"] for x in r["allocations"]] == [a]
    run(body())


def test_newer_order_untouched_while_older_eligible(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        old, _ = await w.order(rid, [(soup, "Chicken Soup", 5, "pending")], minutes_ago=30)
        new, _ = await w.order(rid, [(soup, "Chicken Soup", 5, "pending")], minutes_ago=1)
        await execute(rid, token(rid, soup, 4, START_PREPARING))
        rows = await state(rid, mid=soup)
        assert all(st == "pending" for oid, st, q, _ in rows if oid == new)
        assert totals([r for r in rows if r[0] == old]) == {"pending": 1, "preparing": 4}
    run(body())


def test_split_preserves_line_details(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        oid, (iid,) = await w.order(rid, [(soup, "Chicken Soup", 3, "pending")], minutes_ago=15)
        before = await order_row(oid)
        r = await execute(rid, token(rid, soup, 2, START_PREPARING))
        new_id = r["allocations"][0]["order_item_id"]
        async with engine.connect() as c:
            rows = {x["id"]: dict(x) for x in (await c.execute(text(
                "SELECT id, order_id, menu_item_id, name, price, quantity, line_total, status, created_at, serve_order "
                "FROM order_items WHERE order_id = :o"), {"o": oid})).mappings()}
        orig, new = rows[iid], rows[new_id]
        assert (orig["quantity"], orig["status"], float(orig["line_total"])) == (1, "pending", 100.0)
        assert (new["quantity"], new["status"], float(new["line_total"])) == (2, "preparing", 200.0)
        for k in ("order_id", "menu_item_id", "name", "price", "created_at", "serve_order"):
            assert orig[k] == new[k], k
        after = await order_row(oid)
        assert (after["subtotal"], after["total"]) == (before["subtotal"], before["total"])    # bill unchanged
        hist = await history([iid, new_id])
        assert any(h["order_item_id"] == iid and h["metadata"].get("action") == "voice_split" for h in hist)
        assert any(h["order_item_id"] == new_id and h["from_status"] == "pending" and h["to_status"] == "preparing" for h in hist)
    run(body())


# ── 5, 6: Half / Full stay separate ────────────────────────────────────────

def test_half_and_full_separate(w):
    async def body():
        rid = await w.restaurant("a")
        half = await w.dish(rid, "Paneer Butter Masala Half", "Main")
        full = await w.dish(rid, "Paneer Butter Masala Full", "Main")
        await w.order(rid, [(half, "Paneer Butter Masala Half", 4, "pending"),
                            (full, "Paneer Butter Masala Full", 6, "pending")], minutes_ago=20)
        await w.order(rid, [(half, "Paneer Butter Masala Half", 2, "preparing"),
                            (full, "Paneer Butter Masala Full", 3, "preparing")], minutes_ago=10)
        await execute(rid, token(rid, half, 2, MARK_READY, portion="HALF"))
        assert totals(await state(rid, mid=half)) == {"pending": 4, "ready": 2}
        assert totals(await state(rid, mid=full)) == {"pending": 6, "preparing": 3}
        await execute(rid, token(rid, full, 3, MARK_READY, portion="FULL"))
        assert totals(await state(rid, mid=full)) == {"pending": 6, "ready": 3}
        assert totals(await state(rid, mid=half)) == {"pending": 4, "ready": 2}
        await rejected(execute(rid, token(rid, half, 1, MARK_READY)), "insufficient_quantity")
    run(body())


# ── 7, 8: insufficient quantity / invalid transitions ──────────────────────

def test_insufficient_and_wrong_source_status(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 5, "pending"), ], minutes_ago=5)
        await w.order(rid, [(soup, "Chicken Soup", 1, "preparing")], minutes_ago=4)
        await w.order(rid, [(soup, "Chicken Soup", 2, "ready")], minutes_ago=3)
        await w.order(rid, [(soup, "Chicken Soup", 2, "served")], minutes_ago=2)
        before = await state(rid, mid=soup)
        e = await rejected(execute(rid, token(rid, soup, 2, MARK_READY)), "insufficient_quantity")
        assert e.message == "Only 1 Chicken Soup is currently preparing."      # pending never jumps to ready
        e = await rejected(execute(rid, token(rid, soup, 6, START_PREPARING)), "insufficient_quantity")
        assert e.message == "Only 5 Chicken Soup are currently pending."
        assert await state(rid, mid=soup) == before                           # nothing moved, no split
    run(body())


def test_nothing_eligible_message(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        e = await rejected(execute(rid, token(rid, soup, 1, MARK_READY)), "insufficient_quantity")
        assert e.message == "No Chicken Soup is currently preparing."
    run(body())


# ── 9, 10, 11: department, tenant, menu ────────────────────────────────────

def test_department_scope(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 2, "pending")])
        await rejected(execute(rid, token(rid, soup, 1, START_PREPARING, dept="Tandoor")), "department_not_authorized")
        assert totals(await state(rid, mid=soup)) == {"pending": 2}
        await execute(rid, token(rid, soup, 1, START_PREPARING, dept="soup"))
        assert totals(await state(rid, mid=soup)) == {"pending": 1, "preparing": 1}
    run(body())


def test_cross_restaurant(w):
    async def body():
        a = await w.restaurant("a")
        b = await w.restaurant("b")
        soup_a = await w.dish(a, "Chicken Soup", "Soup")
        soup_b = await w.dish(b, "Chicken Soup", "Soup")
        await w.order(a, [(soup_a, "Chicken Soup", 2, "pending")])
        await w.order(b, [(soup_b, "Chicken Soup", 2, "pending")])
        # A's token used by a B user: rejected before touching the DB.
        await rejected(execute(b, token(a, soup_a, 1, START_PREPARING), p=principal(b)), "forbidden")
        # A's user naming B's dish id: not on A's menu.
        await rejected(execute(a, token(a, soup_b, 1, START_PREPARING)), "dish_not_found")
        # A executes: B is untouched.
        await execute(a, token(a, soup_a, 2, START_PREPARING))
        assert totals(await state(b, mid=soup_b)) == {"pending": 2}
        assert totals(await state(a, mid=soup_a)) == {"preparing": 2}
    run(body())


def test_unknown_and_unavailable_dish(w):
    async def body():
        rid = await w.restaurant("a")
        gone = await w.dish(rid, "Duck Adobo", "Main", available=False)
        await w.order(rid, [(gone, "Duck Adobo", 1, "pending")])
        await rejected(execute(rid, token(rid, 999999999, 1, START_PREPARING)), "dish_not_found")
        await rejected(execute(rid, token(rid, gone, 1, START_PREPARING)), "dish_unavailable")
        assert totals(await state(rid, mid=gone)) == {"pending": 1}
    run(body())


def test_name_fallback_only_for_unique_names(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        tea_bar = await w.dish(rid, "Tea", "Bar")
        tea_bf = await w.dish(rid, "Tea", "Breakfast")
        # Lines whose menu_item_id was cleared by a menu re-upload.
        await w.order(rid, [(None, "Chicken Soup", 2, "pending"), (None, "Tea", 2, "pending")])
        await execute(rid, token(rid, soup, 2, START_PREPARING))
        assert totals(await state(rid, name="Chicken Soup")) == {"preparing": 2}
        # "Tea" exists twice on the menu: an unlinked Tea line is never guessed.
        await rejected(execute(rid, token(rid, tea_bar, 1, START_PREPARING)), "insufficient_quantity")
        assert totals(await state(rid, name="Tea")) == {"pending": 2}
    run(body())


# ── Token checks ───────────────────────────────────────────────────────────

def test_token_tampering_and_expiry(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 3, "pending")])
        good = token(rid, soup, 1, START_PREPARING)
        body_, sig = good.split(".")
        payload = json.loads(vk._b64d(body_))
        payload["q"] = 3
        forged = vk._b64e(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()) + "." + sig
        await rejected(execute(rid, forged), "invalid_command")
        await rejected(execute(rid, "garbage.token"), "invalid_command")
        old = token(rid, soup, 1, START_PREPARING, now=time.time() - 600)
        await rejected(execute(rid, old), "command_expired")
        other_user = {"outletId": rid, "tenantId": rid, "userId": 12345, "role": "kitchen"}
        await rejected(execute(rid, good, p=other_user), "forbidden")
        assert totals(await state(rid, mid=soup)) == {"pending": 3}
    run(body())


# ── 12, 13: duplicate confirmation / retry ─────────────────────────────────

def test_duplicate_confirm_is_idempotent(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 5, "preparing")])
        tok = token(rid, soup, 2, MARK_READY)
        first = await execute(rid, tok)
        again = await execute(rid, tok)
        assert first["executed"] and not first["duplicate"]
        assert again["duplicate"] and again["executionId"] == first["executionId"]
        assert again["allocations"] == first["allocations"]
        assert totals(await state(rid, mid=soup)) == {"preparing": 3, "ready": 2}
        # A new, identical-looking command is a NEW command (new execution id).
        await execute(rid, token(rid, soup, 2, MARK_READY))
        assert totals(await state(rid, mid=soup)) == {"preparing": 1, "ready": 4}
        # check_result: reports, never executes.
        async with session_scope() as s:
            chk = await vk.check_result(s, principal(rid), tok)
            fresh = await vk.check_result(s, principal(rid), token(rid, soup, 1, MARK_READY))
        assert chk["executed"] and chk["duplicate"]
        assert fresh["executed"] is False
        assert totals(await state(rid, mid=soup)) == {"preparing": 1, "ready": 4}
    run(body())


def test_retry_after_expiry_returns_original(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 2, "pending")])
        tok = token(rid, soup, 2, START_PREPARING)
        await execute(rid, tok)
        payload = vk.verify_token(tok, principal(rid))
        async with session_scope() as s:   # retry long after: original result, not "expired"
            r = await vk.execute_in_session(s, principal(rid), payload, now=time.time() + 3600)
        assert r["duplicate"] and r["executed"]
    run(body())


def test_rejected_attempt_does_not_burn_the_id(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        tok = token(rid, soup, 2, MARK_READY)
        await rejected(execute(rid, tok), "insufficient_quantity")
        await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")])
        r = await execute(rid, tok)                 # same id, state now allows it
        assert r["executed"] and not r["duplicate"]
    run(body())


# ── 14: concurrency ────────────────────────────────────────────────────────

def test_concurrent_commands_cannot_double_allocate(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 1, "preparing")], minutes_ago=3)
        await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")], minutes_ago=2)
        results = await asyncio.gather(
            vk.execute(principal(rid), token(rid, soup, 2, MARK_READY)),
            vk.execute(principal(rid), token(rid, soup, 2, MARK_READY)),
            return_exceptions=True)
        ok = [r for r in results if isinstance(r, dict)]
        bad = [r for r in results if isinstance(r, vk.VoiceKotError)]
        assert len(ok) == 1 and len(bad) == 1, results
        assert bad[0].code == "insufficient_quantity"
        assert bad[0].message == "Only 1 Chicken Soup is currently preparing."
        assert totals(await state(rid, mid=soup)) == {"preparing": 1, "ready": 2}
    run(body())


def test_concurrent_same_token_runs_once(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 6, "pending")])
        tok = token(rid, soup, 2, START_PREPARING)
        results = await asyncio.gather(*[vk.execute(principal(rid), tok) for _ in range(4)])
        assert sum(1 for r in results if not r["duplicate"]) == 1
        assert totals(await state(rid, mid=soup)) == {"pending": 4, "preparing": 2}
    run(body())


def test_concurrent_voice_and_manual(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        _, (a,) = await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")], minutes_ago=5)
        _, (b,) = await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")], minutes_ago=4)

        async def manual():
            async with session_scope() as s:
                return await repo.bulk_update_item_status(s, rid, [a, b], "ready")
        results = await asyncio.gather(vk.execute(principal(rid), token(rid, soup, 3, MARK_READY)),
                                       manual(), return_exceptions=True)
        # Either order is fine: voice first (3 ready, then manual readies the
        # rest) or manual first (voice then finds nothing preparing).
        voice = results[0]
        assert isinstance(voice, dict) or (isinstance(voice, vk.VoiceKotError) and voice.code == "insufficient_quantity"), voice
        assert not isinstance(results[1], Exception), results[1]
        rows = await state(rid, mid=soup)
        assert totals(rows) == {"ready": 4}                    # conservation: still exactly 4
        assert all(q > 0 for _, _, q, _ in rows)
    run(body())


# ── 15: rollback ───────────────────────────────────────────────────────────

def test_failure_rolls_back_everything(w, monkeypatch):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        oid, _ = await w.order(rid, [(soup, "Chicken Soup", 3, "pending")])
        before_rows, before_order = await state(rid, mid=soup), await order_row(oid)
        real = repo.bulk_update_item_status

        async def boom(*a, **k):
            await real(*a, **k)                     # rows already moved inside the tx ...
            raise RuntimeError("simulated failure")  # ... then fail
        monkeypatch.setattr(repo, "bulk_update_item_status", boom)
        tok = token(rid, soup, 2, START_PREPARING)
        await rejected(execute(rid, tok), "failed")
        assert await state(rid, mid=soup) == before_rows           # split undone too
        assert await order_row(oid) == before_order
        async with engine.connect() as c:
            assert (await c.execute(text("SELECT count(*) FROM voice_command_executions WHERE restaurant_id = :r"),
                                    {"r": rid})).scalar_one() == 0
        monkeypatch.setattr(repo, "bulk_update_item_status", real)
        assert (await execute(rid, tok))["executed"]                # same id works afterwards
    run(body())


# ── 17: stale confirmation ─────────────────────────────────────────────────

def test_stale_confirmation(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        _, (iid,) = await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")])
        cmd = {"dishId": soup, "quantity": 2, "action": MARK_READY, "portion": None}
        async with session_scope() as s:
            conf = await vk.preview(s, principal(rid), cmd, None)
        assert conf["canConfirm"] and conf["available"] == 2
        async with session_scope() as s:                     # another cook taps Ready by hand
            await repo.update_item_status(s, iid, "ready", restaurant_id=rid)
        e = await rejected(execute(rid, conf["token"]), "insufficient_quantity")
        assert e.message == "No Chicken Soup is currently preparing."
    run(body())


def test_preview_is_read_only(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 1, "preparing")])
        before = await state(rid, mid=soup)
        cmd = {"dishId": soup, "quantity": 2, "action": MARK_READY, "portion": None}
        async with session_scope() as s:
            conf = await vk.preview(s, principal(rid), cmd, None)
        assert not conf["canConfirm"] and conf["message"] == "Only 1 Chicken Soup is currently preparing."
        assert "token" not in conf
        assert await state(rid, mid=soup) == before
    run(body())


# ── Audit ──────────────────────────────────────────────────────────────────

def test_audit_records(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 2, "preparing")])
        ok = await execute(rid, token(rid, soup, 2, MARK_READY, dept="Soup"))
        await rejected(execute(rid, token(rid, soup, 5, MARK_READY)), "insufficient_quantity")
        async with engine.connect() as c:
            rows = [dict(r) for r in (await c.execute(text(
                "SELECT event_type, detail FROM audit_logs WHERE tenant_id = :r AND created_at >= :t0 "
                "AND event_type LIKE 'VOICE_KOT_%' ORDER BY id"), {"r": rid, "t0": w.t0})).mappings()]
        assert [r["event_type"] for r in rows] == ["VOICE_KOT_EXECUTED", "VOICE_KOT_REJECTED"]
        d = rows[0]["detail"]
        assert d["execution_id"] == ok["executionId"] and d["menu_item_id"] == soup and d["quantity"] == 2
        assert d["action"] == MARK_READY and d["department"] == "Soup" and d["result"] == "succeeded"
        assert sorted(d["affected_order_item_ids"]) == sorted(a["order_item_id"] for a in ok["allocations"])
        assert rows[1]["detail"]["error_reason"] == "insufficient_quantity"
        assert "transcript" not in json.dumps(rows)
    run(body())


# ── Manual KOT actions still work on split lines ───────────────────────────

def test_manual_actions_after_voice_split(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        oid, (orig,) = await w.order(rid, [(soup, "Chicken Soup", 3, "pending")])
        r = await execute(rid, token(rid, soup, 2, START_PREPARING))
        moved = r["allocations"][0]["order_item_id"]
        async with session_scope() as s:   # manual: accept the remaining 1, then ready both
            await repo.update_item_status(s, orig, "preparing", order_id=oid, restaurant_id=rid)
        async with session_scope() as s:
            done = await repo.bulk_update_item_status(s, rid, [orig, moved], "ready")
        assert {d["id"] for d in done} == {orig, moved}
        assert (await order_row(oid))["status"] == "ready"
        async with session_scope() as s:
            await repo.bulk_update_item_status(s, rid, [orig, moved], "served")
        assert (await order_row(oid))["status"] == "served"
        assert totals(await state(rid, mid=soup)) == {"served": 3}
        # Manual cancel on a pending remainder still works.
        oid2, (o2,) = await w.order(rid, [(soup, "Chicken Soup", 3, "pending")])
        await execute(rid, token(rid, soup, 1, START_PREPARING))
        async with session_scope() as s:
            c = await repo.cancel_item(s, o2, reason="test")
        assert c and c["status"] == "cancelled"
        assert totals([x for x in await state(rid, mid=soup) if x[0] == oid2]) == {"cancelled": 2, "preparing": 1}
    run(body())


# ── 16: realtime after commit (live Supabase relay) ────────────────────────

def test_realtime_ping_only_after_commit(w):
    from app.services import realtime_hub as rh
    if not rh.is_configured():
        pytest.skip("Supabase Realtime not configured")

    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        await w.order(rid, [(soup, "Chicken Soup", 2, "pending")])
        hub = rh.RealtimeHub()
        events = []
        sub = hub.subscribe(lambda table, rec: table in ("orders", "order_items")
                            and int(rec.get("restaurant_id") or -1) == rid)
        hub.start()
        try:
            for _ in range(100):
                if hub.live:
                    break
                await asyncio.sleep(0.1)
            assert hub.live, "realtime hub did not connect"
            await asyncio.sleep(1.0)
            while not sub.queue.empty():
                sub.queue.get_nowait()
            payload = vk.verify_token(token(rid, soup, 2, START_PREPARING), principal(rid))
            session = AsyncSessionLocal()
            try:
                await vk.execute_in_session(session, principal(rid), payload)
                await asyncio.sleep(1.5)
                got_before_commit = []
                while not sub.queue.empty():
                    ev = sub.queue.get_nowait()
                    if ev.get("kind") == "change":
                        got_before_commit.append(ev)
                t_commit = time.perf_counter()
                await session.commit()
            finally:
                await session.close()
            ev = await asyncio.wait_for(sub.queue.get(), timeout=10)
            while ev.get("kind") != "change":
                ev = await asyncio.wait_for(sub.queue.get(), timeout=10)
            lag = (time.perf_counter() - t_commit) * 1000
            TIMINGS.setdefault("realtime_ms", []).append(lag)
            assert got_before_commit == []
            assert ev["table"] in ("orders", "order_items")
            print(f"\nrealtime commit->ping {lag:.0f}ms")
        finally:
            hub.unsubscribe(sub)
            await hub.stop()
    run(body())


# ── Latency summary (runs a batch and prints p50/p95) ──────────────────────

def test_zz_latency_report(w):
    async def body():
        rid = await w.restaurant("a")
        soup = await w.dish(rid, "Chicken Soup", "Soup")
        for i in range(10):
            await w.order(rid, [(soup, "Chicken Soup", 3, "pending")], minutes_ago=30 - i)
        from sqlalchemy import event
        count = {"n": 0}

        def on_exec(*a, **k):
            count["n"] += 1
        event.listen(engine.sync_engine, "before_cursor_execute", on_exec)
        per = []
        try:
            for i in range(20):
                before = count["n"]
                await execute(rid, token(rid, soup, 1, START_PREPARING))
                per.append(count["n"] - before)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", on_exec)
        assert totals(await state(rid, mid=soup)) == {"pending": 10, "preparing": 20}
        print(f"\nSQL statements per voice command (one order, with split): min={min(per)} max={max(per)}")
        # Baseline: the existing manual single-item tap, same machine, same DB.
        ids = [r[3] for r in await state(rid, mid=soup) if r[1] == "preparing"][:8]
        for iid in ids:
            t0 = time.perf_counter()
            async with session_scope() as s:
                await repo.update_item_status(s, iid, "ready", restaurant_id=rid)
            TIMINGS.setdefault("manual_tap_ms", []).append((time.perf_counter() - t0) * 1000)

    run(body())

    def pct(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]
    print("\n--- voice KOT latency (this machine -> database) ---")
    for k, xs in TIMINGS.items():
        if xs:
            print(f"{k:16} n={len(xs):3} p50={statistics.median(xs):7.1f}ms p95={pct(xs, .95):7.1f}ms")


# ── Pure FIFO allocation ───────────────────────────────────────────────────

def test_allocate_fifo_pure():
    from datetime import datetime, timedelta
    t = datetime(2026, 1, 1)
    lines = [{"id": 3, "quantity": 2, "created_at": t + timedelta(minutes=10)},
             {"id": 1, "quantity": 2, "created_at": t},
             {"id": 2, "quantity": 3, "created_at": t + timedelta(minutes=5)}]
    whole, split = vk.allocate_fifo(lines, 4)
    assert whole == [1] and split[0]["id"] == 2 and split[1] == 2
    whole, split = vk.allocate_fifo(lines, 7)
    assert whole == [1, 2, 3] and split is None
    with pytest.raises(ValueError):
        vk.allocate_fifo(lines, 8)
