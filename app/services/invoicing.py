"""Official invoices: numbering, finalization, payments, cancellation, credit notes.

Every function runs inside the caller's transaction and never commits, so a
failure or crash leaves neither a partial document nor a consumed number.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List, Optional, Sequence
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import repository as repo
from app.services import tax_profile as tp
from app.services.auth import audit
from app.services.tax_profile import TaxProfile, ZERO, money

_LOCK_SPACE = 7427
UNSPECIFIED_MODE = "unspecified"


def utcnow() -> datetime:
    """Clock used for issue and payment dates (tests replace it)."""
    return datetime.now(timezone.utc)


def local_now(profile: TaxProfile) -> datetime:
    return utcnow().astimezone(ZoneInfo(profile.timezone))


def fy_start_year(day: date) -> int:
    """Indian financial year: 1 April to 31 March."""
    return day.year if day.month >= 4 else day.year - 1


def financial_year(day: date) -> str:
    start = fy_start_year(day)
    return f"{start}-{(start + 1) % 100:02d}"


def fy_range(label: str) -> tuple[date, date]:
    try:
        start = int(label[:4])
        if financial_year(date(start, 4, 1)) != label:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(422, "Financial year must look like 2026-27.") from exc
    return date(start, 4, 1), date(start + 1, 3, 31)


def format_number(prefix: str, fy: str, number: int, width: int) -> str:
    """RES/26-27/000001."""
    if number >= 10 ** width:
        raise HTTPException(409, "This invoice series is full. Configure a new prefix.")
    return f"{prefix}/{fy[2:4]}-{fy[5:]}/{number:0{width}d}"


async def _lock_restaurant(db: AsyncSession, restaurant_id: int) -> None:
    await db.execute(text("SELECT pg_advisory_xact_lock(:space, :rid)"),
                     {"space": _LOCK_SPACE, "rid": restaurant_id})


async def _allocate(
    db: AsyncSession, restaurant_id: int, doc_type: str, prefix: str, fy: str, width: int
) -> str:
    number = (await db.execute(text("""
        INSERT INTO invoice_sequences (restaurant_id, doc_type, prefix, financial_year, next_number)
        VALUES (:rid, :doc, :prefix, :fy, 2)
        ON CONFLICT (restaurant_id, doc_type, prefix, financial_year)
            DO UPDATE SET next_number = invoice_sequences.next_number + 1
        RETURNING next_number - 1
    """), {"rid": restaurant_id, "doc": doc_type, "prefix": prefix, "fy": fy})).scalar_one()
    return format_number(prefix, fy, int(number), width)


async def set_next_number(
    db: AsyncSession, restaurant_id: int, profile: TaxProfile,
    doc_type: str, fy: str, next_number: int, actor: Dict[str, Any],
) -> str:
    """Start a series at a given number (migration from another billing system)."""
    fy_range(fy)
    prefix = profile.invoice_prefix if doc_type == "invoice" else profile.credit_note_prefix
    preview = format_number(prefix, fy, next_number, profile.number_width)
    await _lock_restaurant(db, restaurant_id)
    table, column = (("invoices", "invoice_number") if doc_type == "invoice"
                     else ("credit_notes", "credit_note_number"))
    used = (await db.execute(text(
        f"SELECT 1 FROM {table} WHERE restaurant_id = :rid AND {column} LIKE :like LIMIT 1"
    ), {"rid": restaurant_id, "like": preview.rsplit("/", 1)[0] + "/%"})).first()
    if used:
        raise HTTPException(409, "Documents have already been issued in this series and year.")
    previous = (await db.execute(text("""
        SELECT next_number FROM invoice_sequences WHERE restaurant_id = :rid
          AND doc_type = :doc AND prefix = :prefix AND financial_year = :fy
    """), {"rid": restaurant_id, "doc": doc_type, "prefix": prefix, "fy": fy})).scalar()
    await db.execute(text("""
        INSERT INTO invoice_sequences (restaurant_id, doc_type, prefix, financial_year, next_number)
        VALUES (:rid, :doc, :prefix, :fy, :next)
        ON CONFLICT (restaurant_id, doc_type, prefix, financial_year)
            DO UPDATE SET next_number = EXCLUDED.next_number
    """), {"rid": restaurant_id, "doc": doc_type, "prefix": prefix, "fy": fy, "next": next_number})
    await _audit(db, "INVOICE_SEQUENCE_SET", actor, {
        "doc_type": doc_type, "prefix": prefix, "financial_year": fy,
        "previous": previous, "next_number": next_number})
    return preview


async def _audit(db: AsyncSession, event: str, actor: Dict[str, Any], detail: Dict[str, Any]) -> None:
    await audit(db, event, user_id=actor.get("userId"), tenant_id=actor.get("tenantId"),
                detail=json.loads(json.dumps(detail, default=str)))


async def _actor_name(db: AsyncSession, actor: Dict[str, Any]) -> str:
    name = (await db.execute(text(
        "SELECT COALESCE(NULLIF(name, ''), username) FROM users WHERE id = :id"
    ), {"id": actor.get("userId")})).scalar()
    return name or f"user {actor.get('userId') or '-'}"


# ---- Calculation -----------------------------------------------------------

def apportion(total: Decimal, weights: Sequence[Decimal]) -> List[Decimal]:
    """Split ``total`` pro rata to ``weights`` in paise, losing nothing."""
    base = sum(weights, ZERO)
    if not weights or not base or not total:
        return [ZERO] * len(weights)
    paise = int(total * 100)
    exact = [Decimal(paise) * w / base for w in weights]
    parts = [int(e) for e in exact]
    order = sorted(range(len(parts)), key=lambda i: (parts[i] - exact[i], i))
    for i in order[: paise - sum(parts)]:
        parts[i] += 1
    return [(Decimal(p) / 100).quantize(tp.PAISA) for p in parts]


def compute(
    lines: Iterable[Dict[str, Any]], profile: TaxProfile, discount: Decimal = ZERO
) -> Dict[str, Any]:
    """Invoice lines, per-kind tax and totals for billable order lines."""
    out: List[Dict[str, Any]] = [dict(line) for line in lines]
    for line in out:
        line["gross"] = money(line["line_total"])
    gross = sum((l["gross"] for l in out), ZERO)
    discount = money(discount)
    if discount < 0 or discount > gross:
        raise HTTPException(422, "Discount must be between zero and the bill amount.")

    for line, share in zip(out, apportion(discount, [l["gross"] for l in out])):
        line["discount"] = share
        line["taxable"] = line["gross"] - share
        kind = line.get("item_type") if line.get("item_type") in tp.KINDS else "food"
        line["item_type"] = kind
        line["treatment"], line["rate"], line["hsn_sac"] = profile.treatment_for(kind)

    for kind in tp.KINDS:
        group = [l for l in out if l["item_type"] == kind]
        if not group:
            continue
        taxable = sum((l["taxable"] for l in group), ZERO)
        tax = tp.tax_on(taxable, group[0]["treatment"], group[0]["rate"])
        weights = [l["taxable"] for l in group]
        for key in ("cgst", "sgst", "igst", "other"):
            for line, share in zip(group, apportion(tax[key], weights)):
                line[key] = share
    for line in out:
        line["total"] = line["taxable"] + line["cgst"] + line["sgst"] + line["igst"] + line["other"]

    def add(key: str) -> Decimal:
        return sum((l[key] for l in out), ZERO)

    total = add("total")
    rounded = money(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP)) if profile.round_off else total
    return {
        "lines": out, "gross": gross, "discount": discount, "taxable": add("taxable"),
        "cgst": add("cgst"), "sgst": add("sgst"), "igst": add("igst"), "other": add("other"),
        "rounding": rounded - total, "total": rounded,
    }


def document_title(profile: TaxProfile, lines: List[Dict[str, Any]]) -> str:
    if profile.registration == "composition":
        return "Bill of Supply"
    if profile.registration == "unregistered":
        return "Invoice"
    treatments = {l["treatment"] for l in lines}
    if "taxable" not in treatments:
        return "Bill of Supply"
    return "Invoice-cum-Bill of Supply" if treatments & {"nil", "exempt"} else "Tax Invoice"


# ---- Reading ---------------------------------------------------------------

_BALANCE_SQL = """
    SELECT i.*,
           COALESCE(p.net_paid, 0) AS amount_received,
           COALESCE(c.credited, 0) AS credit_total,
           p.last_payment_date
    FROM invoices i
    LEFT JOIN LATERAL (
        SELECT SUM(CASE WHEN kind = 'payment' THEN amount ELSE -amount END) AS net_paid,
               MAX(payment_date) FILTER (WHERE kind = 'payment') AS last_payment_date
        FROM invoice_payments WHERE invoice_id = i.id
    ) p ON true
    LEFT JOIN LATERAL (
        SELECT SUM(total_amount) AS credited FROM credit_notes WHERE invoice_id = i.id
    ) c ON true
    WHERE i.restaurant_id = :rid
"""


def with_balance(row: Dict[str, Any]) -> Dict[str, Any]:
    inv = dict(row)
    received = money(inv["amount_received"])
    due = money(inv["total_amount"]) - money(inv["credit_total"]) - received
    if inv["status"] == "cancelled":
        inv["outstanding"] = inv["refund_due"] = ZERO
        inv["payment_status"] = "cancelled"
        return inv
    inv["outstanding"] = max(due, ZERO)
    inv["refund_due"] = max(-due, ZERO)
    inv["payment_status"] = (
        "refund_due" if due < 0 else "paid" if due == 0
        else "partial" if received > 0 else "unpaid"
    )
    return inv


async def list_invoices(
    db: AsyncSession, restaurant_id: int, where: str = "", params: Optional[Dict[str, Any]] = None,
    order_by: str = "i.issue_date, i.id",
) -> List[Dict[str, Any]]:
    """``where`` / ``order_by`` are fixed SQL from callers; values go in ``params``."""
    rows = (await db.execute(
        text(f"{_BALANCE_SQL} {where} ORDER BY {order_by}"),
        {"rid": restaurant_id, **(params or {})},
    )).mappings().all()
    return [with_balance(r) for r in rows]


async def get_invoice(db: AsyncSession, restaurant_id: int, invoice_id: int) -> Dict[str, Any]:
    rows = await list_invoices(db, restaurant_id, "AND i.id = :id", {"id": invoice_id})
    if not rows:
        raise HTTPException(404, "Invoice not found.")
    return rows[0]


async def invoice_detail(db: AsyncSession, restaurant_id: int, invoice_id: int) -> Dict[str, Any]:
    inv = await get_invoice(db, restaurant_id, invoice_id)

    async def rows(sql: str) -> List[Dict[str, Any]]:
        return [dict(r) for r in (await db.execute(text(sql), {"id": invoice_id})).mappings()]

    inv["items"] = await rows("SELECT * FROM invoice_items WHERE invoice_id = :id ORDER BY line_no")
    inv["payments"] = await rows("SELECT * FROM invoice_payments WHERE invoice_id = :id ORDER BY id")
    inv["credit_notes"] = await rows("SELECT * FROM credit_notes WHERE invoice_id = :id ORDER BY id")
    inv["order_ids"] = [r["order_id"] for r in await rows(
        "SELECT order_id FROM invoice_orders WHERE invoice_id = :id ORDER BY order_id")]
    return inv


async def live_invoices_for_orders(db: AsyncSession, order_ids: List[int]) -> Dict[int, int]:
    """order id -> id of the live invoice billing it."""
    if not order_ids:
        return {}
    rows = (await db.execute(text(
        "SELECT order_id, invoice_id FROM invoice_orders WHERE active AND order_id = ANY(:ids)"
    ), {"ids": order_ids})).all()
    return {int(r[0]): int(r[1]) for r in rows}


async def amounts_due(
    db: AsyncSession, restaurant_id: int, groups: Dict[Any, List[int]]
) -> Dict[Any, Optional[Decimal]]:
    """``amount_due`` for many groups of orders, in at most three queries."""
    ids = sorted({i for group in groups.values() for i in group})
    result: Dict[Any, Optional[Decimal]] = {key: None for key in groups}
    if not ids:
        return result
    live = await live_invoices_for_orders(db, ids)
    orders = {r[0]: r for r in (await db.execute(text(
        "SELECT id, total, payment_status FROM orders "
        "WHERE restaurant_id = :rid AND id = ANY(:ids) AND status <> 'cancelled'"
    ), {"rid": restaurant_id, "ids": ids})).all()}
    outstanding: Dict[int, Decimal] = {}
    if live:
        outstanding = {inv["id"]: inv["outstanding"] for inv in await list_invoices(
            db, restaurant_id, "AND i.id = ANY(:ids)", {"ids": sorted(set(live.values()))})}
    for key, group in groups.items():
        if not group:
            continue
        rows = [orders[i] for i in set(group) if i in orders]
        invoiced = {live[i] for i in group if i in live}
        if not invoiced and all(r[2] != "verified" for r in rows):
            continue
        due = sum((money(r[1]) for r in rows if r[0] not in live and r[2] != "verified"), ZERO)
        for invoice_id in {live[r[0]] for r in rows if r[0] in live}:
            due += outstanding[invoice_id]
        result[key] = due
    return result
async def amount_due(
    db: AsyncSession, restaurant_id: int, order_ids: List[int]
) -> Optional[Decimal]:
    """What "Paid" would collect for these orders, for screens to show.
    None when nothing is invoiced or already paid, so the caller's own total
    stands. Mirrors ``settle_orders``: the outstanding amount of each live
    invoice, plus unpaid orders that have no invoice yet.
    """
    return (await amounts_due(db, restaurant_id, {0: order_ids}))[0]


async def _load_orders(db: AsyncSession, restaurant_id: int, order_ids: List[int], lock: bool):
    rows = (await db.execute(text(f"""
        SELECT o.id, o.order_type, o.table_number, o.customer_name, o.session_id,
               o.payment_status, o.currency, o.room_number,
               rb.booking_no, rb.guest_name, rb.phone
        FROM orders o LEFT JOIN room_bookings rb ON rb.id = o.booking_id
        WHERE o.restaurant_id = :rid AND o.id = ANY(:ids)
        ORDER BY o.id {'FOR NO KEY UPDATE OF o' if lock else ''}
    """), {"rid": restaurant_id, "ids": order_ids})).mappings().all()
    if len(rows) != len(order_ids):
        raise HTTPException(404, "Order not found.")
    return [dict(r) for r in rows]


async def _billable_lines(db: AsyncSession, order_ids: List[int]) -> List[Dict[str, Any]]:
    rows = (await db.execute(text("""
        SELECT id AS order_item_id, order_id, name AS description, quantity,
               price AS unit_price, line_total, item_type
        FROM order_items WHERE order_id = ANY(:ids) AND status <> 'cancelled'
        ORDER BY order_id, serve_order NULLS LAST, id
    """), {"ids": order_ids})).mappings().all()
    return [dict(r) for r in rows]


def _customer_defaults(orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    first = orders[0]
    room = next((o for o in orders if o["order_type"] == "room_service"), None)
    if room:
        return {"customer_type": "room_guest", "customer_name": room["guest_name"] or room["customer_name"],
                "room_number": room["room_number"], "booking_reference": room["booking_no"],
                "contact_number": room["phone"]}
    if first["order_type"] == "takeaway":
        return {"customer_type": "takeaway", "customer_name": first["customer_name"]}
    return {"customer_type": "dine_in", "customer_name": first["customer_name"]}


async def draft(
    db: AsyncSession, restaurant_id: int, profile: TaxProfile,
    order_ids: List[int], discount: Decimal = ZERO,
) -> Dict[str, Any]:
    """Provisional bill: computed on demand, stored nowhere, consumes no number."""
    ids = sorted(set(order_ids))
    orders = await _load_orders(db, restaurant_id, ids, lock=False)
    lines = await _billable_lines(db, ids)
    if not lines:
        raise HTTPException(409, "There is nothing to bill.")
    bill = compute(lines, profile, discount)
    return {**bill, "title": "Provisional Bill", "order_ids": ids,
            "customer": _customer_defaults(orders), "currency": orders[0]["currency"]}


# ---- Finalization ----------------------------------------------------------

_CUSTOMER_FIELDS = (
    "customer_type", "customer_name", "customer_gstin", "customer_address",
    "contact_number", "room_number", "booking_reference", "notes",
)


async def finalize(
    db: AsyncSession,
    restaurant_id: int,
    profile: TaxProfile,
    order_ids: List[int],
    *,
    actor: Dict[str, Any],
    idempotency_key: str,
    customer: Optional[Dict[str, Any]] = None,
    discount: Decimal = ZERO,
    payments: Sequence[Dict[str, Any]] = (),
    pay_in_full_mode: Optional[str] = None,
    release_table: bool = False,
) -> Dict[str, Any]:
    """Issue one official invoice for ``order_ids``.

    ``payments`` records money taken now; ``pay_in_full_mode`` records the
    whole total (used by the existing "Paid" buttons). Neither: pay later.
    """
    ids = sorted(set(order_ids))
    if not ids:
        raise HTTPException(422, "Select at least one order.")
    customer = {k: v for k, v in (customer or {}).items() if k in _CUSTOMER_FIELDS and v}
    discount = money(discount)
    request_hash = hashlib.sha256(json.dumps(
        [ids, customer, str(discount), list(payments)], sort_keys=True, default=str
    ).encode()).hexdigest()

    await _lock_restaurant(db, restaurant_id)
    existing = (await db.execute(text(
        "SELECT id, request_hash FROM invoices WHERE restaurant_id = :rid AND idempotency_key = :key"
    ), {"rid": restaurant_id, "key": idempotency_key})).first()
    if existing:
        if existing[1] != request_hash:
            raise HTTPException(409, "This request key was already used for a different bill.")
        return await invoice_detail(db, restaurant_id, existing[0])

    orders = await _load_orders(db, restaurant_id, ids, lock=True)
    taken = await live_invoices_for_orders(db, ids)
    if taken:
        number = (await get_invoice(db, restaurant_id, next(iter(taken.values()))))["invoice_number"]
        raise HTTPException(409, f"Already billed on invoice {number}.")
    if (pay_in_full_mode is None and not payments
            and any(o["payment_status"] == "verified" for o in orders)):
        raise HTTPException(409, "An order is already marked paid. Record how it was paid.")
    # A room booking's unpaid food goes on one invoice, never order by order.
    left_out = (await db.execute(text("""
        SELECT count(*) FROM orders o
         WHERE o.restaurant_id = :rid AND o.id <> ALL(:ids)
           AND o.booking_id IN (SELECT booking_id FROM orders WHERE id = ANY(:ids))
           AND o.status <> 'cancelled' AND o.payment_status <> 'verified'
           AND NOT EXISTS (SELECT 1 FROM invoice_orders io WHERE io.order_id = o.id AND io.active)
           AND EXISTS (SELECT 1 FROM order_items i WHERE i.order_id = o.id AND i.status <> 'cancelled')
    """), {"rid": restaurant_id, "ids": ids})).scalar_one()
    if left_out:
        raise HTTPException(409, "Room food is billed once for the whole booking. "
                                 "Use Mark booking PAID or include all of its orders.")
    lines = await _billable_lines(db, ids)
    if not lines:
        raise HTTPException(409, "There is nothing to bill.")
    bill = compute(lines, profile, discount)

    details = {**_customer_defaults(orders), **customer}
    gstin = (details.get("customer_gstin") or "").strip().upper()
    if gstin:
        if not tp.valid_gstin(gstin):
            raise HTTPException(422, "Customer GSTIN is not valid.")
        if not details.get("customer_name") or not details.get("customer_address"):
            raise HTTPException(422, "A GSTIN invoice needs the customer's name and address.")
    details["customer_gstin"] = gstin or None
    # Rule 46(e): a taxable invoice of Rs 50,000+ to an unregistered buyer
    # must carry the buyer's name and address.
    if (not gstin and bill["taxable"] >= 50000
            and not (details.get("customer_name") and details.get("customer_address"))):
        raise HTTPException(422, "Bills of Rs 50,000 or more need the customer's name and address.")

    now = local_now(profile)
    fy = financial_year(now.date())
    number = await _allocate(
        db, restaurant_id, "invoice", profile.invoice_prefix, fy, profile.number_width)
    receipt = await repo.get_receipt_profile(db, restaurant_id)
    rest = await repo.get_restaurant_by_id(db, restaurant_id)
    seller = {
        "name": receipt.get("name") or rest["name"],
        "legal_name": profile.legal_name, "address": profile.address,
        "gstin": profile.gstin, "registration": profile.registration,
        "state_code": profile.gstin[:2], "timezone": profile.timezone,
        "phone": receipt.get("phone") or "", "fssai": receipt.get("fssai") or "",
        "footer": receipt.get("footer") or "",
    }
    invoice_id = (await db.execute(text("""
        INSERT INTO invoices
            (restaurant_id, invoice_number, financial_year, issue_date, issued_at, document_title,
             customer_type, customer_name, customer_gstin, customer_address, contact_number,
             room_number, booking_reference, notes, table_number, seller, currency,
             gross_amount, discount_amount, taxable_amount, cgst_amount, sgst_amount,
             igst_amount, other_tax_amount, rounding_amount, total_amount,
             idempotency_key, request_hash, created_by)
        VALUES
            (:rid, :number, :fy, :day, :at, :title,
             :customer_type, :customer_name, :customer_gstin, :customer_address, :contact_number,
             :room_number, :booking_reference, :notes, :table_number, CAST(:seller AS JSONB), :currency,
             :gross, :discount, :taxable, :cgst, :sgst,
             :igst, :other, :rounding, :total,
             :key, :hash, :by)
        RETURNING id
    """), {
        **{f: details.get(f) for f in _CUSTOMER_FIELDS},
        **{k: bill[k] for k in ("gross", "discount", "taxable", "cgst", "sgst", "igst",
                                "other", "rounding", "total")},
        "rid": restaurant_id, "number": number, "fy": fy, "day": now.date(), "at": now,
        "title": document_title(profile, bill["lines"]),
        "table_number": orders[0]["table_number"] if orders[0]["order_type"] == "dine_in" else None,
        "seller": json.dumps(seller), "currency": orders[0]["currency"] or settings.currency,
        "key": idempotency_key, "hash": request_hash, "by": actor.get("userId"),
    })).scalar_one()

    await db.execute(text("""
        INSERT INTO invoice_items
            (invoice_id, line_no, order_id, order_item_id, description, item_type, hsn_sac,
             quantity, unit_price, gross_amount, discount_amount, taxable_amount, tax_treatment,
             tax_rate, cgst_amount, sgst_amount, igst_amount, other_tax_amount, total_amount)
        VALUES
            (:invoice_id, :line_no, :order_id, :order_item_id, :description, :item_type, :hsn_sac,
             :quantity, :unit_price, :gross, :discount, :taxable, :treatment,
             :rate, :cgst, :sgst, :igst, :other, :total)
    """), [{**line, "invoice_id": invoice_id, "line_no": n}
           for n, line in enumerate(bill["lines"], start=1)])
    await db.execute(text(
        "INSERT INTO invoice_orders (invoice_id, order_id) VALUES (:inv, :oid)"
    ), [{"inv": invoice_id, "oid": oid} for oid in ids])
    await _audit(db, "INVOICE_ISSUED", actor, {
        "invoice_id": invoice_id, "number": number, "orders": ids,
        "total": bill["total"], "discount": discount})

    if pay_in_full_mode is not None and bill["total"] > 0:
        payments = [{"amount": bill["total"], "mode": pay_in_full_mode}]
    for index, payment in enumerate(payments):
        await record_payment(
            db, restaurant_id, profile, invoice_id, amount=payment["amount"],
            mode=payment["mode"], reference=payment.get("reference"), actor=actor,
            idempotency_key=f"{idempotency_key}:{index}")
    await sync_orders(db, restaurant_id, invoice_id)

    if release_table:
        await db.execute(text(
            "UPDATE orders SET closed_at = now() WHERE id = ANY(:ids) "
            "AND status = 'served' AND closed_at IS NULL"
        ), {"ids": ids})
        for session_id in {o["session_id"] for o in orders if o["session_id"]}:
            if await repo.session_orders_all_served(db, session_id):
                await repo.end_session(db, session_id)
    return await invoice_detail(db, restaurant_id, invoice_id)


async def sync_orders(db: AsyncSession, restaurant_id: int, invoice_id: int) -> None:
    """Mirror the invoice balance onto the order flags the other screens read."""
    inv = await get_invoice(db, restaurant_id, invoice_id)
    settled = inv["status"] == "issued" and inv["outstanding"] == 0
    linked = "id IN (SELECT order_id FROM invoice_orders WHERE invoice_id = :inv)"
    if not settled:
        await db.execute(text(
            f"UPDATE orders SET payment_status = 'unpaid', updated_at = now() "
            f"WHERE {linked} AND payment_status = 'verified'"), {"inv": invoice_id})
        return
    sessions = (await db.execute(text(
        f"UPDATE orders SET payment_status = 'verified', updated_at = now() "
        f"WHERE {linked} AND status <> 'cancelled' RETURNING session_id"
    ), {"inv": invoice_id})).scalars().all()
    for session_id in {s for s in sessions if s}:
        if await repo.session_orders_all_served_and_paid(db, session_id):
            await repo.close_session_orders(db, session_id)
            await repo.end_session(db, session_id)


# ---- Payments --------------------------------------------------------------

async def record_payment(
    db: AsyncSession,
    restaurant_id: int,
    profile: TaxProfile,
    invoice_id: int,
    *,
    amount: Any,
    mode: str,
    actor: Dict[str, Any],
    idempotency_key: str,
    kind: str = "payment",
    reference: Optional[str] = None,
    reason: Optional[str] = None,
    reverses_payment_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Record a payment, refund or reversal against an issued invoice."""
    await db.execute(text(
        "SELECT id FROM invoices WHERE id = :id AND restaurant_id = :rid FOR UPDATE"
    ), {"id": invoice_id, "rid": restaurant_id})
    inv = await get_invoice(db, restaurant_id, invoice_id)

    original = None
    if kind == "reversal":
        original = (await db.execute(text(
            "SELECT * FROM invoice_payments WHERE id = :id AND invoice_id = :inv AND kind = 'payment'"
        ), {"id": reverses_payment_id, "inv": invoice_id})).mappings().first()
        if not original:
            raise HTTPException(404, "Payment not found.")
        amount, mode = original["amount"], original["mode"]
    amount = money(amount)

    previous = (await db.execute(text(
        "SELECT invoice_id, kind, amount FROM invoice_payments "
        "WHERE restaurant_id = :rid AND idempotency_key = :key"
    ), {"rid": restaurant_id, "key": idempotency_key})).first()
    if previous:
        if (previous[0], previous[1], money(previous[2])) != (invoice_id, kind, amount):
            raise HTTPException(409, "This request key was already used for a different payment.")
        return inv

    mode = (mode or "").strip().lower()
    if mode not in profile.payment_modes and mode != UNSPECIFIED_MODE:
        raise HTTPException(422, f"Unknown payment mode. Use one of: {', '.join(profile.payment_modes)}.")
    if inv["status"] != "issued":
        raise HTTPException(409, "The invoice is cancelled.")
    if amount <= 0:
        raise HTTPException(422, "Amount must be above zero.")
    if kind == "payment" and amount > inv["outstanding"]:
        raise HTTPException(409, f"Amount exceeds the outstanding {inv['outstanding']}.")
    if kind != "payment":
        if not (reason or "").strip():
            raise HTTPException(422, "A reason is required.")
        if amount > money(inv["amount_received"]):
            raise HTTPException(409, "Amount exceeds the money received on this invoice.")
        if kind == "reversal" and (await db.execute(text(
            "SELECT 1 FROM invoice_payments WHERE reverses_payment_id = :id"
        ), {"id": reverses_payment_id})).first():
            raise HTTPException(409, "That payment is already reversed.")

    now = local_now(profile)
    await db.execute(text("""
        INSERT INTO invoice_payments
            (restaurant_id, invoice_id, kind, amount, mode, reference, reason, paid_at,
             payment_date, collected_by, collected_by_name, reverses_payment_id, idempotency_key)
        VALUES (:rid, :inv, :kind, :amount, :mode, :ref, :reason, :at,
                :day, :by, :by_name, :rev, :key)
    """), {
        "rid": restaurant_id, "inv": invoice_id, "kind": kind, "amount": amount, "mode": mode,
        "ref": (reference or "").strip()[:80] or None, "reason": (reason or "").strip()[:300] or None,
        "at": now, "day": now.date(), "by": actor.get("userId"),
        "by_name": await _actor_name(db, actor),
        "rev": reverses_payment_id, "key": idempotency_key,
    })
    await _audit(db, f"INVOICE_{kind.upper()}", actor,
                 {"invoice_id": invoice_id, "amount": amount, "mode": mode, "reason": reason})
    await sync_orders(db, restaurant_id, invoice_id)
    return await get_invoice(db, restaurant_id, invoice_id)


async def settle_orders(
    db: AsyncSession, restaurant_id: int, order_ids: List[int], mode: str,
    actor: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Called by the existing "Paid" actions once invoicing is enabled.

    Collects what is outstanding on live invoices and invoices the rest, in the
    caller's transaction. Returns None when invoicing is off.
    """
    profile = await tp.rules_for(db, restaurant_id)
    if profile is None or not order_ids:
        return None
    mode = (mode or "").strip().lower() or UNSPECIFIED_MODE
    if mode not in profile.payment_modes and mode != UNSPECIFIED_MODE:
        mode = "other"
    await _lock_restaurant(db, restaurant_id)
    live = await live_invoices_for_orders(db, order_ids)
    numbers: List[str] = []
    collected = ZERO
    for invoice_id in sorted(set(live.values())):
        inv = await get_invoice(db, restaurant_id, invoice_id)
        if inv["outstanding"] > 0:
            await record_payment(
                db, restaurant_id, profile, invoice_id, amount=inv["outstanding"],
                mode=mode, actor=actor, idempotency_key=f"settle:{uuid.uuid4()}")
            collected += inv["outstanding"]
            numbers.append(inv["invoice_number"])
    pending = [i for i in sorted(set(order_ids)) if i not in live]
    billable = sorted({l["order_id"] for l in await _billable_lines(db, pending)}) if pending else []
    if billable:
        inv = await finalize(
            db, restaurant_id, profile, billable, actor=actor,
            idempotency_key=f"settle:{uuid.uuid4()}", pay_in_full_mode=mode)
        collected += money(inv["total_amount"])
        numbers.append(inv["invoice_number"])
    return {"invoices": numbers, "collected": collected}


# ---- Cancellation and credit notes -----------------------------------------

async def _lock_invoice(db: AsyncSession, restaurant_id: int, invoice_id: int) -> Dict[str, Any]:
    await _lock_restaurant(db, restaurant_id)
    await db.execute(text(
        "SELECT id FROM invoices WHERE id = :id AND restaurant_id = :rid FOR UPDATE"
    ), {"id": invoice_id, "rid": restaurant_id})
    return await get_invoice(db, restaurant_id, invoice_id)


async def cancel_invoice(
    db: AsyncSession, restaurant_id: int, profile: TaxProfile, invoice_id: int,
    reason: str, actor: Dict[str, Any],
) -> Dict[str, Any]:
    """Void an invoice issued in error. The number stays used forever."""
    inv = await _lock_invoice(db, restaurant_id, invoice_id)
    if inv["status"] == "cancelled":
        return inv
    today = local_now(profile).date()
    if (today.year, today.month) != (inv["issue_date"].year, inv["issue_date"].month):
        raise HTTPException(409, "The invoice month has closed. Issue a credit note instead.")
    if money(inv["amount_received"]) != 0:
        raise HTTPException(409, "Refund or reverse the payments before cancelling.")
    if money(inv["credit_total"]) != 0:
        raise HTTPException(409, "This invoice has a credit note and cannot be cancelled.")
    if not reason.strip():
        raise HTTPException(422, "A cancellation reason is required.")
    await db.execute(text("""
        UPDATE invoices SET status = 'cancelled', cancelled_at = :at, cancelled_by = :by,
               cancelled_by_name = :by_name, cancel_reason = :reason
        WHERE id = :id
    """), {"at": utcnow(), "by": actor.get("userId"), "by_name": await _actor_name(db, actor),
           "reason": reason.strip()[:300], "id": invoice_id})
    await sync_orders(db, restaurant_id, invoice_id)
    await db.execute(text("UPDATE invoice_orders SET active = false WHERE invoice_id = :id"),
                     {"id": invoice_id})
    await _audit(db, "INVOICE_CANCELLED", actor, {
        "invoice_id": invoice_id, "number": inv["invoice_number"], "reason": reason})
    return await get_invoice(db, restaurant_id, invoice_id)


_PARTS = ("taxable", "cgst", "sgst", "igst", "other", "total")


async def _group_sums(db: AsyncSession, table: str, where: str, invoice_id: int):
    rows = (await db.execute(text(f"""
        SELECT tax_treatment, tax_rate, SUM(taxable_amount) AS taxable, SUM(cgst_amount) AS cgst,
               SUM(sgst_amount) AS sgst, SUM(igst_amount) AS igst,
               SUM(other_tax_amount) AS other, SUM(total_amount) AS total
        FROM {table} WHERE {where} GROUP BY tax_treatment, tax_rate
    """), {"id": invoice_id})).mappings().all()
    return {(r["tax_treatment"], r["tax_rate"]): {p: money(r[p]) for p in _PARTS} for r in rows}


async def create_credit_note(
    db: AsyncSession, restaurant_id: int, profile: TaxProfile, invoice_id: int,
    *, reason: str, actor: Dict[str, Any], idempotency_key: str, amount: Any = None,
) -> Dict[str, Any]:
    """Credit ``amount`` (tax inclusive) against an invoice; None credits the rest."""
    inv = await _lock_invoice(db, restaurant_id, invoice_id)
    previous = (await db.execute(text(
        "SELECT * FROM credit_notes WHERE restaurant_id = :rid AND idempotency_key = :key"
    ), {"rid": restaurant_id, "key": idempotency_key})).mappings().first()
    if previous:
        if previous["invoice_id"] != invoice_id or (
                amount is not None and money(amount) != money(previous["total_amount"])):
            raise HTTPException(409, "This request key was already used for a different credit note.")
        return dict(previous)
    if inv["status"] != "issued":
        raise HTTPException(409, "The invoice is cancelled.")
    if not reason.strip():
        raise HTTPException(422, "A reason is required.")

    remaining_total = money(inv["total_amount"]) - money(inv["credit_total"])
    amount = remaining_total if amount is None else money(amount)
    if amount <= 0 or amount > remaining_total:
        raise HTTPException(409, f"Credit must be above zero and at most {remaining_total}.")

    remaining = await _group_sums(db, "invoice_items", "invoice_id = :id", invoice_id)
    used = await _group_sums(
        db, "credit_note_lines",
        "credit_note_id IN (SELECT id FROM credit_notes WHERE invoice_id = :id)", invoice_id)
    for key, parts in used.items():
        for p in _PARTS:
            remaining[key][p] -= parts[p]

    keys = sorted(remaining)
    lines: List[Dict[str, Any]] = []
    if amount == remaining_total:
        lines = [{"treatment": k[0], "rate": k[1], **remaining[k]} for k in keys]
    else:
        available = [max(remaining[k]["total"], ZERO) for k in keys]
        shares = apportion(min(amount, sum(available, ZERO)), available)
        for key, share in zip(keys, shares):
            treatment, rate = key
            line = {"treatment": treatment, "rate": rate, "cgst": ZERO, "sgst": ZERO,
                    "igst": ZERO, "other": ZERO, "total": share}
            if treatment == "taxable":
                base = money(share * 100 / (100 + rate))
                line["cgst"] = line["sgst"] = money(base * rate / 200)
            elif treatment == "non_gst":
                line["other"] = share - money(share * 100 / (100 + rate))
            line["taxable"] = share - line["cgst"] - line["sgst"] - line["other"]
            lines.append(line)
    lines = [l for l in lines if any(l[p] for p in _PARTS)]
    sums = {p: sum((l[p] for l in lines), ZERO) for p in _PARTS}

    now = local_now(profile)
    number = await _allocate(db, restaurant_id, "credit_note", profile.credit_note_prefix,
                             financial_year(now.date()), profile.number_width)
    deadline = date(fy_start_year(inv["issue_date"]) + 1, 11, 30)
    note = dict((await db.execute(text("""
        INSERT INTO credit_notes
            (restaurant_id, invoice_id, credit_note_number, financial_year, issue_date, issued_at,
             reason, taxable_amount, cgst_amount, sgst_amount, igst_amount, other_tax_amount,
             rounding_amount, total_amount, tax_adjustable, idempotency_key,
             created_by, created_by_name)
        VALUES (:rid, :inv, :number, :fy, :day, :at, :reason, :taxable, :cgst, :sgst, :igst,
                :other, :rounding, :total, :adjustable, :key, :by, :by_name)
        RETURNING *
    """), {
        **{p: sums[p] for p in _PARTS if p != "total"},
        "rid": restaurant_id, "inv": invoice_id, "number": number,
        "fy": financial_year(now.date()), "day": now.date(), "at": now,
        "reason": reason.strip()[:300], "rounding": amount - sums["total"], "total": amount,
        "adjustable": now.date() <= deadline, "key": idempotency_key,
        "by": actor.get("userId"), "by_name": await _actor_name(db, actor),
    })).mappings().one())
    await db.execute(text("""
        INSERT INTO credit_note_lines
            (credit_note_id, tax_treatment, tax_rate, taxable_amount, cgst_amount,
             sgst_amount, igst_amount, other_tax_amount, total_amount)
        VALUES (:note, :treatment, :rate, :taxable, :cgst, :sgst, :igst, :other, :total)
    """), [{**line, "note": note["id"]} for line in lines])
    await sync_orders(db, restaurant_id, invoice_id)
    await _audit(db, "CREDIT_NOTE_ISSUED", actor, {
        "invoice_id": invoice_id, "number": number, "total": amount, "reason": reason})
    return note


# ---- Guards ----------------------------------------------------------------

async def ensure_not_invoiced(db: AsyncSession, order_id: int) -> None:
    """Refuse edits that would make an order disagree with its invoice."""
    number = (await db.execute(text("""
        SELECT i.invoice_number FROM invoice_orders io JOIN invoices i ON i.id = io.invoice_id
        WHERE io.order_id = :oid AND io.active
    """), {"oid": order_id})).scalar()
    if number:
        raise HTTPException(
            409, f"This order is on invoice {number}. Cancel the invoice or issue a credit note.")
