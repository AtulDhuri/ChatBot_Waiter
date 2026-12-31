"""Invoicing, payments and CA reports against a real PostgreSQL.

Issued invoices can never be deleted, so these only run on a ``*_test``
database:  python -m scripts.testdb pytest tests -q
"""
import asyncio
import csv
import io
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from openpyxl import load_workbook
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.config import settings
from app.db import repository as repo
from app.db.database import engine, session_scope
from app.main import app
from app.routes.deps import require_staff
from app.services import billing, invoicing, spreadsheet, tax_profile as tp

pytestmark = pytest.mark.skipif(
    not (make_url(settings.database_url).database or "").endswith("_test"),
    reason="needs a disposable *_test database (python -m scripts.testdb)",
)

LOOP = asyncio.new_event_loop()
run = LOOP.run_until_complete
D = Decimal
GSTIN = "27AAPFU0939F1ZV"
PROFILE = {
    "registration": "regular", "legal_name": "Test Foods Pvt Ltd",
    "address": "12 MG Road, Pune 411001", "gstin": GSTIN,
    "classes": {
        "food": {"treatment": "taxable", "rate": "5", "hsn_sac": "996331"},
        "beverage": {"treatment": "taxable", "rate": "5", "hsn_sac": "996331"},
        "alcohol": {"treatment": "non_gst", "rate": "10", "hsn_sac": ""},
    },
}


class Outlet:
    def __init__(self, client, rid, who):
        self.c, self.rid, self.who = client, rid, who

    async def order(self, *lines, table="4", order_type="dine_in", status="served",
                    payment="unpaid", session_id=None):
        """lines: (name, price, qty, item_type)."""
        lines = lines or (("Paneer", 100, 2, "food"),)
        cart = [{"name": n, "price": p, "quantity": q, "item_type": t} for n, p, q, t in lines]
        async with session_scope() as s:
            bill = billing.calculate_bill(cart, await tp.rules_for(s, self.rid))
            order = await repo.create_order(
                s, self.rid, table, bill["line_items"], bill["subtotal"], bill["tax"],
                bill["total"], "INR", payment_status=payment, order_type=order_type,
                session_id=session_id)
            if status == "served":
                await s.execute(text("UPDATE order_items SET status = 'served' WHERE order_id = :o"),
                                {"o": order["id"]})
                await s.execute(text("UPDATE orders SET status = 'served' WHERE id = :o"),
                                {"o": order["id"]})
        return order["id"]

    async def sql(self, query, **params):
        async with engine.connect() as c:
            return (await c.execute(text(query), {"r": self.rid, **params})).mappings().all()

    async def finalize(self, order_ids, expect=201, **body):
        body.setdefault("idempotency_key", str(uuid.uuid4()))
        r = await self.c.post("/invoicing/invoices", json={"order_ids": order_ids, **body})
        assert r.status_code == expect, r.text
        return r.json()

    async def post(self, path, body, expect=200):
        r = await self.c.post(path, json=body)
        assert r.status_code == expect, r.text
        return r.json()

    async def pay(self, invoice_id, amount, mode="cash", expect=200, key=None):
        return await self.post(f"/invoicing/invoices/{invoice_id}/payments", {
            "amount": amount, "mode": mode, "idempotency_key": key or str(uuid.uuid4())}, expect)

    async def report(self, name, **params):
        r = await self.c.get(f"/invoicing/reports/{name}", params=params)
        assert r.status_code == 200, r.text
        sheet = r.json()["sheets"][0]
        headers = [c[0] for c in sheet["columns"]]
        rows = [dict(zip(headers, row)) for row in sheet["rows"]]
        totals = dict(zip(headers, sheet["totals"])) if sheet["totals"] else {}
        return rows, totals

    async def configure(self, expect=200, **changes):
        r = await self.c.put("/invoicing/config", json={**PROFILE, **changes})
        assert r.status_code == expect, r.text
        return r.json()


async def _new_outlet():
    async with session_scope() as s:
        rid = await repo.get_or_create_restaurant(s, f"inv-{uuid.uuid4().hex[:10]}", "Test Diner")
    who = {"p": {"outletId": rid, "tenantId": rid, "userId": None, "role": "admin"}}
    app.dependency_overrides[require_staff] = lambda: who["p"]
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return Outlet(client, rid, who)


@pytest.fixture
def outlet():
    o = run(_new_outlet())
    run(o.configure())
    yield o
    app.dependency_overrides.pop(require_staff, None)
    run(o.c.aclose())


@pytest.fixture
def clock(monkeypatch):
    def at(*args):
        moment = datetime(*args, tzinfo=timezone.utc)
        monkeypatch.setattr(invoicing, "utcnow", lambda: moment)
    at(2026, 12, 15, 8, 0)
    return at


# ---- Pure rules ------------------------------------------------------------

@pytest.mark.parametrize("day,label", [
    (date(2026, 4, 1), "2026-27"), (date(2027, 3, 31), "2026-27"), (date(2027, 4, 1), "2027-28"),
    (date(2028, 2, 29), "2027-28"), (date(2099, 4, 1), "2099-00"),
])
def test_financial_year(day, label):
    assert invoicing.financial_year(day) == label


def test_number_format_and_limit():
    assert invoicing.format_number("RES", "2026-27", 1, 6) == "RES/26-27/000001"
    with pytest.raises(Exception):
        invoicing.format_number("RES", "2026-27", 1_000_000, 6)


def test_profile_validation():
    tp.TaxProfile(**PROFILE)
    for bad in ({"invoice_prefix": "REST"},                        # over 16 characters
                {"gstin": "27AAPFU0939F1ZA"},                      # wrong check digit
                {"registration": "unregistered"},                  # may not carry a GSTIN
                {"classes": {"food": PROFILE["classes"]["food"]}},
                {"credit_note_prefix": "RES"}):
        with pytest.raises(ValueError):
            tp.TaxProfile(**{**PROFILE, **bad})


def test_discount_apportioned_without_losing_paise():
    profile = tp.TaxProfile(**PROFILE)
    lines = [{"line_total": "33.33", "item_type": "food", "quantity": 1} for _ in range(3)]
    bill = invoicing.compute(lines, profile, D("10.00"))
    assert sum(l["discount"] for l in bill["lines"]) == D("10.00")
    assert bill["taxable"] == D("89.99") and bill["cgst"] == bill["sgst"] == D("2.25")
    assert bill["total"] == D("94.49") == sum(l["total"] for l in bill["lines"])


def test_formula_injection_neutralised():
    for bad in ("=1+1", "+1", "-1", "@SUM(A1)", "  =x"):
        assert spreadsheet.csv_safe(bad).startswith("'")
    assert spreadsheet.csv_safe(D("-5.00")) == D("-5.00")


# ---- Numbering -------------------------------------------------------------

def test_sequence_rollover_and_timezone(outlet, clock):
    async def body():
        clock(2027, 3, 31, 18, 29)          # 23:59 IST, last day of FY 2026-27
        first = await outlet.finalize([await outlet.order()])
        second = await outlet.finalize([await outlet.order()])
        clock(2027, 3, 31, 18, 30)          # 00:00 IST on 1 April, still 31 March in UTC
        third = await outlet.finalize([await outlet.order()])
        assert [i["invoice_number"] for i in (first, second, third)] == [
            "RES/26-27/000001", "RES/26-27/000002", "RES/27-28/000001"]
        assert third["financial_year"] == "2027-28" and third["issue_date"] == "2027-04-01"
    run(body())


def test_migration_start_number(outlet, clock):
    async def body():
        await outlet.post("/invoicing/config/sequence",
                          {"financial_year": "2026-27", "next_number": 418})
        inv = await outlet.finalize([await outlet.order()])
        assert inv["invoice_number"] == "RES/26-27/000418"
        await outlet.post("/invoicing/config/sequence",
                          {"financial_year": "2026-27", "next_number": 1}, expect=409)
        outlet.who["p"]["role"] = "manager"
        await outlet.post("/invoicing/config/sequence",
                          {"financial_year": "2027-28", "next_number": 5}, expect=403)
        await outlet.configure(expect=403)
    run(body())


def test_concurrent_billing_is_unique_and_gapless(outlet, clock):
    async def body():
        orders = [await outlet.order() for _ in range(20)]
        results = await asyncio.gather(*(outlet.finalize([o]) for o in orders))
        numbers = sorted(int(r["invoice_number"][-6:]) for r in results)
        assert numbers == list(range(1, 21))
    run(body())


def test_double_click_and_retry_issue_one_invoice(outlet, clock):
    async def body():
        order = await outlet.order()
        key = str(uuid.uuid4())
        a, b = await asyncio.gather(*(outlet.finalize([order], idempotency_key=key) for _ in range(2)))
        retry = await outlet.finalize([order], idempotency_key=key)
        assert a["id"] == b["id"] == retry["id"]
        await outlet.finalize([order], expect=409)                      # different key
        await outlet.finalize([await outlet.order()], expect=409, idempotency_key=key)
        assert len(await outlet.sql("SELECT 1 FROM invoices WHERE restaurant_id = :r")) == 1
    run(body())


def test_crash_during_finalization_leaves_nothing(outlet, clock, monkeypatch):
    async def body():
        order = await outlet.order()

        async def boom(*args, **kwargs):
            raise RuntimeError("process died")
        with monkeypatch.context() as m:
            m.setattr(invoicing, "sync_orders", boom)          # after rows and number
            with pytest.raises(RuntimeError):
                async with session_scope() as s:
                    await invoicing.finalize(
                        s, outlet.rid, await tp.load(s, outlet.rid), [order],
                        actor=outlet.who["p"], idempotency_key="crash-test-1")
        for table in ("invoices", "invoice_sequences"):
            assert not await outlet.sql(f"SELECT 1 FROM {table} WHERE restaurant_id = :r")
        assert (await outlet.finalize([order]))["invoice_number"] == "RES/26-27/000001"
    run(body())


# ---- Lifecycle -------------------------------------------------------------

def test_draft_consumes_no_number(outlet, clock):
    async def body():
        order = await outlet.order()
        draft = await outlet.post("/invoicing/draft", {"order_ids": [order]})
        assert draft["title"] == "Provisional Bill" and D(str(draft["total"])) == D("210")
        r = await outlet.c.get("/invoicing/receipt", params={"order_ids": str(order)})
        assert "PROVISIONAL BILL" in r.text and "RES/" not in r.text
        assert not await outlet.sql("SELECT 1 FROM invoice_sequences WHERE restaurant_id = :r")
    run(body())


def test_issued_invoice_is_immutable(outlet, clock):
    async def body():
        order = await outlet.order(("Paneer", 100, 2, "food"), status="new")
        inv = await outlet.finalize([order])
        assert (D(inv["taxable_amount"]), D(inv["cgst_amount"]), D(inv["total_amount"])) == (
            D("200"), D("5.00"), D("210.00"))
        for sql in ("UPDATE invoices SET total_amount = 1 WHERE restaurant_id = :r",
                    "DELETE FROM invoices WHERE restaurant_id = :r",
                    "UPDATE invoice_items SET unit_price = 1 WHERE invoice_id IN "
                    "(SELECT id FROM invoices WHERE restaurant_id = :r)"):
            with pytest.raises(Exception, match="Issued billing records"):
                await outlet.sql(sql)
        item = (await outlet.sql("SELECT id FROM order_items WHERE order_id = :o", o=order))[0]["id"]
        with pytest.raises(Exception, match="on invoice"):
            async with session_scope() as s:
                await repo.cancel_item(s, item)
        # Later rate changes leave the invoice alone.
        classes = {**PROFILE["classes"], "food": {"treatment": "taxable", "rate": "18"}}
        await outlet.configure(classes=classes)
        again = (await outlet.c.get(f"/invoicing/invoices/{inv['id']}")).json()
        assert D(again["total_amount"]) == D("210.00")
        receipt = await outlet.c.get(f"/invoicing/invoices/{inv['id']}/receipt")
        for expected in (inv["invoice_number"], "Tax Invoice", GSTIN, "CGST 2.5%", "UNPAID"):
            assert expected in receipt.text
    run(body())


def test_receipt_escapes_customer_text(outlet, clock):
    async def body():
        order = await outlet.order(("<script>x()</script>", 50, 1, "food"))
        inv = await outlet.finalize([order], customer_name="<img src=x onerror=y>")
        html = (await outlet.c.get(f"/invoicing/invoices/{inv['id']}/receipt")).text
        assert "<script>x()" not in html and "<img src=x" not in html
    run(body())


@pytest.mark.parametrize("registration,title", [("composition", "Bill of Supply"),
                                                ("unregistered", "Invoice")])
def test_non_collecting_business_shows_no_gst(outlet, clock, registration, title):
    async def body():
        await outlet.configure(registration=registration,
                               gstin=GSTIN if registration == "composition" else "")
        inv = await outlet.finalize([await outlet.order()])
        assert inv["document_title"] == title
        assert D(inv["cgst_amount"]) == D(inv["sgst_amount"]) == 0
        assert D(inv["total_amount"]) == D("200")
        assert "CGST" not in (await outlet.c.get(f"/invoicing/invoices/{inv['id']}/receipt")).text
    run(body())


def test_cancellation(outlet, clock):
    async def body():
        order = await outlet.order()
        inv = await outlet.finalize([order], payments=[{"amount": "50", "mode": "cash"}])
        url = f"/invoicing/invoices/{inv['id']}"
        await outlet.post(f"{url}/cancel", {"reason": "wrong table"}, expect=409)
        payment = (await outlet.c.get(url)).json()["payments"][0]["id"]
        await outlet.post(f"{url}/payments/{payment}/reverse", {"reason": "entry error"})
        cancelled = await outlet.post(f"{url}/cancel", {"reason": "wrong table"})
        assert cancelled["status"] == "cancelled" and cancelled["invoice_number"] == inv["invoice_number"]
        replacement = await outlet.finalize([order])
        assert replacement["invoice_number"] == "RES/26-27/000002"
        rows, _ = await outlet.report("cancelled", period="fy")
        assert rows[0]["Related Adjustment Reference"] == "Replaced by RES/26-27/000002"
        assert rows[0]["Cancelled By"] and rows[0]["Cancellation Reason"] == "wrong table"
        _, totals = await outlet.report("sales-register", period="fy")
        assert D(totals["Invoice Total"]) == D("210.00")
        clock(2027, 1, 2, 8, 0)
        await outlet.post(f"/invoicing/invoices/{replacement['id']}/cancel",
                          {"reason": "too late"}, expect=409)
    run(body())


def test_credit_notes(outlet, clock):
    async def body():
        order = await outlet.order(("Paneer", 100, 2, "food"), ("Beer", 300, 1, "alcohol"))
        inv = await outlet.finalize([order], payments=[{"amount": "540", "mode": "upi"}])
        url = f"/invoicing/invoices/{inv['id']}/credit-notes"
        key = str(uuid.uuid4())
        part = await outlet.post(url, {"reason": "cold food", "amount": "100", "idempotency_key": key},
                                 expect=201)
        repeat = await outlet.post(url, {"reason": "cold food", "amount": "100", "idempotency_key": key},
                                   expect=201)
        assert repeat["id"] == part["id"] and part["credit_note_number"] == "CN/26-27/000001"
        await outlet.post(url, {"reason": "too much", "amount": "500"}, expect=409)
        rest = await outlet.post(url, {"reason": "goodwill"}, expect=201)
        assert D(part["total_amount"]) + D(rest["total_amount"]) == D("540.00")
        lines = (await outlet.sql(
            "SELECT SUM(cgst_amount) AS cgst, SUM(other_tax_amount) AS other, SUM(taxable_amount) AS taxable "
            "FROM credit_note_lines WHERE credit_note_id IN (SELECT id FROM credit_notes WHERE restaurant_id = :r)"))[0]
        assert (lines["cgst"], lines["other"], lines["taxable"]) == (D("5.00"), D("30.00"), D("500.00"))
        after = (await outlet.c.get(f"/invoicing/invoices/{inv['id']}")).json()
        assert after["payment_status"] == "refund_due" and D(after["refund_due"]) == D("540")
        rows, totals = await outlet.report("credit-notes", period="month")
        assert len(rows) == 2 and D(totals["Total Credit Amount"]) == D("540.00")
        _, gst = await outlet.report("gst-summary", period="month")
        assert D(gst["Net Invoice Value"]) == 0 and D(gst["Net Total Tax"]) == 0
    run(body())


# ---- Payments --------------------------------------------------------------

def test_partial_multiple_and_later_year_payments(outlet, clock):
    async def body():
        order = await outlet.order(("Thali", 1000, 2, "food"))
        inv = await outlet.finalize([order])                       # pay later
        assert inv["payment_status"] == "unpaid" and D(inv["outstanding"]) == D("2100")
        key = str(uuid.uuid4())
        await outlet.pay(inv["id"], "500", key=key)
        retry = await outlet.pay(inv["id"], "500", key=key)
        assert D(retry["outstanding"]) == D("1600") and retry["payment_status"] == "partial"
        await outlet.pay(inv["id"], "1600.01", expect=409)
        await outlet.pay(inv["id"], "100", mode="barter", expect=422)
        clock(2027, 4, 10, 8, 0)
        await outlet.pay(inv["id"], "600", mode="upi")
        done = await outlet.pay(inv["id"], "1000", mode="card")
        assert done["payment_status"] == "paid" and D(done["total_amount"]) == D("2100")
        assert (await outlet.sql("SELECT payment_status FROM orders WHERE id = :o", o=order))[0][
            "payment_status"] == "verified"

        rows, totals = await outlet.report("sales-register", period="fy", fy="2026-27")
        assert len(rows) == 1 and D(totals["Invoice Total"]) == D("2100")
        assert not (await outlet.report("sales-register", period="fy", fy="2027-28"))[0]
        _, old = await outlet.report("payments", period="fy", fy="2026-27")
        _, new = await outlet.report("payments", period="fy", fy="2027-28")
        assert (D(old["Payment Amount"]), D(new["Payment Amount"])) == (D("500"), D("1600"))

        refunded = await outlet.post(f"/invoicing/invoices/{inv['id']}/refunds", {
            "amount": "100", "mode": "cash", "reason": "spill", "idempotency_key": str(uuid.uuid4())})
        assert D(refunded["outstanding"]) == D("100")
        rows, _ = await outlet.report("outstanding", period="all")
        assert D(rows[0]["Outstanding Amount"]) == D("100")
    run(body())


def test_concurrent_payments_cannot_overpay(outlet, clock):
    async def body():
        inv = await outlet.finalize([await outlet.order()])        # 210
        results = await asyncio.gather(*(
            outlet.c.post(f"/invoicing/invoices/{inv['id']}/payments", json={
                "amount": "150", "mode": "cash", "idempotency_key": str(uuid.uuid4())})
            for _ in range(3)))
        assert sorted(r.status_code for r in results) == [200, 409, 409]
    run(body())


# ---- Existing payment flows -------------------------------------------------

def test_waiter_paid_issues_invoice_and_skips_room_orders(outlet, clock):
    async def body():
        table = await outlet.order(table="5")
        room = await outlet.order(table="5", order_type="room_service")
        paid = await outlet.post("/waiter/tables/D5/paid", {"payment_method": "upi"})
        assert paid["invoices"] == ["RES/26-27/000001"] and paid["order_ids"] == [table]
        assert paid["total"] == 210
        flags = await outlet.sql("SELECT payment_status FROM orders WHERE id = :o", o=room)
        assert flags[0]["payment_status"] == "unpaid"
        modes = await outlet.sql("SELECT mode, amount FROM invoice_payments WHERE restaurant_id = :r")
        assert [(m["mode"], m["amount"]) for m in modes] == [("upi", D("210.00"))]
        r = await outlet.c.get("/waiter/receipt", params={"order_ids": str(table)})
        assert "RES/26-27/000001" in r.text
    run(body())


def test_manager_payment_toggle(outlet, clock):
    async def body():
        order = await outlet.order()
        url = f"/manager/orders/{order}/payment"
        for _ in range(2):
            r = await outlet.c.patch(url, json={"payment_status": "verified", "payment_method": "cash"})
            assert r.status_code == 200, r.text
        assert len(await outlet.sql("SELECT 1 FROM invoice_payments WHERE restaurant_id = :r")) == 1
        assert (await outlet.c.patch(url, json={"payment_status": "unpaid"})).status_code == 409
        orders = (await outlet.c.get("/manager/orders", params={
            "restaurant": (await outlet.sql("SELECT slug FROM restaurants WHERE id = :r"))[0]["slug"]})).json()
        assert orders[0]["invoice_number"] == "RES/26-27/000001"
    run(body())


def test_without_tax_profile_nothing_changes(clock):
    async def body():
        o = await _new_outlet()
        order = await o.order()
        r = await o.c.patch(f"/manager/orders/{order}/payment", json={"payment_status": "verified"})
        assert r.status_code == 200
        assert not await o.sql("SELECT 1 FROM invoices WHERE restaurant_id = :r")
        await o.c.aclose()
        app.dependency_overrides.pop(require_staff, None)
    run(body())


# ---- Hotel room guests ------------------------------------------------------

def test_room_guest_pay_later_and_room_screen_payment(outlet, clock):
    async def body():
        booking = await outlet.post("/rooms/bookings", {
            "booking_no": "B-77", "guest_name": "Rahul", "rooms": ["204"]}, expect=201)
        assert booking
        menu = (await outlet.sql(
            "SELECT 1 FROM menu_items WHERE restaurant_id = :r"))
        assert not menu
        async with session_scope() as s:
            item = (await s.execute(text(
                "INSERT INTO menu_items (restaurant_id, name, category, price) "
                "VALUES (:r, 'Biryani', 'Rice', 850) RETURNING id"), {"r": outlet.rid})).scalar_one()
        repo.invalidate_menu_cache(outlet.rid)
        order = await outlet.post("/rooms/bookings/B-77/orders", {
            "room_number": "204", "items": [{"menu_item_id": item, "quantity": 1}]}, expect=201)
        inv = await outlet.finalize([order["id"]])
        assert (inv["customer_type"], inv["room_number"], inv["customer_name"], inv["booking_reference"],
                inv["payment_status"]) == ("room_guest", "204", "Rahul", "B-77", "unpaid")
        html = (await outlet.c.get(f"/invoicing/invoices/{inv['id']}/receipt")).text
        assert "Room Number: 204" in html and inv["invoice_number"].startswith("RES/")
        paid = await outlet.post("/rooms/bookings/B-77/paid", {"payment_method": "card"})
        assert paid["invoices"] == [inv["invoice_number"]] and paid["totals"]["amount_due"] == 0
        printed = (await outlet.c.get("/rooms/bookings/B-77/receipt")).text
        assert inv["invoice_number"] in printed and "Tax Invoice" in printed
        assert "PROVISIONAL" not in printed
    run(body())


def test_room_reference_is_optional_free_text(outlet, clock):
    async def body():
        plain = await outlet.finalize([await outlet.order()])
        assert plain["room_number"] is None
        manual = await outlet.finalize([await outlet.order()], customer_type="room_guest",
                                       room_number="999", booking_reference="NOT-IN-ANY-SYSTEM")
        assert manual["room_number"] == "999"
    run(body())


# ---- Exports ----------------------------------------------------------------

def test_excel_and_csv_export(outlet, clock):
    async def body():
        a = await outlet.finalize([await outlet.order()], customer_name="=HYPERLINK(\"x\")")
        await outlet.pay(a["id"], "10")
        await outlet.pay(a["id"], "20")
        await outlet.finalize([await outlet.order()])
        r = await outlet.c.get("/invoicing/reports/sales-register",
                               params={"period": "today", "format": "xlsx"})
        assert r.status_code == 200
        ws = load_workbook(io.BytesIO(r.content))["Sales Register"]
        rows = list(ws.iter_rows())
        assert rows[0][0].value == "Detailed Sales Register" and GSTIN in rows[1][0].value
        assert rows[2][0].value == "Period: 15-12-2026 to 15-12-2026"
        col = {c.value: i for i, c in enumerate(rows[4])}
        data, total = rows[5:-1], rows[-1]
        assert len(data) == 2
        assert data[0][col["Invoice Number"]].value == "RES/26-27/000001"
        assert data[0][col["Invoice Number"]].data_type == "s"
        assert data[0][col["Customer Name"]].data_type == "s"
        assert data[0][col["Invoice Total"]].data_type == "n" and data[0][col["Invoice Date"]].is_date
        assert total[col["Invoice Total"]].value == 420 and total[col["Amount Received"]].value == 30
        db_total = (await outlet.sql("SELECT SUM(total_amount) AS t FROM invoices WHERE restaurant_id = :r"))[0]["t"]
        assert D(str(total[col["Invoice Total"]].value)) == db_total

        r = await outlet.c.get("/invoicing/reports/sales-register",
                               params={"period": "today", "format": "csv"})
        parsed = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert parsed[5][3].startswith("'=")
        r = await outlet.c.get("/invoicing/reports/gst-return-data",
                               params={"period": "month", "format": "xlsx"})
        assert load_workbook(io.BytesIO(r.content)).sheetnames == [
            "B2B Invoices", "GST Summary", "HSN SAC Summary", "Documents Issued", "Credit Notes"]
        outlet.who["p"]["role"] = "waiter"
        assert (await outlet.c.get("/invoicing/reports/sales-register")).status_code == 403
    run(body())


def test_large_export(outlet, clock):
    async def body():
        async with session_scope() as s:
            await s.execute(text("""
                INSERT INTO invoices (restaurant_id, invoice_number, financial_year, issue_date,
                    document_title, customer_type, seller, currency, gross_amount, discount_amount,
                    taxable_amount, cgst_amount, sgst_amount, total_amount, idempotency_key, request_hash)
                SELECT :r, 'BIG/' || g, '2026-27', DATE '2026-12-01', 'Tax Invoice', 'dine_in',
                       '{"timezone":"Asia/Kolkata"}', 'INR', 100, 0, 100, 2.5, 2.5, 105, 'big-' || g, 'x'
                FROM generate_series(1, 20000) g
            """), {"r": outlet.rid})
        started = time.perf_counter()
        r = await outlet.c.get("/invoicing/reports/sales-register",
                               params={"period": "fy", "format": "xlsx"})
        elapsed = time.perf_counter() - started
        assert r.status_code == 200 and elapsed < 60
        ws = load_workbook(io.BytesIO(r.content), read_only=True)["Sales Register"]
        last = list(ws.iter_rows(values_only=True))[-1]
        assert last[0] == "TOTAL" and last[14] == 2_100_000
        print(f"\n20,000-row export: {elapsed:.1f}s")
    run(body())


def test_round_off_quote_matches_invoice(outlet, clock):
    async def body():
        await outlet.configure(round_off=True)
        order = await outlet.order(("Soup", "99.50", 1, "food"))    # 104.48
        async with session_scope() as s:
            assert tp.payable("104.48", await tp.rules_for(s, outlet.rid)) == 104.0
        inv = await outlet.finalize([order])
        assert (D(str(inv["total_amount"])), D(str(inv["rounding_amount"]))) == (D("104"), D("-0.48"))
        rows, totals = await outlet.report("gst-summary", period="month")
        assert D(totals["Net Invoice Value"]) == D("104.00")
        assert any(r["Tax Treatment"] == "Round off" for r in rows)
    run(body())


def test_double_tap_on_waiter_paid_collects_once(outlet, clock):
    async def body():
        await outlet.order(table="6")
        responses = await asyncio.gather(*(
            outlet.c.post("/waiter/tables/D6/paid", json={"payment_method": "cash"}) for _ in range(2)))
        assert {r.status_code for r in responses} <= {200, 404}
        assert len(await outlet.sql("SELECT 1 FROM invoices WHERE restaurant_id = :r")) == 1
        assert len(await outlet.sql("SELECT 1 FROM invoice_payments WHERE restaurant_id = :r")) == 1
    run(body())


@pytest.mark.parametrize("path", ["/manager/session/settle", "/postpaid/settle"])
def test_session_settlement_issues_one_invoice(outlet, clock, path):
    async def body():
        from app.services import sessions as sess
        slug = (await outlet.sql("SELECT slug FROM restaurants WHERE id = :r"))[0]["slug"]
        session_id = uuid.uuid4().hex
        async with session_scope() as s:
            await repo.set_restaurant_payment_mode(s, slug, "postpaid")
            await s.execute(text(
                "INSERT INTO sessions (id, restaurant_id, table_number) VALUES (:id, :r, '7')"),
                {"id": session_id, "r": outlet.rid})
        for _ in range(2):
            await outlet.order(table="7", session_id=session_id)
        token = sess.sign(session_id) if path.startswith("/postpaid") else session_id
        body_ = {"restaurant": slug, "session_id": token, "payment_method": "upi"}
        first = await outlet.post(path, body_)
        assert first["invoices"] == ["RES/26-27/000001"] and first["closed"]
        again = await outlet.post(path, body_)
        assert again["invoices"] == []
        rows, totals = await outlet.report("payments", period="today")
        assert len(rows) == 1 and D(totals["Payment Amount"]) == D("420.00")
    run(body())


def test_customer_cannot_mark_own_order_paid_and_room_orders_stay_separate(outlet, clock):
    async def body():
        from app.modules.waiter import repository as waiter_repo
        from app.services import sessions as sess
        await outlet.order(table="8", order_type="room_service")
        session_id = uuid.uuid4().hex
        async with session_scope() as s:
            assert await waiter_repo.active_orders_for_table(s, outlet.rid, "8") == []
            await s.execute(text(
                "INSERT INTO sessions (id, restaurant_id, table_number, expires_at) "
                "VALUES (:id, :r, '9', now() + interval '1 hour')"), {"id": session_id, "r": outlet.rid})
        placed = await outlet.post("/order", {
            "session_id": sess.sign(session_id), "payment_status": "verified",
            "cart": [{"name": "Tea", "price": 20, "quantity": 1}]})
        assert placed["payment_status"] == "paid_unverified"
    run(body())


@pytest.mark.parametrize("path", ["/manager/orders/{}/cancel", "/order/{}/cancel"])
def test_cancelled_order_is_not_billed(outlet, clock, path):
    async def body():
        keep = await outlet.order(("Dosa", 100, 1, "food"), table="3")
        drop = await outlet.order(("Paneer", 200, 1, "food"), ("Naan", 50, 2, "food"),
                                  table="3", status="new")
        async with session_scope() as s:      # kitchen has already started it
            await s.execute(text("UPDATE order_items SET status = 'preparing' WHERE order_id = :o"),
                            {"o": drop})
        await outlet.post(path.format(drop), {})
        row = (await outlet.sql("SELECT status, total FROM orders WHERE id = :o", o=drop))[0]
        assert (row["status"], row["total"]) == ("cancelled", 0)
        html = (await outlet.c.get("/waiter/tables/D3/receipt")).text
        assert "Dosa" in html and "Paneer" not in html and "Naan" not in html
        paid = await outlet.post("/waiter/tables/D3/paid", {"payment_method": "cash"})
        assert paid["total"] == 105 and paid["order_ids"] == [keep]
    run(body())


def test_only_a_manager_cancels_served_food(outlet, clock):
    async def body():
        order = await outlet.order()
        outlet.who["p"]["role"] = "kitchen"
        await outlet.post(f"/order/{order}/cancel", {}, expect=409)
        outlet.who["p"]["role"] = "manager"
        await outlet.post(f"/manager/orders/{order}/cancel", {})
        await outlet.finalize([order], expect=409)          # nothing left to bill
    run(body())
