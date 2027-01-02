"""Manager dashboard API.

Read-only order views and CSV export, plus session-level bill settlement,
table->zone and dish availability management. All endpoints are staff-guarded.
These are additive: they never merge or delete order records; settlement only
updates payment state for the selected customer session.
"""
from __future__ import annotations

import csv
import io
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services import entitlements, invoicing
from app.services.spreadsheet import csv_safe
from app.db import repository as repo
from app.routes.deps import get_db, require_staff, tenant_matches
from app.schemas import (
    ManagerOrder,
    ManagerSessionSettleRequest,
    ReceiptProfile,
    ReceiptProfileUpdate,
    RefundPolicy,
    RefundPolicyUpdate,
    SecurityEvent,
    SecurityStatus,
    TableUpsertRequest,
    TableZone,
    MenuAvailabilityUpdate,
    MenuItemUpsert,
    UpiInfo,
)
from app.services import billing, payments, security
from app.modules.rooms import repository as rooms_repo

router = APIRouter(prefix="/manager", tags=["manager"])


# ---- Admin setup prefill (single round-trip) ----------------------------

@router.get("/setup-data")
async def admin_setup_data(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Return UPI, payment mode, tables and menu in one response.

    The admin setup page previously made 4 separate API calls on load,
    each paying a full Supabase round-trip (~600 ms). This endpoint runs
    all queries against the same open connection and returns everything at
    once — reducing page-load latency from ~2.4 s to ~600 ms.

    _resolve_restaurant already fetches the full restaurants row (name,
    upi_vpa, upi_name, payment_mode) so we reuse that result directly
    instead of firing two more queries for the same columns.
    """
    import asyncio

    rest = await _resolve_restaurant(db, restaurant, _principal)
    rid = rest["id"]

    # Only two concurrent queries needed now — restaurant data comes from
    # the row already loaded by _resolve_restaurant above.
    tables_rows, menu_rows = await asyncio.gather(
        repo.list_tables(db, rid),
        repo.get_menu_items(db, rid),
    )

    tables = [
        {"table_number": r["table_number"], "zone": r["zone"]}
        for r in tables_rows
    ]

    items = [
        {
            "id":          r["id"],
            "name":        r["name"],
            "description": r["description"],
            "category":    r["category"] or "General",
            "department":  r.get("department") or r["category"] or "General",
            "price":       float(r["price"]) if r["price"] is not None else 0,
            "zone_prices": dict(r.get("zone_prices") or {}),
            "available":   bool(r.get("available", True)),
        }
        for r in menu_rows
    ]

    return {
        "restaurant":      restaurant,
        "restaurant_name": rest.get("name") or restaurant,
        "upi_vpa":         rest.get("upi_vpa")  or "",
        "upi_name":        rest.get("upi_name") or "",
        "payment_mode":    rest.get("payment_mode") or "prepaid",
        "tables":          tables,
        "menu_items":      items,
        "configured":      len(tables) > 0 and len(items) > 0,
    }


def _iso(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def _resolve_restaurant(db: AsyncSession, slug: str, principal: Dict[str, Any]):
    rest = await repo.get_restaurant_by_slug(db, slug)
    if rest is None:
        raise HTTPException(status_code=404, detail="Unknown restaurant.")
    if not tenant_matches(principal, rest["id"]):
        raise HTTPException(status_code=403, detail="Outlet is outside your tenant.")
    return rest


def _order_split(r: dict) -> Dict[str, Any]:
    """Per-kind breakdown for an order: the one stored when it was placed or
    last edited (so rate changes never alter past bills), else recomputed
    from its items for orders that predate the stored breakdown."""
    stored = r.get("tax_breakdown")
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            stored = None
    if isinstance(stored, dict) and all(k in stored for k in billing.KINDS):
        return stored
    return billing.summarize(r["items"] or [])


def _to_manager_order(r: dict) -> ManagerOrder:
    split = _order_split(r)
    return ManagerOrder(
        food=split["food"],
        beverage=split["beverage"],
        alcohol=split["alcohol"],
        id=r["id"],
        order_no=r["order_no"],
        session_id=r.get("session_id"),
        order_type=r.get("order_type", "dine_in"),
        table_number=r["table_number"],
        customer_name=r.get("customer_name"),
        zone=r.get("zone"),
        booking_id=r.get("booking_id"),
        booking_no=r.get("booking_no"),
        room_number=r.get("room_number"),
        invoice_number=r.get("invoice_number"),
        in_range=r.get("in_range", True),
        items=r["items"],
        subtotal=float(r["subtotal"]),
        tax=float(r["tax"]),
        total=float(r["total"]),
        currency=r["currency"] or settings.currency,
        status=r["status"],
        payment_status=r["payment_status"],
        created_at=_iso(r["created_at"]),
    )


@router.get("/orders", response_model=List[ManagerOrder])
async def manager_orders(
    restaurant: str = "demo",
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Orders for an outlet (newest first) with items, instructions, billing
    and zone. The current business day unless date_from/date_to are given, plus
    unpaid orders and orders of rooms still checked in. Optional filter: status."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    rows = await repo.list_manager_orders(
        db, rest["id"], status=status, date_from=date_from, date_to=date_to
    )
    orders = [_to_manager_order(r) for r in rows]
    open_invoiced = [o for o in orders if o.invoice_number and o.payment_status != "verified"]
    dues = await invoicing.amounts_due(db, rest["id"], {o.id: [o.id] for o in open_invoiced})
    for order in open_invoiced:
        due = dues[order.id]
        order.invoice_due = None if due is None else float(due)
    return orders


@router.get("/summary")
async def manager_summary(
    restaurant: str = "demo",
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Sales, collections and outstanding amount for the selected business days."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    return await repo.day_summary(db, rest["id"], date_from, date_to)
@router.post("/session/settle")
async def settle_manager_session(
    body: ManagerSessionSettleRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Mark every non-cancelled order in one staff-visible session paid.

    Orders stay separate for kitchen and audit purposes. This endpoint only
    applies the payment result to the session's open bill atomically from the
    manager's point of view.
    """
    rest = await _resolve_restaurant(db, body.restaurant, _principal)
    session_row = await repo.get_session_row(db, body.session_id)
    if session_row is None or session_row["restaurant_id"] != rest["id"]:
        raise HTTPException(status_code=404, detail="Session not found.")

    # No order can be added to this table until the settlement commits.
    await repo.lock_table(db, rest["id"], session_row["table_number"])
    due = [
        o["id"] for o in await repo.list_session_orders(db, body.session_id)
        if o.get("status") != "cancelled" and o.get("payment_status") != "verified"
    ]
    settled = await invoicing.settle_orders(db, rest["id"], due, body.payment_method, _principal)
    await repo.mark_session_paid(db, body.session_id, due)
    changed = len(due)
    closed = await repo.session_orders_all_served_and_paid(db, body.session_id)
    if closed:
        await repo.close_session_orders(db, body.session_id)
        await repo.end_session(db, body.session_id)
    return {
        "session_id": body.session_id,
        "payment_method": body.payment_method,
        "orders_marked_paid": changed,
        "closed": closed,
        "invoices": settled["invoices"] if settled else [],
    }


@router.get("/orders.csv")
async def manager_orders_csv(
    restaurant: str = "demo",
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Export the (filtered) order list as CSV, one row per line item so
    instructions are visible per dish."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    # Exports are that range's sales only, so no order is counted twice
    # across daily files.
    rows = await repo.list_manager_orders(
        db, rest["id"], status=status, date_from=date_from, date_to=date_to,
        include_carried=False,
    )

    buf = io.StringIO()
    writer = csv.writer(buf)

    def write(row):
        writer.writerow([csv_safe(v) for v in row])

    write(
        [
            "Order No", "Created", "Type", "Table", "Zone", "Customer",
            "Status", "Payment", "Item", "Qty", "Unit Price", "Line Total",
            "Instructions", "Order Subtotal", "Order Tax", "Order Total",
            "Currency", "Item Type",
            "Food Subtotal", "Food Tax", "Beverage Subtotal", "Beverage Tax",
            "Alcohol Subtotal", "Alcohol Tax",
        ]
    )
    for r in rows:
        items = r.get("items") or []
        created = _iso(r["created_at"])
        split = _order_split(r)
        split_cols = [
            f'{float((split.get(k) or {}).get(f, 0)):.2f}'
            for k in billing.KINDS
            for f in ("subtotal", "tax")
        ]
        if not items:
            write(
                [
                    r["order_no"], created, r.get("order_type", ""),
                    r["table_number"], r.get("zone") or "", r.get("customer_name") or "",
                    r["status"], r["payment_status"], "", "", "", "", "",
                    f'{float(r["subtotal"]):.2f}', f'{float(r["tax"]):.2f}',
                    f'{float(r["total"]):.2f}', r["currency"] or "", "",
                ] + split_cols
            )
            continue
        for it in items:
            write(
                [
                    r["order_no"], created, r.get("order_type", ""),
                    r["table_number"], r.get("zone") or "", r.get("customer_name") or "",
                    r["status"], r["payment_status"],
                    it.get("name", ""), it.get("quantity", ""),
                    it.get("price", ""), it.get("line_total", ""),
                    it.get("instructions", ""),
                    f'{float(r["subtotal"]):.2f}', f'{float(r["tax"]):.2f}',
                    f'{float(r["total"]):.2f}', r["currency"] or "",
                    it.get("item_type") or "food",
                ] + split_cols
            )

    buf.seek(0)
    fname = f"orders-{restaurant}.csv"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/rooms/checkout-alerts")
async def manager_room_checkout_alerts(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Open bookings whose checkout time has passed, with food balances."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    if not await entitlements.has_module(db, int(_principal["tenantId"]), "rooms"):
        return {"alerts": []}
    return {"alerts": await rooms_repo.checkout_alerts(db, rest["id"])}


# ---- Receipt payment configuration ----------------------------------------

@router.get("/payment-config", response_model=UpiInfo)
async def manager_payment_config(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Return the UPI payee stored on the restaurant row for receipts."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    vpa = str(rest.get("upi_vpa") or "").strip()
    name = str(rest.get("upi_name") or "").strip()
    return UpiInfo(
        restaurant=restaurant,
        upi_vpa=vpa or None,
        upi_name=name or None,
        configured=bool(vpa and name and payments.is_valid_vpa(vpa)),
    )


# ---- Receipt header profile ---------------------------------------------

@router.get("/receipt-profile", response_model=ReceiptProfile)
async def get_receipt_profile(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Return the outlet's printed-receipt header fields (shared across
    devices). Missing fields come back as empty strings."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    profile = await repo.get_receipt_profile(db, rest["id"])
    return ReceiptProfile(**{**ReceiptProfile().model_dump(), **profile})


@router.post("/receipt-profile", response_model=ReceiptProfile)
async def save_receipt_profile(
    body: ReceiptProfileUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Persist the receipt header fields for an outlet."""
    rest = await _resolve_restaurant(db, body.restaurant, _principal)
    profile = body.model_dump(exclude={"restaurant"})
    saved = await repo.set_receipt_profile(db, rest["id"], profile)
    return ReceiptProfile(**{**ReceiptProfile().model_dump(), **saved})


# ---- Security monitoring -------------------------------------------------

# Raise the alert flag when replay attempts in the window exceed this.
_REPLAY_ALERT_THRESHOLD = 3


@router.get("/security", response_model=SecurityStatus)
async def manager_security(
    restaurant: str = "demo",
    within_minutes: int = 60,
    limit: int = 50,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Recent security events + a poll-able anomaly signal for this outlet.

    Staff dashboards poll this to surface replay attempts (a session token used
    from a different device/UA than it was bound to) and alert when activity
    spikes past a threshold.
    """
    rest = await _resolve_restaurant(db, restaurant, _principal)
    recent = await security.count_recent_replays(
        db, rest["id"], within_minutes=within_minutes
    )
    events = await security.list_security_events(db, rest["id"], limit=limit)
    return SecurityStatus(
        recent_replay_attempts=recent,
        window_minutes=within_minutes,
        alert=recent >= _REPLAY_ALERT_THRESHOLD,
        events=[
            SecurityEvent(
                id=e["id"],
                event_type=e["event_type"],
                session_id=e.get("session_id"),
                table_number=e.get("table_number"),
                detail=e.get("detail") or {},
                client_ip=e.get("client_ip"),
                created_at=_iso(e["created_at"]),
            )
            for e in events
        ],
    )


# ---- Table -> zone management -------------------------------------------

@router.get("/tables", response_model=List[TableZone])
async def manager_tables(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    rest = await _resolve_restaurant(db, restaurant, _principal)
    rows = await repo.list_tables(db, rest["id"])
    return [
        TableZone(id=r["id"], table_number=r["table_number"], zone=r["zone"])
        for r in rows
    ]


@router.post("/tables", response_model=TableZone)
async def manager_upsert_table(
    body: TableUpsertRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    rest = await _resolve_restaurant(db, body.restaurant, _principal)
    row = await repo.upsert_table(
        db, rest["id"], body.table_number.strip(), body.zone.strip()
    )
    return TableZone(
        id=row["id"], table_number=row["table_number"], zone=row["zone"]
    )


# ---- Dish create / edit ---------------------------------------------------

def _item_fields(body: MenuItemUpsert) -> Dict[str, Any]:
    return {
        "name": " ".join(body.name.split()),
        "category": " ".join(body.category.split()),
        "department": " ".join(body.department.split()),
        "description": (body.description or "").strip() or None,
        "price": body.price,
    }


@router.post("/menu", status_code=201)
async def manager_create_item(
    body: MenuItemUpsert,
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Add one dish (with its department) without re-uploading the menu."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    fields = _item_fields(body)
    if not fields["name"] or not fields["category"] or not fields["department"]:
        raise HTTPException(status_code=422, detail="Name, category and department are required.")
    created = await repo.create_menu_item(
        db, rest["id"], fields, settings.currency
    )
    return {"id": created["id"], **fields}


@router.put("/menu/{item_id}")
async def manager_update_item(
    item_id: int,
    body: MenuItemUpsert,
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Edit a dish's name, category, department, description and base price."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    fields = _item_fields(body)
    if not fields["name"] or not fields["category"] or not fields["department"]:
        raise HTTPException(status_code=422, detail="Name, category and department are required.")
    updated = await repo.update_menu_item(db, rest["id"], item_id, fields)
    if updated is None:
        raise HTTPException(status_code=404, detail="Menu item not found.")
    return {"id": item_id, **fields}


# ---- Dish availability ---------------------------------------------------

@router.patch("/menu/{item_id}")
async def manager_set_availability(
    item_id: int,
    body: MenuAvailabilityUpdate,
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Live-toggle a dish's sold-out state without re-uploading the menu."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    updated = await repo.set_menu_item_available(
        db, rest["id"], item_id, body.available
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Menu item not found.")
    return {
        "id": updated["id"],
        "name": updated["name"],
        "available": bool(updated["available"]),
    }


# ---- Refund policy --------------------------------------------------------

@router.get("/refund-policy", response_model=RefundPolicy)
async def get_refund_policy_endpoint(
    restaurant: str = "demo",
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Return the restaurant's configured refund policy."""
    rest = await _resolve_restaurant(db, restaurant, _principal)
    policy = await repo.get_refund_policy(db, rest["id"])
    return RefundPolicy(**policy)


@router.post("/refund-policy", response_model=RefundPolicy)
async def set_refund_policy_endpoint(
    body: RefundPolicyUpdate,
    db: AsyncSession = Depends(get_db, scope="function"),
    _principal: Dict[str, Any] = Depends(require_staff),
):
    """Upsert the restaurant's refund policy (applies to item cancellations)."""
    rest = await _resolve_restaurant(db, body.restaurant, _principal)
    policy = {
        "mode": body.mode,
        "prepaid_full_refund": body.prepaid_full_refund,
        "postpaid_no_charge": body.postpaid_no_charge,
    }
    saved = await repo.set_refund_policy(db, rest["id"], policy, updated_by=_principal.get("userId"))
    return RefundPolicy(**saved)

