"""Phase 3 API tests: /kitchen/voice/interpret confirmation + /kitchen/voice/execute.

Uses the real FastAPI app in-process with require_staff overridden to a
principal of a throwaway restaurant (created and deleted per test).
"""
import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import text

from app.db import repository as repo
from app.db.database import engine, session_scope
from app.main import app
from app.routes.deps import require_staff

LOOP = asyncio.new_event_loop()
run = LOOP.run_until_complete


async def _setup():
    async with session_scope() as s:
        rid = (await s.execute(text("INSERT INTO restaurants (slug, name) VALUES (:s, 'Voice API test') RETURNING id"),
                               {"s": f"vt-api-{uuid.uuid4().hex[:8]}"})).scalar_one()
        soup = (await s.execute(text(
            "INSERT INTO menu_items (restaurant_id, name, category, department, price) "
            "VALUES (:r, 'Chicken Soup', 'Soup', 'Soup', 100) RETURNING id"), {"r": rid})).scalar_one()
        oid = (await s.execute(text(
            "INSERT INTO orders (restaurant_id, order_no, table_number) VALUES (:r, 'T1', '4') RETURNING id"),
            {"r": rid})).scalar_one()
        await s.execute(text(
            "INSERT INTO order_items (order_id, restaurant_id, menu_item_id, name, price, quantity, line_total, status) "
            "VALUES (:o, :r, :m, 'Chicken Soup', 100, 3, 300, 'preparing')"), {"o": oid, "r": rid, "m": soup})
        await repo._refresh_order_from_items(s, oid, rid)
    repo.invalidate_menu_cache(rid)
    return rid, soup, oid


async def _cleanup(rid):
    async with session_scope() as s:
        await s.execute(text("DELETE FROM audit_logs WHERE tenant_id = :r AND event_type LIKE 'VOICE_KOT_%'"), {"r": rid})
        await s.execute(text("DELETE FROM audit_logs WHERE tenant_id = :r AND event_type = 'ITEM_READY'"), {"r": rid})
        await s.execute(text("DELETE FROM restaurants WHERE id = :r"), {"r": rid})


@pytest.fixture
def api():
    rid, soup, oid = run(_setup())
    who = {"p": {"outletId": rid, "tenantId": rid, "userId": None, "role": "kitchen", "restaurantSlug": "x"}}
    app.dependency_overrides[require_staff] = lambda: who["p"]
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    yield {"rid": rid, "soup": soup, "oid": oid, "who": who, "c": client}
    app.dependency_overrides.pop(require_staff, None)
    run(client.aclose())
    run(_cleanup(rid))


async def quantities(rid):
    async with engine.connect() as c:
        rows = (await c.execute(text("SELECT status, sum(quantity) FROM order_items WHERE restaurant_id = :r GROUP BY 1"),
                                {"r": rid})).all()
    return {s: int(q) for s, q in rows}


def test_interpret_gives_confirmation_then_execute(api):
    async def body():
        c = api["c"]
        r = (await c.post("/kitchen/voice/interpret", json={"transcript": "2 Chicken Soup ready"})).json()
        assert r["command"]["status"] == "VALID"
        conf = r["confirmation"]
        assert conf["canConfirm"] and conf["fromStatus"] == "Preparing" and conf["toStatus"] == "Ready"
        assert conf["available"] == 3 and conf["token"] and conf["executionId"]
        assert await quantities(api["rid"]) == {"preparing": 3}           # interpreting changed nothing

        e = await c.post("/kitchen/voice/execute", json={"token": conf["token"]})
        assert e.status_code == 200, e.text
        res = e.json()["result"]
        assert res["executed"] and res["message"] == "2 Chicken Soup marked Ready" and not res["duplicate"]
        assert await quantities(api["rid"]) == {"preparing": 1, "ready": 2}

        again = (await c.post("/kitchen/voice/execute", json={"token": conf["token"]})).json()["result"]
        assert again["duplicate"] and again["executionId"] == res["executionId"]
        assert await quantities(api["rid"]) == {"preparing": 1, "ready": 2}

        chk = (await c.post("/kitchen/voice/execute", json={"token": conf["token"], "checkOnly": True})).json()["result"]
        assert chk["executed"] and chk["duplicate"]
    run(body())


def test_insufficient_shown_before_confirm(api):
    async def body():
        r = (await api["c"].post("/kitchen/voice/interpret", json={"transcript": "5 Chicken Soup ready"})).json()
        conf = r["confirmation"]
        assert not conf["canConfirm"] and "token" not in conf
        assert conf["message"] == "Only 3 Chicken Soup are currently preparing."
    run(body())


def test_invalid_commands_get_no_confirmation(api):
    async def body():
        for t in ("Chicken Soup ready", "2 chicken soup cancel", "2 pizza ready"):
            r = (await api["c"].post("/kitchen/voice/interpret", json={"transcript": t})).json()
            assert r["command"]["status"] != "VALID" and r["confirmation"] is None, t
    run(body())


def test_execute_errors_are_structured(api):
    async def body():
        c = api["c"]
        r = await c.post("/kitchen/voice/execute", json={"token": "not-a-real-token"})
        assert r.status_code == 400 and r.json() == {"success": False, "error": {
            "code": "invalid_command", "message": "This command can't be used. Please say it again."}}
        r = await c.post("/kitchen/voice/execute", json={})
        assert r.status_code == 422
        # A token for 2 ready, then the state changes before Confirm.
        conf = (await c.post("/kitchen/voice/interpret", json={"transcript": "3 Chicken Soup ready"})).json()["confirmation"]
        conf2 = (await c.post("/kitchen/voice/interpret", json={"transcript": "2 Chicken Soup ready"})).json()["confirmation"]
        assert (await c.post("/kitchen/voice/execute", json={"token": conf2["token"]})).status_code == 200
        r = await c.post("/kitchen/voice/execute", json={"token": conf["token"]})
        assert r.status_code == 409
        assert r.json()["error"] == {"code": "insufficient_quantity",
                                     "message": "Only 1 Chicken Soup is currently preparing."}
        assert "Traceback" not in r.text and "SELECT" not in r.text
        assert await quantities(api["rid"]) == {"preparing": 1, "ready": 2}
    run(body())


def test_role_and_tenant_enforced(api):
    async def body():
        c = api["c"]
        conf = (await c.post("/kitchen/voice/interpret", json={"transcript": "1 Chicken Soup ready"})).json()["confirmation"]
        api["who"]["p"] = dict(api["who"]["p"], role="waiter")
        r = await c.post("/kitchen/voice/execute", json={"token": conf["token"]})
        assert r.status_code == 403
        api["who"]["p"] = dict(api["who"]["p"], role="kitchen", outletId=1, tenantId=1)   # another restaurant
        r = await c.post("/kitchen/voice/execute", json={"token": conf["token"]})
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
        assert await quantities(api["rid"]) == {"preparing": 3}
    run(body())


def test_department_context_from_request_is_checked(api):
    async def body():
        c = api["c"]
        r = (await c.post("/kitchen/voice/interpret",
                          json={"transcript": "1 Chicken Soup ready", "department": "Tandoor"})).json()
        assert r["command"]["status"] != "VALID" and r["confirmation"] is None
        r = (await c.post("/kitchen/voice/interpret",
                          json={"transcript": "1 Chicken Soup ready", "department": "Soup"})).json()
        assert r["confirmation"]["canConfirm"]
    run(body())


def test_manual_endpoints_still_work_after_voice(api):
    async def body():
        c = api["c"]
        conf = (await c.post("/kitchen/voice/interpret", json={"transcript": "2 Chicken Soup ready"})).json()["confirmation"]
        res = (await c.post("/kitchen/voice/execute", json={"token": conf["token"]})).json()["result"]
        async with engine.connect() as conn:
            ids = [r[0] for r in await conn.execute(text("SELECT id FROM order_items WHERE order_id = :o ORDER BY id"),
                                                    {"o": api["oid"]})]
        # Existing manual endpoints on both halves of the split line.
        r = await c.patch(f"/order/{api['oid']}/items/{ids[0]}", json={"status": "ready"})
        assert r.status_code == 200 and r.json()["status"] == "ready"
        r = await c.post("/kitchen/items/status", json={"item_ids": ids, "status": "served"})
        assert r.status_code == 200 and len(r.json()["updated"]) == 2
        assert await quantities(api["rid"]) == {"served": 3}
        async with engine.connect() as conn:
            st = (await conn.execute(text("SELECT status FROM orders WHERE id = :o"), {"o": api["oid"]})).scalar_one()
        assert st == "served"
    run(body())
