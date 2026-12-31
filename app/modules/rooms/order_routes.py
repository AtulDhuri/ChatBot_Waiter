"""Rooms v1 API: booking-level room-service food orders and separate bills."""
from __future__ import annotations

import json
from html import escape

from typing import Any, Dict, List, Optional
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.modules.rooms import repository as rooms_repo
from app.routes import invoice_routes
from app.routes.deps import get_db, require_staff
from app.services import billing, entitlements, invoicing, payments, tax_profile
from app.services.auth import audit

router = APIRouter(prefix="/rooms", tags=["rooms"])


class BookingCreate(BaseModel):
    booking_no: str = Field(min_length=1, max_length=64)
    guest_name: str = Field(min_length=1, max_length=120)
    phone: str = Field(default="", max_length=40)
    check_in: Optional[date] = None
    check_out: Optional[date] = None
    check_in_at: Optional[datetime] = None
    check_out_at: Optional[datetime] = None
    notes: str = Field(default="", max_length=500)
    rooms: List[str] = Field(default_factory=list)


class BookingUpdate(BaseModel):
    guest_name: Optional[str] = Field(default=None, max_length=120)
    phone: Optional[str] = Field(default=None, max_length=40)
    check_in: Optional[date] = None
    check_out: Optional[date] = None
    check_in_at: Optional[datetime] = None
    check_out_at: Optional[datetime] = None
    notes: Optional[str] = Field(default=None, max_length=500)
    status: Optional[str] = Field(default=None, pattern="^(OPEN|CLOSED|CANCELLED)$")
    rooms: Optional[List[str]] = None


class OrderItemIn(BaseModel):
    menu_item_id: int
    quantity: int = Field(default=1, ge=1, le=99)
    instructions: str = Field(default="", max_length=200)


class RoomOrderIn(BaseModel):
    room_number: str = Field(default="", max_length=32)
    items: List[OrderItemIn] = Field(min_length=1)


class RoomPayment(BaseModel):
    payment_method: str = Field(pattern="^(cash|upi|card)$")
    date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class CloseBooking(BaseModel):
    force: bool = False


def _require_rooms(principal: Dict[str, Any]) -> None:
    if principal.get("role") not in {"admin", "manager", "waiter"}:
        raise HTTPException(status_code=403, detail="Rooms access required.")


def _require_room_manager(principal: Dict[str, Any]) -> None:
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(
            status_code=403,
            detail="Only a manager can add or edit room bookings.",
        )


def _clean_text(value: Optional[str], limit: int = 500) -> Optional[str]:
    if value is None:
        return None
    value = " ".join(str(value).split())[:limit]
    return value or None


async def _booking_or_404(db: AsyncSession, restaurant_id: int, booking_no: str) -> Dict[str, Any]:
    booking = await rooms_repo.get_booking(db, restaurant_id, booking_no)
    if booking is None:
        raise HTTPException(status_code=404, detail="Booking not found.")
    return booking


@router.get("/bootstrap")
async def rooms_bootstrap(
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    return {
        "canManage": principal.get("role") in {"admin", "manager"},
        "bookings": await rooms_repo.list_bookings(db, rid),
        "lines": await rooms_repo.active_order_lines(db, rid),
        "menu": [
            {
                "id": int(row["id"]),
                "name": row["name"],
                "price": float(row["price"] or 0),
                "category": row.get("category") or "General",
                "available": bool(row.get("available", True)),
            }
            for row in await repo.get_menu_items(db, rid)
            if row.get("available", True)
        ],
    }


@router.get("/bookings")
async def list_bookings(
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    return {"bookings": await rooms_repo.list_bookings(db, rid)}


@router.post("/bookings", status_code=201)
async def create_booking(
    body: BookingCreate,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_room_manager(principal)
    rid = int(principal["outletId"])
    booking_no = " ".join(body.booking_no.split())[:64]
    existing = await rooms_repo.get_booking(db, rid, booking_no)
    if existing is not None:
        raise HTTPException(status_code=409, detail="Booking number already exists.")
    try:
        booking = await rooms_repo.create_booking(
            db,
            rid,
            booking_no=booking_no,
            guest_name=" ".join(body.guest_name.split())[:120],
            phone=_clean_text(body.phone, 40),
            check_in=body.check_in,
            check_out=body.check_out,
            check_in_at=body.check_in_at,
            check_out_at=body.check_out_at,
            notes=_clean_text(body.notes),
            rooms=body.rooms,
        )
    except Exception as exc:
        if "room_bookings_restaurant_id_booking_no_key" in str(exc):
            raise HTTPException(status_code=409, detail="Booking number already exists.") from exc
        raise
    await audit(db, "ROOM_BOOKING_CREATED", user_id=principal["userId"],
                tenant_id=principal["tenantId"], detail={"booking_no": booking_no})
    return booking


@router.get("/bookings/{booking_no}")
async def booking_detail(
    booking_no: str,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    booking = await _booking_or_404(db, rid, booking_no)
    return {
        "booking": booking,
        "orders": await rooms_repo.booking_orders(db, int(booking["id"])),
        "daily": await rooms_repo.booking_daily_bills(db, int(booking["id"]), settings.room_bill_timezone),
        "totals": await rooms_repo.booking_totals(db, int(booking["id"])),
    }


@router.patch("/bookings/{booking_no}")
async def update_booking(
    booking_no: str,
    body: BookingUpdate,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_room_manager(principal)
    rid = int(principal["outletId"])
    booking = await _booking_or_404(db, rid, booking_no)
    if body.status in {"CLOSED", "CANCELLED"} and body.status != booking["status"]:
        totals = await rooms_repo.booking_totals(db, int(booking["id"]))
        if totals["amount_due"] > 0:
            raise HTTPException(
                status_code=409,
                detail=f"Food bill has {totals['amount_due']:.2f} outstanding.",
            )
    await rooms_repo.update_booking(
        db,
        int(booking["id"]),
        guest_name=_clean_text(body.guest_name, 120),
        phone=_clean_text(body.phone, 40),
        check_in=body.check_in,
        check_out=body.check_out,
        check_in_at=body.check_in_at,
        check_out_at=body.check_out_at,
        notes=_clean_text(body.notes),
        status=body.status,
        rooms=body.rooms,
    )
    return {"ok": True}


@router.post("/bookings/{booking_no}/orders", status_code=201)
async def create_room_order(
    booking_no: str,
    body: RoomOrderIn,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    booking = await _booking_or_404(db, rid, booking_no)
    if booking["status"] != "OPEN":
        raise HTTPException(status_code=409, detail="Booking is not open.")
    if booking.get("checkout_overdue"):
        raise HTTPException(
            status_code=409,
            detail="Checkout time has passed for this booking. Settle the food bill before adding more items.",
        )
    room = " ".join(body.room_number.split())[:32] or (
        booking["rooms"][0] if booking["rooms"] else ""
    )
    if booking["rooms"] and room not in booking["rooms"]:
        raise HTTPException(status_code=422, detail="Room is not assigned to this booking.")
    if not room:
        raise HTTPException(status_code=422, detail="Room number is required.")

    menu_rows = await repo.get_menu_items(db, rid)
    menu_by_id = {int(row["id"]): row for row in menu_rows}
    cart: List[Dict[str, Any]] = []
    for line in body.items:
        row = menu_by_id.get(int(line.menu_item_id))
        if row is None:
            raise HTTPException(status_code=404, detail="Menu item not found.")
        if not row.get("available", True):
            raise HTTPException(status_code=409, detail=f"{row['name']} is unavailable.")
        cart.append({
            "menu_item_id": int(row["id"]),
            "name": row["name"],
            "price": float(row["price"] or 0),
            "quantity": int(line.quantity),
            "instructions": " ".join(line.instructions.split())[:200],
            "item_type": billing.classify_item(row.get("category"), row["name"]),
        })
    bill = billing.calculate_bill(cart, await tax_profile.rules_for(db, rid))
    for line, source in zip(bill["line_items"], cart):
        line["menu_item_id"] = source["menu_item_id"]
        line["item_type"] = source["item_type"]
    order = await repo.create_order(
        db,
        restaurant_id=rid,
        table_number=room,
        items=bill["line_items"],
        subtotal=bill["subtotal"],
        tax=bill["tax"],
        total=bill["total"],
        currency=bill["currency"],
        payment_status="unpaid",
        order_type="room_service",
        customer_name=booking["guest_name"],
        tax_breakdown={k: bill[k] for k in billing.KINDS},
    )
    await rooms_repo.attach_order(db, int(order["id"]), int(booking["id"]), room)
    await audit(db, "ROOM_ORDER_CREATED", user_id=principal["userId"],
                tenant_id=principal["tenantId"],
                detail={"booking_no": booking_no, "room": room, "order_id": order["id"]})
    return {
        "id": order["id"],
        "order_no": order["order_no"],
        "booking_id": booking["id"],
        "booking_no": booking["booking_no"],
        "room": room,
        "total": bill["total"],
    }


@router.get("/bookings/{booking_no}/bill")
async def booking_bill(
    booking_no: str,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    booking = await _booking_or_404(db, rid, booking_no)
    return {
        "booking": booking,
        "orders": await rooms_repo.booking_orders(db, int(booking["id"])),
        "daily": await rooms_repo.booking_daily_bills(db, int(booking["id"]), settings.room_bill_timezone),
        "totals": await rooms_repo.booking_totals(db, int(booking["id"])),
    }


@router.post("/bookings/{booking_no}/paid")
async def mark_booking_paid(
    booking_no: str,
    body: RoomPayment,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    booking = await _booking_or_404(db, rid, booking_no)
    order_ids = await rooms_repo.unpaid_order_ids(
        db,
        int(booking["id"]),
        day=body.date,
        timezone=settings.room_bill_timezone,
    )
    settled = await invoicing.settle_orders(db, rid, order_ids, body.payment_method, principal)
    await rooms_repo.mark_paid(db, order_ids)
    totals = await rooms_repo.booking_totals(db, int(booking["id"]))
    await audit(db, "ROOM_FOOD_PAID", user_id=principal["userId"],
                tenant_id=principal["tenantId"],
                detail={"booking_no": booking_no, "method": body.payment_method,
                        "date": body.date, "orders": order_ids,
                        "total": totals["paid_total"]})
    return {
        "ok": True,
        "orders": order_ids,
        "invoices": settled["invoices"] if settled else [],
        "totals": totals,
        "daily": await rooms_repo.booking_daily_bills(
            db, int(booking["id"]), settings.room_bill_timezone
        ),
    }


@router.post("/bookings/{booking_no}/close")
async def close_booking(
    booking_no: str,
    body: CloseBooking,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    booking = await _booking_or_404(db, rid, booking_no)
    totals = await rooms_repo.booking_totals(db, int(booking["id"]))
    if totals["amount_due"] > 0 and not body.force:
        raise HTTPException(
            status_code=409,
            detail=f"Food bill has {totals['amount_due']:.2f} outstanding.",
        )
    if body.force and principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(status_code=403, detail="Manager approval required.")
    await rooms_repo.update_booking(db, int(booking["id"]), status="CLOSED")
    await audit(db, "ROOM_BOOKING_CLOSED", user_id=principal["userId"],
                tenant_id=principal["tenantId"],
                detail={"booking_no": booking_no, "force": body.force,
                        "amount_due": totals["amount_due"]})
    return {"ok": True}


@router.get("/bookings/{booking_no}/receipt", response_class=HTMLResponse)
async def room_receipt(
    booking_no: str,
    db: AsyncSession = Depends(get_db),
    principal: Dict[str, Any] = Depends(require_staff),
):
    _require_rooms(principal)
    rid = int(principal["outletId"])
    booking = await _booking_or_404(db, rid, booking_no)
    daily = await rooms_repo.booking_daily_bills(
        db, int(booking["id"]), settings.room_bill_timezone
    )
    totals = await rooms_repo.booking_totals(db, int(booking["id"]))
    rest = await repo.get_restaurant_by_id(db, rid)
    live_ids = [o["id"] for day in daily for o in day["orders"] if o["status"] != "cancelled"]
    # Once billed, the guest gets the official invoice, not this statement.
    if await invoicing.live_invoices_for_orders(db, live_ids):
        return HTMLResponse(await invoice_routes.render_order_receipts(db, rid, live_ids))
    payee = (rest or {}).get("upi_name") or (rest or {}).get("name") or ""
    vpa = (rest or {}).get("upi_vpa") or ""
    upi = (
        payments.build_upi_uri(vpa, payee, totals["amount_due"])
        if vpa and payments.is_valid_vpa(vpa) and totals["amount_due"] > 0
        else ""
    )
    rows = ""
    for day in daily:
        label = (
            datetime.strptime(day["date"], "%Y-%m-%d").strftime("%d %b %Y")
            if day["date"] else "Unknown date"
        )
        rows += f"<tr class='day'><td colspan='5'><b>{label}</b></td></tr>"
        for order in day["orders"]:
            if order["status"] == "cancelled":
                continue
            rows += (
                f"<tr><td>{escape(order['order_no'])}</td>"
                f"<td>{escape(order.get('room_number') or '')}</td>"
                f"<td>{order['status']}</td><td>{order['payment_status']}</td>"
                f"<td style='text-align:right'>{float(order['total']):.2f}</td></tr>"
            )
        rows += (
            f"<tr class='daytotal'><td colspan='4'>{label} food total "
            f"(paid {day['paid_total']:.2f}, due {day['amount_due']:.2f})</td>"
            f"<td style='text-align:right'>{day['food_total']:.2f}</td></tr>"
        )
    qr = (
        f"<div id='qr'></div><script src='/qrcode.min.js'></script>"
        f"<script>new QRCode(document.getElementById('qr'),"
        f"{{text:{json.dumps(upi).replace('<', '\\u003c')},width:180,height:180}});</script>"
        if upi else ""
    )
    return f"""<!doctype html><html><head><meta charset='utf-8'>
    <title>Room food bill — Booking {escape(booking['booking_no'])}</title>
    <style>body{{font-family:Arial;max-width:640px;margin:24px auto;padding:0 16px}}
    table{{width:100%;border-collapse:collapse}}td,th{{padding:8px;border-bottom:1px solid #ddd;text-align:left}}
    .total{{font-size:22px;font-weight:bold;margin-top:16px}}#qr{{margin-top:16px}}
    .day td{{background:#eee;font-size:15px}}.daytotal td{{font-weight:bold;border-top:2px solid #333}}</style>
    </head><body>
    <h1>{escape((rest or {}).get('name') or '')}</h1>
    <h2>Room food statement (Provisional Bill)</h2>
    <p>Not a tax invoice.</p>
    <p>Booking ID: <b>{escape(booking['booking_no'])}</b><br>
    Guest: {escape(booking['guest_name'])}<br>
    Room Number: {escape(', '.join(booking['rooms']))}</p>
    <table><thead><tr><th>Order</th><th>Room</th><th>Status</th><th>Payment</th><th>Total</th></tr></thead>
    <tbody>{rows}</tbody></table>
    <div class='total'>Food total: {totals['food_total']:.2f}<br>
    Paid: {totals['paid_total']:.2f}<br>
    Amount due: {totals['amount_due']:.2f}</div>
    {qr}
    <script>window.addEventListener('load',function(){{window.print();}});</script>
    </body></html>"""
