"""Turns orders, invoices and room folios into receipts and prints them."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings as app_settings
from app.db import repository as repo
from app.services import billing, invoicing, payments, tax_profile as tp, thermal_printer
from app.services.thermal_printer import PrinterError, PrinterSettings
from app.services.tax_profile import money

SETTING_KEY = "printer_settings"
NOT_CONFIGURED = "printer_not_configured"


# ---- Settings --------------------------------------------------------------

async def load_settings(db: AsyncSession, restaurant_id: int) -> Optional[PrinterSettings]:
    raw = (await db.execute(text(
        "SELECT setting_value FROM restaurant_settings "
        "WHERE restaurant_id = :rid AND setting_key = :key"
    ), {"rid": restaurant_id, "key": SETTING_KEY})).scalar()
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = json.loads(raw)
    return PrinterSettings.model_validate(raw)


async def save_settings(db: AsyncSession, restaurant_id: int, value: PrinterSettings,
                        user_id: Optional[int]) -> None:
    await db.execute(text("""
        INSERT INTO restaurant_settings (restaurant_id, setting_key, setting_value, updated_by)
        VALUES (:rid, :key, CAST(:value AS JSONB), :by)
        ON CONFLICT (restaurant_id, setting_key) DO UPDATE
            SET setting_value = EXCLUDED.setting_value,
                updated_by = EXCLUDED.updated_by, updated_at = now()
    """), {"rid": restaurant_id, "key": SETTING_KEY,
           "value": value.model_dump_json(), "by": user_id})


async def _configured(db: AsyncSession, restaurant_id: int, preview: bool) -> PrinterSettings:
    value = await load_settings(db, restaurant_id)
    if value is None and preview:  # a preview needs no printer: default layout
        return PrinterSettings.model_construct()
    if value is None:
        raise HTTPException(409, {"code": NOT_CONFIGURED,
                                  "message": "No thermal printer is set up."})
    return value


# ---- Building receipts -----------------------------------------------------

async def _user_name(db: AsyncSession, user_id: Optional[int]) -> str:
    if not user_id:
        return ""
    return (await db.execute(text(
        "SELECT COALESCE(NULLIF(name, ''), username) FROM users WHERE id = :id"
    ), {"id": user_id})).scalar() or ""


async def _outlet(db: AsyncSession, restaurant_id: int) -> tuple:
    """(seller header, restaurant row) as currently configured."""
    profile = await repo.get_receipt_profile(db, restaurant_id)
    rest = await repo.get_restaurant_by_id(db, restaurant_id) or {}
    seller = {**profile, "name": profile.get("name") or rest.get("name")}
    rules = await tp.rules_for(db, restaurant_id)
    if rules:
        seller.update(legal_name=rules.legal_name, address=rules.address, gstin=rules.gstin)
    return seller, rest


def _when(value: Optional[datetime] = None, zone: Optional[str] = None) -> str:
    tz = ZoneInfo(zone or app_settings.room_bill_timezone)
    moment = value.astimezone(tz) if value else datetime.now(tz)
    return moment.strftime("%d %b %Y, %I:%M %p")


def _party(customer: Dict[str, Any], cashier: str) -> List[str]:
    fields = (("customer_gstin", "Customer GSTIN"), ("customer_address", "Address"),
              ("contact_number", "Phone"), ("table_number", "Table"),
              ("room_number", "Room"), ("booking_reference", "Booking ref"), ("notes", "Note"))
    lines = [f"Customer: {customer.get('customer_name') or 'Walk-in'}"]
    lines += [f"{label}: {customer[key]}" for key, label in fields if customer.get(key)]
    if cashier:
        lines.append(f"Cashier: {cashier}")
    return lines


def _tax_totals(doc: Dict[str, Any]) -> List[tuple]:
    rows = [("Gross", doc["gross"])]
    if money(doc["discount"]):
        rows.append(("Discount", -money(doc["discount"])))
    rows.append(("Taxable value", doc["taxable"]))
    for key, label in (("cgst", "CGST"), ("sgst", "SGST"), ("igst", "IGST"), ("other", "Other tax")):
        if money(doc[key]):
            rows.append((label, doc[key]))
    if money(doc["rounding"]):
        rows.append(("Round off", doc["rounding"]))
    return rows


async def _invoice_receipt(db: AsyncSession, restaurant_id: int,
                           inv: Dict[str, Any]) -> Dict[str, Any]:
    seller = inv["seller"] if isinstance(inv["seller"], dict) else json.loads(inv["seller"])
    rest = await repo.get_restaurant_by_id(db, restaurant_id) or {}
    items = [{"name": i["description"], "hsn": i["hsn_sac"], "quantity": i["quantity"],
              "unit_price": i["unit_price"], "amount": i["gross_amount"], "group": i.get("day"),
              "rate": i["tax_rate"] if i["tax_treatment"] == "taxable" else 0}
             for i in inv["items"]]
    totals = _tax_totals({
        "gross": inv["gross_amount"], "discount": inv["discount_amount"],
        "taxable": inv["taxable_amount"], "cgst": inv["cgst_amount"], "sgst": inv["sgst_amount"],
        "igst": inv["igst_amount"], "other": inv["other_tax_amount"],
        "rounding": inv["rounding_amount"]})

    paid: Dict[str, Any] = {}
    for entry in inv["payments"]:
        sign = 1 if entry["kind"] == "payment" else -1
        paid[entry["mode"]] = paid.get(entry["mode"], 0) + sign * money(entry["amount"])
    rows = [(f"Paid by {mode.upper() if mode == 'upi' else mode.title()}", amount)
            for mode, amount in paid.items() if amount]
    if money(inv["credit_total"]):
        rows.append(("Credit notes", inv["credit_total"]))
    if money(inv["outstanding"]):
        rows.append(("Balance due", inv["outstanding"]))
    if money(inv["refund_due"]):
        rows.append(("Refund due", inv["refund_due"]))

    notes = []
    if inv["status"] == "cancelled":
        notes += ["*** CANCELLED ***", inv["cancel_reason"] or ""]
    if seller.get("registration") == "composition":
        notes.append("Composition taxable person, not eligible to collect tax on supplies")

    meta = [f"{inv['invoice_number']} - {_when(inv['issued_at'], seller.get('timezone'))}"]
    if seller.get("registration") == "regular":
        meta.append(f"Place of supply: State code {seller.get('state_code')}")
    meta += _party(inv, await _user_name(db, inv.get("created_by")))

    qr = None
    if money(inv["outstanding"]) > 0 and payments.is_valid_vpa(rest.get("upi_vpa")):
        qr = payments.build_upi_uri(
            payee_vpa=rest["upi_vpa"], payee_name=rest.get("upi_name") or seller["name"],
            amount=float(inv["outstanding"]), note=inv["invoice_number"])
    return {"seller": seller, "title": inv["document_title"].upper(), "notes": notes, "meta": meta,
            "items": items, "totals": totals, "total": inv["total_amount"], "payments": rows,
            "qr": qr, "footer": seller.get("footer")}


async def _unbilled_receipt(db: AsyncSession, restaurant_id: int, order_ids: List[int],
                            cashier: str) -> Optional[Dict[str, Any]]:
    """Provisional bill for orders with no invoice. None if all are cancelled."""
    orders = (await db.execute(text(
        "SELECT id, order_no, order_type, table_number, room_number, customer_name, currency "
        "FROM orders WHERE restaurant_id = :rid AND id = ANY(:ids) AND status <> 'cancelled' "
        "ORDER BY id"
    ), {"rid": restaurant_id, "ids": order_ids})).mappings().all()
    if not orders:
        return None
    ids = [int(o["id"]) for o in orders]
    rules = await tp.rules_for(db, restaurant_id)
    if rules:
        try:
            draft = await invoicing.draft(db, restaurant_id, rules, ids)
        except HTTPException as exc:
            if exc.status_code == 409:  # nothing left to bill
                return None
            raise
        items = [{"name": i["description"], "hsn": i["hsn_sac"], "quantity": i["quantity"],
                  "unit_price": i["unit_price"], "amount": i["gross"],
                  "rate": i["rate"] if i["treatment"] == "taxable" else 0}
                 for i in draft["lines"]]
        totals, total = _tax_totals(draft), draft["total"]
    else:
        lines: List[Dict[str, Any]] = []
        for order_id in ids:
            lines += [i for i in await repo.get_order_items(db, order_id)
                      if i["status"] != "cancelled"]
        if not lines:
            return None
        bill = billing.summarize([
            {"line_total": float(i["line_total"]), "item_type": i.get("item_type") or "food"}
            for i in lines])
        items = [{"name": i["name"], "quantity": i["quantity"],
                  "unit_price": float(i["line_total"]) / (int(i["quantity"]) or 1),
                  "amount": i["line_total"]} for i in lines]
        totals = [("Subtotal", bill["subtotal"])]
        if bill["tax"]:
            totals.append(("Tax", bill["tax"]))
        total = bill["total"]

    first = orders[0]
    seller, rest = await _outlet(db, restaurant_id)
    party = {"customer_name": first["customer_name"]}
    if first["order_type"] == "dine_in":
        party["table_number"] = first["table_number"]
    elif first["order_type"] == "room_service":
        party["room_number"] = first["room_number"]
    numbers = ", ".join(str(o["order_no"]) for o in orders)
    qr = None
    if payments.is_valid_vpa(rest.get("upi_vpa")) and float(total) > 0:
        qr = payments.build_upi_uri(
            payee_vpa=rest["upi_vpa"], payee_name=rest.get("upi_name") or seller["name"],
            amount=float(total), note=f"Order {first['order_no']}")
    return {"seller": seller, "title": "PROVISIONAL BILL", "notes": ["Not a tax invoice"],
            "meta": [f"Order {numbers} - {_when(zone=rules.timezone if rules else None)}",
                     *_party(party, cashier)],
            "items": items, "totals": totals, "total": total, "payments": [], "qr": qr,
            "footer": seller.get("footer")}


def _folio_receipt(folio: Dict[str, Any], seller: Dict[str, Any], cashier: str,
                   qr: Optional[str]) -> Dict[str, Any]:
    items = [{"name": x["name"], "quantity": x["quantity"], "unit_price": x["price"],
              "amount": x["amount"], "group": day["label"]}
             for day in folio["days"] for x in day["lines"]]
    totals = [("Subtotal", folio["subtotal"])]
    totals += [(t["label"], t["amount"]) for t in folio["taxes"]]
    if folio["rounding"]:
        totals.append(("Round off", folio["rounding"]))
    meta = [f"Booking {folio['booking_no']} - {_when()}"]
    if folio["invoice_numbers"]:
        meta.append(f"Invoices: {', '.join(folio['invoice_numbers'])}")
    meta += _party({"customer_name": folio["guest_name"],
                    "room_number": ", ".join(folio["rooms"])}, cashier)
    return {"seller": seller, "title": "ROOM FOOD BILL", "notes": ["Not a tax invoice"],
            "meta": meta, "items": items, "totals": totals, "total": folio["total"],
            "payments": ([("Already paid", folio["paid"]), ("Due", folio["due"])]
                         if folio["paid"] else []),
            "qr": qr, "footer": seller.get("footer")}


# ---- Printing --------------------------------------------------------------

async def send_receipts(value: PrinterSettings, receipts: List[Dict[str, Any]],
                        copies: int, preview: bool = False) -> Dict[str, Any]:
    if preview:
        return {"paper_width": value.paper_width,
                "columns": thermal_printer.COLUMNS[value.paper_width],
                "receipts": [thermal_printer.render(r, value)[1] for r in receipts]}
    data = b"".join(thermal_printer.build(r, value) * copies for r in receipts)
    try:
        await asyncio.to_thread(thermal_printer.send, data, value)
    except PrinterError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"ok": True, "receipts": len(receipts), "copies": copies}


async def print_orders(db: AsyncSession, restaurant_id: int, order_ids: List[int],
                       user_id: Optional[int], preview: bool = False) -> Dict[str, Any]:
    """Official invoices for billed orders plus a provisional bill for the rest.

    The caller must already have checked that the user may see these orders.
    """
    value = await _configured(db, restaurant_id, preview)
    live = await invoicing.live_invoices_for_orders(db, order_ids)
    receipts = []
    for invoice_id in sorted(set(live.values())):
        inv = await invoicing.invoice_detail(db, restaurant_id, invoice_id)
        receipts.append(await _invoice_receipt(db, restaurant_id, inv))
    pending = [i for i in order_ids if i not in live]
    if pending:
        bill = await _unbilled_receipt(db, restaurant_id, pending, await _user_name(db, user_id))
        if bill:
            receipts.append(bill)
    if not receipts:
        raise HTTPException(409, "There is nothing to print.")
    return await send_receipts(value, receipts, value.copies, preview)


async def print_invoice(db: AsyncSession, restaurant_id: int, invoice_id: int,
                        preview: bool = False) -> Dict[str, Any]:
    value = await _configured(db, restaurant_id, preview)
    inv = await invoicing.invoice_detail(db, restaurant_id, invoice_id)
    return await send_receipts(value, [await _invoice_receipt(db, restaurant_id, inv)],
                               value.copies, preview)


async def print_folio(db: AsyncSession, restaurant_id: int, folio: Dict[str, Any],
                      user_id: Optional[int], preview: bool = False) -> Dict[str, Any]:
    """Room booking bill: the single invoice if it covers the stay, else a statement."""
    value = await _configured(db, restaurant_id, preview)
    if not folio["order_ids"]:
        raise HTTPException(409, "There is nothing to print.")
    live = await invoicing.live_invoices_for_orders(db, folio["order_ids"])
    if set(live) == set(folio["order_ids"]) and len(set(live.values())) == 1:
        inv = await invoicing.invoice_detail(db, restaurant_id, next(iter(live.values())))
        days = {x["order_id"]: d["label"] for d in folio["days"] for x in d["lines"]}
        for item in inv["items"]:
            item["day"] = days.get(item["order_id"])
        receipt = await _invoice_receipt(db, restaurant_id, inv)
    else:
        seller, rest = await _outlet(db, restaurant_id)
        vpa, payee = await payments.outlet_upi(db, rest)
        qr = None
        if vpa and payments.is_valid_vpa(vpa) and folio["due"] > 0:
            qr = payments.build_upi_uri(vpa, payee, folio["due"])
        receipt = _folio_receipt(folio, seller, await _user_name(db, user_id), qr)
    return await send_receipts(value, [receipt], value.copies, preview)


async def print_test(db: AsyncSession, restaurant_id: int,
                     value: PrinterSettings, preview: bool = False) -> Dict[str, Any]:
    """Sample receipt using unsaved settings, so they can be tried first."""
    seller, _ = await _outlet(db, restaurant_id)
    sample = {"seller": seller, "title": "TEST PRINT", "meta": [
                  f"{_when()}", f"Paper width: {value.paper_width} mm"],
              "items": [{"name": "Sample item", "hsn": "0902", "quantity": 1,
                         "unit_price": 265, "rate": 5, "amount": 265}],
              "totals": [("Gross", 265), ("Taxable value", 252.38), ("CGST", 6.31),
                         ("SGST", 6.31)],
              "total": 265, "payments": [("Paid by Cash", 265)], "footer": seller.get("footer")}
    return await send_receipts(value, [sample], 1, preview)
