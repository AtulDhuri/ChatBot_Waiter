"""Extreme tests against a server running on the sandbox copy (port 8010).

  python stress/sandbox.py run -m uvicorn app.main:app --port 8010
  python stress/sandbox.py run stress/stress.py [section ...]
"""
import asyncio
import collections
import random
import sys
import time
import uuid
from pathlib import Path

import asyncpg
import httpx
from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import settings  # noqa: E402
from app.services.auth import issue_token  # noqa: E402

BASE = "http://127.0.0.1:8010"
URL = make_url(settings.database_url)
assert URL.port == 5499 and URL.database == "dineos_test", "Run through stress/sandbox.py"
PASSWORD = "Stress-Test-Pass-1"
RUN = uuid.uuid4().hex[:6]
SERVER_ERRORS = collections.Counter()
SETTLE = True
GSTIN = "27AAPFU0939F1ZV"
db: asyncpg.Pool
http: httpx.AsyncClient


def report(ok, name, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" :: {detail}" if detail else ""), flush=True)


async def call(method, path, token=None, headers=None, **kw):
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    try:
        r = await http.request(method, path, headers=h, **kw)
    except Exception as exc:
        SERVER_ERRORS[f"{method} {path} -> {type(exc).__name__}"] += 1
        return httpx.Response(599, text=type(exc).__name__)
    # The server replies before it commits (see probe_commit.py). Give the commit
    # time to land so that bug does not distort the other scenarios.
    if SETTLE and method != "GET":
        await asyncio.sleep(0.15)
    if r.status_code >= 500:
        SERVER_ERRORS[f"{method} {path.split('?')[0]} -> {r.status_code}"] += 1
    return r


def codes(rs):
    return dict(collections.Counter(r.status_code for r in rs))


class Tenant:
    def __init__(self, key, invoicing):
        self.slug = f"stress-{key}-{RUN}"
        self.invoicing = invoicing
        self.tables = [str(i) for i in range(1, 201)]
        self._next = 0

    def table(self):
        self._next += 1
        return self.tables[(self._next - 1) % len(self.tables)]

    async def setup(self):
        r = await call("POST", "/auth/register", json={
            "email": f"{self.slug}@example.test", "password": PASSWORD,
            "restaurant": self.slug, "name": self.slug})
        assert r.status_code == 200, r.text
        self.admin = r.cookies["dineos_access"]
        http.cookies.clear()
        menu = [{"category": "Mains" if i % 3 else "Beverages", "name": f"Dish {i}",
                 "price": 50 + i * 7} for i in range(1, 41)]
        r = await call("POST", "/crawl/json", self.admin, json={
            "restaurant": self.slug, "menu": menu, "payment_mode": "postpaid",
            "tables": [{"table_number": t, "zone": "AC"} for t in self.tables]})
        assert r.status_code == 200, r.text
        self.rid = await db.fetchval("SELECT id FROM restaurants WHERE slug=$1", self.slug)
        await db.execute(
            "INSERT INTO tenant_modules (tenant_id, module_code, enabled) SELECT $1, code, true FROM module_catalog "
            "ON CONFLICT (tenant_id, module_code) DO UPDATE SET enabled=true", self.rid)
        self.menu = await db.fetch("SELECT id,name,price FROM menu_items WHERE restaurant_id=$1 ORDER BY id", self.rid)
        if self.invoicing:
            r = await call("PUT", "/invoicing/config", self.admin, json={
                "registration": "regular", "legal_name": "Stress Foods Pvt Ltd",
                "address": "12 MG Road, Pune 411001", "gstin": GSTIN,
                "classes": {
                    "food": {"treatment": "taxable", "rate": "5", "hsn_sac": "996331"},
                    "beverage": {"treatment": "taxable", "rate": "18", "hsn_sac": "996331"},
                    "alcohol": {"treatment": "non_gst", "rate": "10", "hsn_sac": ""}}})
            assert r.status_code == 200, r.text
        for role in ("waiter", "kitchen"):
            name = f"{role}-{self.slug}"
            r = await call("POST", "/staff", self.admin, json={
                "name": name, "username": name, "email": f"{name}@example.test",
                "password": PASSWORD, "role": role, "sections": ["AC"] if role == "waiter" else []})
            assert r.status_code == 200, r.text
            r = await call("POST", f"/auth/{role}-login", json={"username": name, "password": PASSWORD})
            assert r.status_code == 200, r.text
            setattr(self, role, next(iter(r.cookies.values())))
            http.cookies.clear()
        return self

    async def guest(self, table=None):
        headers = {"X-Device-Id": uuid.uuid4().hex, "User-Agent": "stress-guest"}
        table = table or self.table()
        r = await call("POST", "/session", headers=headers, json={
            "restaurant": self.slug, "table_number": table})
        assert r.status_code == 200, r.text
        return {"token": r.json()["session_id"], "headers": headers, "table": table}

    async def order(self, guest, qty=1, item=0):
        return await call("POST", "/order", headers=guest["headers"], json={
            "session_id": guest["token"], "payment_status": "unpaid",
            "cart": [{"name": self.menu[item]["name"], "quantity": qty}]})

    async def waiter_order(self, table, n=1):
        return await call("POST", "/waiter/orders", self.waiter, json={
            "table_key": f"D{table}",
            "items": [{"menu_item_id": self.menu[i]["id"], "quantity": 1} for i in range(n)]})

    async def serve(self, order_ids):
        await db.execute("UPDATE order_items SET status='served' WHERE order_id=ANY($1) AND status<>'cancelled'", order_ids)
        await db.execute("UPDATE orders SET status='served' WHERE id=ANY($1)", order_ids)


# ---- Concurrency and money ---------------------------------------------------

async def concurrency(a, b):
    for n in (10, 50, 150):
        guests = [await b.guest() for _ in range(n)]
        rs = await asyncio.gather(*(b.order(g) for g in guests))
        nos = [r.json()["order_no"] for r in rs if r.status_code == 200]
        report(len(nos) == len(set(nos)), f"order numbers unique, {n} simultaneous orders",
               f"{len(nos)} placed, {len(set(nos))} distinct numbers, statuses {codes(rs)}")

    g = await b.guest()
    await call("POST", "/order", headers=g["headers"], json={"session_id": "x"})
    await db.execute("UPDATE sessions SET cart=$2::jsonb WHERE table_number=$1 AND restaurant_id=$3",
                     g["table"], '[{"name":"Dish 1","quantity":1}]', b.rid)
    rs = await asyncio.gather(*(call("POST", "/order", headers=g["headers"], json={
        "session_id": g["token"], "payment_status": "unpaid"}) for _ in range(5)))
    made = sum(r.status_code == 200 for r in rs)
    report(made == 1, "5 simultaneous taps on Place Order create one order", f"{made} orders created")

    for t in (a, b):
        label = "invoicing on" if t.invoicing else "invoicing off"
        table = "200"  # untouched by earlier scenarios
        r = await t.waiter_order(table, 3)
        assert r.status_code == 200, r.text
        oid = r.json()["order_id"]
        await t.serve([x["id"] for x in await db.fetch(
            "SELECT id FROM orders WHERE restaurant_id=$1 AND table_number=$2 AND closed_at IS NULL", t.rid, table)])
        rs = await asyncio.gather(*(call("POST", f"/waiter/tables/D{table}/paid", t.waiter,
                                         json={"payment_method": "cash"}) for _ in range(10)))
        ok = [r for r in rs if r.status_code == 200]
        logged = await db.fetchval(
            "SELECT count(*) FROM audit_logs WHERE event_type='WAITER_PAYMENT' AND tenant_id=$1 "
            "AND detail->'orders' @> to_jsonb($2::int)", t.rid, oid)
        report(len(ok) == 1 and logged == 1, f"10 simultaneous 'Paid' taps ({label}) collect once",
               f"{len(ok)} successes, {logged} payment log entries, reported totals "
               f"{[r.json()['total'] for r in ok][:10]} statuses {codes(rs)} "
               f"{'' if ok else rs[0].text[:200]}")

    # New order lands while staff settle the session.
    for t in (a, b):
        label = "invoicing on" if t.invoicing else "invoicing off"
        bad, uncollected, trials = 0, 0.0, 40
        for _ in range(trials):
            g = await t.guest()
            first = await t.order(g)
            await t.serve([first.json()["id"]])

            async def late():
                await asyncio.sleep(random.uniform(0, 0.04))
                return await t.order(g, qty=5, item=20)

            settle, second = await asyncio.gather(
                call("POST", "/postpaid/settle", t.admin,
                     json={"restaurant": t.slug, "session_id": g["token"]}), late())
            if second.status_code != 200 or settle.status_code != 200:
                continue
            row = await db.fetchrow(
                "SELECT payment_status,total,EXISTS(SELECT 1 FROM invoice_orders io WHERE io.order_id=o.id) AS inv "
                "FROM orders o WHERE id=$1", second.json()["id"])
            counted = settle.json()["orders_marked_paid"] == 2
            if row["payment_status"] == "verified" and (not row["inv"] if t.invoicing else not counted):
                bad += 1
                uncollected += float(row["total"])
        report(bad == 0, f"order placed during settlement is not marked paid for free ({label})",
               f"{bad}/{trials} trials marked an unbilled order PAID, value {uncollected:.2f}")

    # Waiter adds food while the same table is being paid.
    lost, trials = 0, 30
    for _ in range(trials):
        table = a.table()
        first = (await a.waiter_order(table)).json()["order_id"]
        await a.serve([first])

        async def late():
            await asyncio.sleep(random.uniform(0, 0.03))
            return await a.waiter_order(table)

        pay, second = await asyncio.gather(
            call("POST", f"/waiter/tables/D{table}/paid", a.waiter, json={"payment_method": "upi"}), late())
        if second.status_code == 200:
            lost += await db.fetchval(
                "SELECT count(*) FROM orders o JOIN waiter_table_states w ON w.restaurant_id=o.restaurant_id "
                "AND w.table_key='D'||o.table_number WHERE o.id=$1 AND w.state='clean' "
                "AND o.payment_status<>'verified' AND o.closed_at IS NULL", second.json()["order_id"])
    report(lost == 0, "table is not marked 'clean' while a new unpaid order is open on it",
           f"{lost}/{trials} trials")

    # Same race through the manager's settle button.
    bad, trials = 0, 30
    for _ in range(trials):
        g = await a.guest()
        await a.serve([(await a.order(g)).json()["id"]])
        sid = await db.fetchval("SELECT id FROM sessions WHERE restaurant_id=$1 AND table_number=$2 "
                                "ORDER BY created_at DESC LIMIT 1", a.rid, g["table"])

        async def late2():
            await asyncio.sleep(random.uniform(0, 0.04))
            return await a.order(g, qty=5, item=20)

        _, second = await asyncio.gather(
            call("POST", "/manager/session/settle", a.admin, json={"restaurant": a.slug, "session_id": sid}), late2())
        if second.status_code == 200:
            bad += await db.fetchval(
                "SELECT count(*) FROM orders o WHERE id=$1 AND payment_status='verified' AND NOT EXISTS "
                "(SELECT 1 FROM invoice_orders io WHERE io.order_id=o.id)", second.json()["id"])
    report(bad == 0, "same race via manager 'settle session'", f"{bad}/{trials} unbilled orders marked PAID")


async def invoicing_load(a):
    ids = []
    for _ in range(100):
        r = await a.waiter_order(a.table(), 2)
        ids.append(r.json()["order_id"])
    await a.serve(ids)
    t0 = time.perf_counter()
    rs = await asyncio.gather(*(call("POST", "/invoicing/invoices", a.admin, json={
        "order_ids": [i], "idempotency_key": uuid.uuid4().hex}) for i in ids))
    numbers = await db.fetch("SELECT invoice_number FROM invoices WHERE restaurant_id=$1 ORDER BY id", a.rid)
    seq = sorted(int(''.join(c for c in n[0].split('/')[-1].split('-')[-1] if c.isdigit())) for n in numbers)
    gapless = seq == list(range(seq[0], seq[0] + len(seq)))
    report(gapless and codes(rs) == {201: 100}, "100 simultaneous invoices get gapless unique numbers",
           f"statuses {codes(rs)}, {len(seq)} numbers, gapless={gapless}, {time.perf_counter()-t0:.1f}s")

    inv = next(r.json() for r in rs if r.status_code == 201)
    iid, total = inv["id"], float(inv["total_amount"])
    rs = await asyncio.gather(*(call("POST", f"/invoicing/invoices/{iid}/payments", a.admin, json={
        "amount": str(inv["total_amount"]), "mode": "cash", "idempotency_key": uuid.uuid4().hex}) for _ in range(30)))
    paid = float(await db.fetchval("SELECT coalesce(sum(amount),0) FROM invoice_payments WHERE invoice_id=$1 AND kind='payment'", iid))
    report(abs(paid - total) < 0.01, "30 simultaneous payments cannot overpay", f"total {total}, collected {paid}, {codes(rs)}")
    rs = await asyncio.gather(*(call("POST", f"/invoicing/invoices/{iid}/refunds", a.admin, json={
        "amount": str(inv["total_amount"]), "mode": "cash", "reason": "stress test",
        "idempotency_key": uuid.uuid4().hex}) for _ in range(30)))
    refunded = float(await db.fetchval("SELECT coalesce(sum(amount),0) FROM invoice_payments WHERE invoice_id=$1 AND kind='refund'", iid))
    report(refunded <= total + 0.01, "30 simultaneous refunds cannot over-refund", f"refunded {refunded} of {total}, {codes(rs)}")

    mismatch = await db.fetchval(
        "SELECT count(*) FROM invoices i WHERE restaurant_id=$1 AND abs(total_amount - "
        "(SELECT sum(total_amount) FROM invoice_items WHERE invoice_id=i.id) - rounding_amount) > 0.01", a.rid)
    report(mismatch == 0, "invoice totals equal the sum of their lines", f"{mismatch} mismatches")


async def kitchen(a):
    ids = []
    for _ in range(20):
        ids.append((await a.waiter_order(a.table(), 6)).json()["order_id"])
    items = await db.fetch("SELECT id,order_id FROM order_items WHERE order_id=ANY($1)", ids)
    states = ["accepted", "preparing", "ready", "served", "cancelled", "pending"]

    async def hit():
        i = random.choice(items)
        kind = random.random()
        if kind < 0.7:
            return await call("PATCH", f"/order/{i['order_id']}/items/{i['id']}", a.kitchen,
                              json={"status": random.choice(states)})
        if kind < 0.85:
            return await call("POST", f"/order/{i['order_id']}/items/{i['id']}/cancel", a.kitchen, json={})
        if kind < 0.95:
            return await call("POST", "/kitchen/items/status", a.kitchen,
                              json={"item_ids": [x["id"] for x in random.sample(items, 15)], "status": "preparing"})
        return await call("POST", f"/order/{i['order_id']}/cancel", a.kitchen)

    gate = asyncio.Semaphore(100)

    async def limited():
        async with gate:
            return await hit()

    rs = await asyncio.gather(*(limited() for _ in range(1500)))
    report(not any(r.status_code >= 500 for r in rs), "1500 random concurrent kitchen actions: no server errors", str(codes(rs)))
    from app.db import repository as repo
    rows = await db.fetch(
        "SELECT o.id,o.status,array_agg(i.status) s FROM orders o JOIN order_items i ON i.order_id=o.id "
        "WHERE o.id=ANY($1) GROUP BY o.id", ids)
    wrong = [(r["id"], r["status"], repo._compute_order_status(r["s"])) for r in rows
             if r["status"] != repo._compute_order_status(r["s"])]
    report(not wrong, "order status matches its items afterwards", str(wrong[:5]))
    revived = await db.fetchval(
        "SELECT count(*) FROM item_status_history WHERE order_id=ANY($1) AND from_status='cancelled' AND to_status<>'cancelled'", ids)
    report(revived == 0, "cancelled items are never revived", f"{revived} revivals")


async def rooms(a):
    async def booking(orders=1):
        no = f"B-{uuid.uuid4().hex[:8]}"
        r = await call("POST", "/rooms/bookings", a.admin, json={"booking_no": no, "guest_name": "Guest", "rooms": ["101"]})
        assert r.status_code == 201, r.text
        for _ in range(orders):
            r = await add(no)
            assert r.status_code == 201, r.text
        return no, await db.fetchval("SELECT id FROM room_bookings WHERE booking_no=$1", no)

    async def add(no):
        return await call("POST", f"/rooms/bookings/{no}/orders", a.admin,
                          json={"room_number": "101", "items": [{"menu_item_id": a.menu[0]["id"]}]})

    async def jitter(coro):
        await asyncio.sleep(random.uniform(0, 0.03))
        return await coro

    no, bid = await booking(3)
    rs = await asyncio.gather(*(call("POST", f"/rooms/bookings/{no}/paid", a.admin,
                                     json={"payment_method": "cash"}) for _ in range(10)))
    n = await db.fetchval("SELECT count(DISTINCT io.invoice_id) FROM invoice_orders io JOIN orders o ON o.id=io.order_id WHERE o.booking_id=$1", bid)
    report(n == 1 and not any(r.status_code >= 500 for r in rs), "10 simultaneous room payments make one invoice",
           f"{n} invoices, {codes(rs)}")

    leaked, trials = 0, 30
    for _ in range(trials):
        no, bid = await booking(1)
        await call("POST", f"/rooms/bookings/{no}/paid", a.admin, json={"payment_method": "cash"})
        await asyncio.gather(jitter(call("POST", f"/rooms/bookings/{no}/close", a.admin, json={})), jitter(add(no)))
        leaked += bool(await db.fetchval(
            "SELECT 1 FROM room_bookings b JOIN orders o ON o.booking_id=b.id WHERE b.id=$1 "
            "AND b.status='CLOSED' AND o.payment_status<>'verified' AND o.status<>'cancelled'", bid))
    report(leaked == 0, "a booking cannot close while food is being added", f"{leaked}/{trials} closed with unpaid food")

    free, trials = 0, 30
    for _ in range(trials):
        no, bid = await booking(1)
        await asyncio.gather(call("POST", f"/rooms/bookings/{no}/paid", a.admin, json={"payment_method": "cash"}), jitter(add(no)))
        free += bool(await db.fetchval(
            "SELECT 1 FROM orders o WHERE booking_id=$1 AND payment_status='verified' "
            "AND NOT EXISTS(SELECT 1 FROM invoice_orders io WHERE io.order_id=o.id)", bid))
    report(free == 0, "room order added during payment is not marked paid unbilled", f"{free}/{trials} trials")


# ---- Security ----------------------------------------------------------------

async def security(a, b):
    order = (await a.waiter_order(a.table())).json()
    oid = order["order_id"]
    item = await db.fetchval("SELECT id FROM order_items WHERE order_id=$1", oid)
    await a.serve([oid])
    inv = (await call("POST", "/invoicing/invoices", a.admin,
                      json={"order_ids": [oid], "idempotency_key": uuid.uuid4().hex})).json()
    uid = await db.fetchval("SELECT id FROM users WHERE outlet_id=$1 AND role='waiter'", a.rid)
    no = f"ISO-{RUN}"
    await call("POST", "/rooms/bookings", a.admin, json={"booking_no": no, "guest_name": "Secret Guest", "rooms": ["1"]})
    probes = [
        ("GET", f"/order/{oid}", None), ("GET", f"/order/{oid}/items", None),
        ("GET", f"/order/{oid}/items/{item}/history", None), ("GET", f"/manager/orders/{oid}", None),
        ("PATCH", f"/manager/orders/{oid}/payment", {"payment_status": "unpaid"}),
        ("POST", f"/order/{oid}/cancel", None), ("PATCH", f"/order/{oid}/items/{item}", {"status": "cancelled"}),
        ("POST", f"/waiter/items/{item}/served", None), ("GET", f"/invoicing/invoices/{inv.get('id')}", None),
        ("GET", f"/invoicing/receipt?order_ids={oid}", None), ("POST", "/invoicing/draft", {"order_ids": [oid]}),
        ("GET", f"/manager/orders?restaurant={a.slug}", None), ("GET", f"/reports?restaurant={a.slug}", None),
        ("GET", f"/orders?restaurant={a.slug}", None), ("GET", f"/manager/setup-data?restaurant={a.slug}", None),
        ("PATCH", f"/manager/menu/{a.menu[0]['id']}", {"available": False}),
        ("PATCH", f"/staff/{uid}/status", {"status": "DISABLED"}),
        ("POST", f"/staff/{uid}/reset-password", {"password": PASSWORD}),
        ("GET", f"/rooms/bookings/{no}", None),
        ("POST", "/close-table", {"restaurant": a.slug, "table_number": "1"}),
        ("GET", f"/manager/security?restaurant={a.slug}", None),
        ("GET", f"/departments?restaurant={a.slug}", None),
    ]
    leaks = []
    for method, path, body in probes:
        r = await call(method, path, b.admin, json=body)
        if r.status_code < 300:
            leaks.append(f"{method} {path.replace(a.slug, '<other>')} {r.status_code}")
    report(not leaks, f"tenant isolation: {len(probes)} cross-tenant probes", "; ".join(leaks))

    anon = []
    for method, path, body in probes:
        r = await call(method, path, json=body)
        if r.status_code < 300:
            anon.append(f"{method} {path.replace(a.slug, '<slug>')}")
    report(not anon, f"no anonymous access to {len(probes)} staff routes", "; ".join(anon))

    for role, token in (("waiter", a.waiter), ("kitchen", a.kitchen)):
        open_ = []
        for method, path, body in [
            ("GET", f"/manager/orders?restaurant={a.slug}", None), ("GET", f"/reports?restaurant={a.slug}", None),
            ("GET", "/invoicing/invoices", None), ("GET", "/invoicing/config", None), ("GET", "/staff", None),
            ("POST", "/departments", {"restaurant": a.slug, "name": "X"}),
            ("GET", "/subscription/status", None), ("POST", "/rooms/bookings", {"booking_no": role, "guest_name": "x"}),
        ]:
            r = await call(method, path, token, json=body)
            if r.status_code < 300:
                open_.append(f"{method} {path.split('?')[0]}")
        report(not open_, f"{role} cannot reach manager functions", ", ".join(open_))

    uid_admin = await db.fetchval("SELECT id FROM users WHERE outlet_id=$1 AND role='admin'", a.rid)
    forged = issue_token(user_id=uid_admin, tenant_id=a.rid, outlet_id=a.rid, role="admin", subscription_status="ACTIVE")
    r = await call("GET", f"/manager/orders?restaurant={a.slug}", forged)
    default = settings.auth_jwt_secret == "change-me-auth-in-production"
    report(not (default and r.status_code == 200), "admin login cannot be forged using the secret in the source code",
           f"default secret in use={default}, forged token got {r.status_code}")

    g = await a.guest()
    r = await call("GET", f"/session/{g['token']}", headers={"X-Device-Id": "other", "User-Agent": "other"})
    report(r.status_code == 403, "stolen customer session rejected on another device", str(r.status_code))
    r = await call("POST", "/order", headers=g["headers"], json={
        "session_id": g["token"], "payment_status": "verified",
        "cart": [{"name": "Dish 1", "price": 0.01, "quantity": 1}]})
    j = r.json()
    report(r.status_code == 200 and j["total"] > 50 and j["payment_status"] != "verified",
           "customer cannot set price or mark own order verified", f"{r.status_code} total={j.get('total')} {j.get('payment_status')}")

    rs = []
    for i in range(12):
        rs.append(await call("POST", "/auth/login", json={"email": f"{a.slug}@example.test", "password": f"wrong-{i}"}))
    report(429 in codes(rs), "password guessing is throttled", str(codes(rs)))


async def fuzz(a):
    g = await a.guest()
    sid, h, big = g["token"], g["headers"], 2**63 + 5
    dish = {"name": "Dish 1", "quantity": 1}
    cases = [
        ("huge order id", "GET", f"/order/{big}", a.admin, None),
        ("int32 overflow order id", "GET", "/order/3000000000", a.admin, None),
        ("int32 overflow invoice id", "GET", "/invoicing/invoices/3000000000", a.admin, None),
        ("int32 overflow menu id", "POST", "/waiter/orders", a.waiter, {"table_key": "D1", "items": [{"menu_item_id": big}]}),
        ("int32 overflow draft id", "POST", "/invoicing/draft", a.admin, {"order_ids": [big]}),
        ("int32 overflow bulk item", "POST", "/kitchen/items/status", a.kitchen, {"item_ids": [big], "status": "ready"}),
        ("NUL byte in table", "POST", "/session", None, {"restaurant": a.slug, "table_number": "1\u0000"}),
        ("NUL byte in slug", "GET", "/menu?restaurant=%00", None, None),
        ("NUL byte in login", "POST", "/auth/login", None, {"email": "a\u0000@b.c", "password": "x"}),
        ("NUL byte in invoice search", "GET", "/invoicing/invoices?q=%00", a.admin, None),
        ("impossible room pay date", "POST", "/rooms/bookings/none/paid", a.admin, {"payment_method": "cash", "date": "2026-13-45"}),
        ("bad report date", "GET", f"/reports?restaurant={a.slug}&date_from=banana", a.admin, None),
        ("bad manager date", "GET", f"/manager/orders?restaurant={a.slug}&date_from=2026-99-99", a.admin, None),
        ("bad csv date", "GET", f"/manager/orders.csv?restaurant={a.slug}&date_to=x", a.admin, None),
        ("SQL text in search", "GET", "/invoicing/invoices?q=' OR 1=1--", a.admin, None),
        ("SQL text in table", "POST", "/session", None, {"restaurant": a.slug, "table_number": "1'; DROP TABLE orders;--"}),
        ("negative quantity", "POST", "/order", None, {"session_id": sid, "cart": [{**dish, "quantity": -5}]}),
        ("huge quantity", "POST", "/order", None, {"session_id": sid, "cart": [{**dish, "quantity": 10**12}]}),
        ("5000-line cart", "POST", "/order", None, {"session_id": sid, "cart": [dish] * 5000}),
        ("NUL byte in note", "POST", "/order", None, {"session_id": sid, "cart": [{**dish, "instructions": "a\u0000b"}]}),
        ("price overflow", "POST", "/manager/menu", a.admin, {"name": "Z", "category": "c", "department": "d", "price": 1e30}),
        ("duplicate department rooms", "POST", "/rooms/bookings", a.admin, {"booking_no": "x/y", "guest_name": " ", "rooms": ["r"] * 2000}),
        ("unknown mode on /pay", "GET", "/pay/mode?restaurant=%00", None, None),
    ]
    failed = []
    for name, method, path, token, body in cases:
        r = await call(method, path, token, headers=h, json=body)
        if r.status_code >= 500:
            failed.append(f"{name} -> {r.status_code}")
    report(not failed, f"{len(cases)} hostile inputs return clean errors", "; ".join(failed))
    for payload in (b"{not json", b"[" * 100000, b"x" * 5_000_000):
        r = await call("POST", "/order", content=payload, headers={"content-type": "application/json"})
        report(r.status_code < 500, f"malformed {len(payload)}-byte body rejected", str(r.status_code))
    booked = await db.fetchval("SELECT count(*) FROM orders WHERE session_id IN (SELECT id FROM sessions WHERE restaurant_id=$1 AND table_number=$2)", a.rid, g["table"])
    print(f"       (orders created by hostile cart inputs: {booked})")


# ---- Load --------------------------------------------------------------------

async def hammer(label, make, concurrency_, total):
    lat, status = [], collections.Counter()
    sem = asyncio.Semaphore(concurrency_)

    async def one():
        async with sem:
            t0 = time.perf_counter()
            r = await make()
            lat.append((time.perf_counter() - t0) * 1000)
            status[r.status_code] += 1

    t0 = time.perf_counter()
    await asyncio.gather(*(one() for _ in range(total)))
    wall = time.perf_counter() - t0
    lat.sort()
    print(f"  {label:<34} c={concurrency_:<4} n={total:<5} {total/wall:7.0f} req/s  "
          f"p50={lat[len(lat)//2]:7.0f}ms p95={lat[int(len(lat)*.95)]:7.0f}ms "
          f"max={lat[-1]:7.0f}ms  {dict(status)}", flush=True)


async def load(b):
    global SETTLE
    SETTLE = False
    for c in (10, 100, 300):
        await hammer("GET /menu", lambda: call("GET", f"/menu?restaurant={b.slug}"), c, 1500)
    guests = [await b.guest() for _ in range(200)]
    for c in (10, 50, 200):
        await hammer("POST /order", lambda: b.order(random.choice(guests)), c, 600)
    for c in (1, 10, 40):
        await hammer("GET /waiter/bootstrap", lambda: call("GET", "/waiter/bootstrap", b.waiter), c, 120)
        await hammer("GET /orders (kitchen)", lambda: call("GET", "/orders", b.kitchen), c, 120)
        await hammer("GET /manager/orders", lambda: call("GET", f"/manager/orders?restaurant={b.slug}", b.admin), c, 120)

    print("  rooms list as bookings accumulate:")
    have = 0
    for want in (10, 100, 300):
        for i in range(have, want):
            await call("POST", "/rooms/bookings", b.admin, json={"booking_no": f"L{i}", "guest_name": "g", "rooms": ["1"]})
        have = want
        await hammer(f"GET /rooms/bootstrap ({want} bookings)", lambda: call("GET", "/rooms/bootstrap", b.admin), 5, 20)

    print("  existing outlets from your data (copy), read endpoints:")
    for row in await db.fetch(
            "SELECT DISTINCT ON (u.outlet_id) u.id,u.outlet_id,r.slug FROM users u JOIN restaurants r ON r.id=u.outlet_id "
            "WHERE u.role='admin' AND u.active AND r.slug NOT LIKE 'stress-%' AND r.slug NOT LIKE 'vt-%' "
            "AND r.slug NOT LIKE 'inv-%' ORDER BY u.outlet_id,u.id"):
        token = issue_token(user_id=row["id"], tenant_id=row["outlet_id"], outlet_id=row["outlet_id"],
                            role="admin", subscription_status="ACTIVE", restaurant_slug=row["slug"])
        for path in ("/waiter/bootstrap", f"/manager/orders?restaurant={row['slug']}",
                     f"/reports?restaurant={row['slug']}", "/rooms/bootstrap", "/invoicing/invoices"):
            await hammer(f"outlet {row['outlet_id']} {path.split('?')[0]}", lambda: call("GET", path, token), 10, 50)


async def limits(a):
    dish = {"name": "Dish 1", "quantity": 1}
    for label, cart in (("one line, quantity 5000", [{**dish, "quantity": 5000}]),
                        ("5000 lines of quantity 1", [dish] * 5000),
                        ("quantity -5", [{**dish, "quantity": -5}])):
        g = await a.guest()
        r = await a_post_order(g, cart)
        j = r.json() if r.status_code == 200 else {}
        report(r.status_code != 200, f"cart limit: {label} rejected",
               f"{r.status_code} total={j.get('total')} item rows={len(j.get('order_items', []))}")


async def a_post_order(g, cart):
    return await call("POST", "/order", headers=g["headers"],
                      json={"session_id": g["token"], "payment_status": "unpaid", "cart": cart})


async def roomload(b):
    global SETTLE
    have = 0
    for want in (10, 100, 300):
        SETTLE = True
        for i in range(have, want):
            no = f"L{i}-{RUN}"
            r = await call("POST", "/rooms/bookings", b.admin, json={"booking_no": no, "guest_name": "g", "rooms": ["1"]})
            assert r.status_code == 201, r.text
        have, SETTLE = want, False
        await hammer(f"GET /rooms/bootstrap ({want} bookings)", lambda: call("GET", "/rooms/bootstrap", b.admin), 5, 20)


async def main():
    global db, http
    db = await asyncpg.create_pool(host=URL.host, port=URL.port, user=URL.username,
                                   password=URL.password, database=URL.database, min_size=1, max_size=5)
    http = httpx.AsyncClient(base_url=BASE, timeout=60,
                             limits=httpx.Limits(max_connections=400, max_keepalive_connections=100))
    a = await Tenant("inv", True).setup()
    b = await Tenant("plain", False).setup()
    sections = {
        "concurrency": lambda: concurrency(a, b), "invoicing": lambda: invoicing_load(a),
        "kitchen": lambda: kitchen(a), "rooms": lambda: rooms(a), "fuzz": lambda: fuzz(a),
        "security": lambda: security(a, b), "load": lambda: load(b),
    }
    sections["limits"] = lambda: limits(a)
    sections["roomload"] = lambda: roomload(b)
    await asyncio.sleep(16)  # module entitlements are cached for 15 s
    for name in sys.argv[1:] or sections:
        print(f"\n=== {name} ===", flush=True)
        try:
            await sections[name]()
        except Exception as exc:
            import traceback
            print(f"[ERROR] section {name} aborted: {exc!r}")
            traceback.print_exc()
    print("\n5xx / transport errors by route:", dict(SERVER_ERRORS) or "none")
    await http.aclose()
    await db.close()


asyncio.run(main())
