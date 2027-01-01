"""/invoicing: tax configuration, invoices, payments, credit notes, CA reports.

Admin and manager only. The outlet always comes from the signed-in user, never
from the request.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.routes.deps import get_db, require_staff
from app.services import (ca_reports, invoice_render, invoicing, receipt_printing, spreadsheet,
                          tax_profile as tp, thermal_printer)
from app.services.auth import audit

router = APIRouter(prefix="/invoicing", tags=["invoicing"])


def manager_principal(principal: Dict[str, Any] = Depends(require_staff)) -> Dict[str, Any]:
    if principal.get("role") not in {"admin", "manager"}:
        raise HTTPException(403, "Manager access required.")
    return principal


def admin_principal(principal: Dict[str, Any] = Depends(require_staff)) -> Dict[str, Any]:
    if principal.get("role") != "admin":
        raise HTTPException(403, "Administrator access required.")
    return principal


def _rid(principal: Dict[str, Any]) -> int:
    return int(principal["outletId"])


async def _profile(db: AsyncSession, principal: Dict[str, Any]) -> tp.TaxProfile:
    profile = await tp.load(db, _rid(principal))
    if profile is None:
        raise HTTPException(409, "Save the tax configuration first.")
    return profile


async def _enabled_profile(db: AsyncSession, principal: Dict[str, Any]) -> tp.TaxProfile:
    profile = await _profile(db, principal)
    if not profile.enabled:
        raise HTTPException(409, "Invoicing is switched off.")
    return profile


# ---- Configuration ---------------------------------------------------------

@router.get("/config")
async def get_settings(db: AsyncSession = Depends(get_db, scope="function"),
                       principal: Dict[str, Any] = Depends(manager_principal)):
    profile = await tp.load(db, _rid(principal))
    sequences = (await db.execute(text(
        "SELECT doc_type, prefix, financial_year, next_number FROM invoice_sequences "
        "WHERE restaurant_id = :rid ORDER BY financial_year DESC, doc_type, prefix"
    ), {"rid": _rid(principal)})).mappings().all()
    today = invoicing.local_now(profile).date() if profile else invoicing.utcnow().date()
    return {"profile": profile, "sequences": [dict(r) for r in sequences],
            "financial_year": invoicing.financial_year(today), "role": principal["role"]}


@router.put("/config")
async def save_settings(body: tp.TaxProfile, db: AsyncSession = Depends(get_db, scope="function"),
                        principal: Dict[str, Any] = Depends(admin_principal)):
    previous = await tp.load(db, _rid(principal))
    await tp.save(db, _rid(principal), body, principal.get("userId"))
    await audit(db, "TAX_PROFILE_CHANGED", user_id=principal.get("userId"),
                tenant_id=principal.get("tenantId"), detail={
                    "before": previous.model_dump(mode="json") if previous else None,
                    "after": body.model_dump(mode="json")})
    return body


class SequenceIn(BaseModel):
    doc_type: Literal["invoice", "credit_note"] = "invoice"
    financial_year: str = Field(pattern=r"^\d{4}-\d{2}$")
    next_number: int = Field(ge=1, le=99_999_999)


@router.post("/config/sequence")
async def set_sequence(body: SequenceIn, db: AsyncSession = Depends(get_db, scope="function"),
                       principal: Dict[str, Any] = Depends(admin_principal)):
    preview = await invoicing.set_next_number(
        db, _rid(principal), await _profile(db, principal),
        body.doc_type, body.financial_year, body.next_number, principal)
    return {"next": preview}


# ---- Orders awaiting an invoice and provisional bills ----------------------

@router.get("/unbilled")
async def unbilled(db: AsyncSession = Depends(get_db, scope="function"),
                   principal: Dict[str, Any] = Depends(manager_principal)):
    rows = (await db.execute(text("""
        SELECT o.id, o.order_no, o.order_type, o.table_number, o.room_number, o.customer_name,
               o.total, o.payment_status, o.session_id, o.created_at, rb.booking_no, rb.guest_name
        FROM orders o LEFT JOIN room_bookings rb ON rb.id = o.booking_id
        WHERE o.restaurant_id = :rid AND o.status <> 'cancelled'
          AND NOT EXISTS (SELECT 1 FROM invoice_orders io WHERE io.order_id = o.id AND io.active)
        ORDER BY o.created_at DESC LIMIT 300
    """), {"rid": _rid(principal)})).mappings().all()
    return {"orders": [dict(r) for r in rows]}


class DraftIn(BaseModel):
    order_ids: List[int] = Field(min_length=1, max_length=200)


@router.post("/draft")
async def draft_bill(body: DraftIn, db: AsyncSession = Depends(get_db, scope="function"),
                     principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.draft(db, _rid(principal), await _enabled_profile(db, principal),
                                 body.order_ids)


# ---- Invoices --------------------------------------------------------------

class PaymentIn(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    mode: str = Field(min_length=1, max_length=20)
    reference: Optional[str] = Field(default=None, max_length=80)


class InvoiceIn(DraftIn):
    idempotency_key: str = Field(min_length=8, max_length=80)
    customer_type: Optional[Literal["walk_in", "dine_in", "takeaway", "room_guest"]] = None
    customer_name: Optional[str] = Field(default=None, max_length=120)
    customer_gstin: Optional[str] = Field(default=None, max_length=15)
    customer_address: Optional[str] = Field(default=None, max_length=300)
    contact_number: Optional[str] = Field(default=None, max_length=20)
    room_number: Optional[str] = Field(default=None, max_length=32)
    booking_reference: Optional[str] = Field(default=None, max_length=40)
    notes: Optional[str] = Field(default=None, max_length=200)
    payments: List[PaymentIn] = Field(default_factory=list, max_length=10)
    release_table: bool = False


@router.post("/invoices", status_code=201)
async def create_invoice(body: InvoiceIn, db: AsyncSession = Depends(get_db, scope="function"),
                         principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.finalize(
        db, _rid(principal), await _enabled_profile(db, principal), body.order_ids,
        actor=principal, idempotency_key=body.idempotency_key,
        customer=body.model_dump(include=set(invoicing._CUSTOMER_FIELDS)),
        payments=[p.model_dump() for p in body.payments], release_table=body.release_table)


@router.get("/invoices")
async def search_invoices(q: str = "", db: AsyncSession = Depends(get_db, scope="function"),
                          principal: Dict[str, Any] = Depends(manager_principal)):
    where, params = "", {}
    if q.strip():
        where = ("AND (i.invoice_number ILIKE :q OR i.customer_name ILIKE :q "
                 "OR i.room_number ILIKE :q)")
        params["q"] = f"%{q.strip()}%"
    rows = await invoicing.list_invoices(
        db, _rid(principal), where, params, order_by="i.issued_at DESC, i.id DESC LIMIT 200")
    return {"invoices": rows}


@router.get("/invoices/{invoice_id}")
async def get_invoice(invoice_id: int, db: AsyncSession = Depends(get_db, scope="function"),
                      principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.invoice_detail(db, _rid(principal), invoice_id)


async def _upi(db: AsyncSession, restaurant_id: int) -> Dict[str, str]:
    rest = await repo.get_restaurant_by_id(db, restaurant_id) or {}
    return {"vpa": rest.get("upi_vpa") or "", "name": rest.get("upi_name") or ""}


@router.get("/invoices/{invoice_id}/receipt", response_class=HTMLResponse)
async def invoice_receipt(invoice_id: int, autoprint: bool = True, db: AsyncSession = Depends(get_db, scope="function"),
                          principal: Dict[str, Any] = Depends(manager_principal)):
    inv = await invoicing.invoice_detail(db, _rid(principal), invoice_id)
    body = invoice_render.invoice_body(inv, await _upi(db, _rid(principal)))
    return HTMLResponse(invoice_render.page(inv["invoice_number"], [body], autoprint=autoprint))


async def render_order_receipts(db: AsyncSession, restaurant_id: int, order_ids: List[int]) -> Optional[str]:
    """Official invoices for billed orders plus a provisional bill for the rest.

    None when the outlet has neither invoices for these orders nor a tax
    configuration, so callers keep their previous layout.
    """
    live = await invoicing.live_invoices_for_orders(db, order_ids)
    upi = await _upi(db, restaurant_id)
    bodies, title = [], "Provisional Bill"
    for n, invoice_id in enumerate(sorted(set(live.values()))):
        inv = await invoicing.invoice_detail(db, restaurant_id, invoice_id)
        bodies.append(invoice_render.invoice_body(inv, upi, qr_id=f"qr{n}"))
        title = inv["invoice_number"]
    pending = [i for i in order_ids if i not in live]
    profile = await tp.rules_for(db, restaurant_id)
    if pending and profile:
        try:
            draft = await invoicing.draft(db, restaurant_id, profile, pending)
        except HTTPException as exc:
            if exc.status_code != 409:  # 409: everything left was cancelled
                raise
        else:
            receipt = await repo.get_receipt_profile(db, restaurant_id)
            rest = await repo.get_restaurant_by_id(db, restaurant_id)
            seller = {**receipt, "name": receipt.get("name") or rest["name"],
                      "legal_name": profile.legal_name, "address": profile.address,
                      "gstin": profile.gstin}
            bodies.append(invoice_render.provisional_body(draft, seller))
    return invoice_render.page(title, bodies, autoprint=True) if bodies else None


@router.get("/receipt", response_class=HTMLResponse)
async def receipt_for_orders(order_ids: str, db: AsyncSession = Depends(get_db, scope="function"),
                             principal: Dict[str, Any] = Depends(manager_principal)):
    try:
        ids = sorted({int(v) for v in order_ids.split(",") if v})[:200]
    except ValueError as exc:
        raise HTTPException(422, "order_ids must be numbers.") from exc
    owned = (await db.execute(text(
        "SELECT count(*) FROM orders WHERE restaurant_id = :rid AND id = ANY(:ids)"
    ), {"rid": _rid(principal), "ids": ids})).scalar()
    if not ids or owned != len(ids):
        raise HTTPException(404, "Order not found.")
    html = await render_order_receipts(db, _rid(principal), ids)
    if html is None:
        raise HTTPException(409, "Save the tax configuration first.")
    return HTMLResponse(html)


# ---- Thermal printer -------------------------------------------------------

@router.get("/printer")
async def get_printer(db: AsyncSession = Depends(get_db, scope="function"),
                      principal: Dict[str, Any] = Depends(manager_principal)):
    try:
        installed = thermal_printer.windows_printers()
    except thermal_printer.PrinterError:
        installed = []
    return {"settings": await receipt_printing.load_settings(db, _rid(principal)),
            "windows_printers": installed}


@router.put("/printer")
async def save_printer(body: thermal_printer.PrinterSettings, db: AsyncSession = Depends(get_db, scope="function"),
                       principal: Dict[str, Any] = Depends(manager_principal)):
    await receipt_printing.save_settings(db, _rid(principal), body, principal.get("userId"))
    await audit(db, "PRINTER_SETTINGS_CHANGED", user_id=principal.get("userId"),
                tenant_id=principal.get("tenantId"), detail=body.model_dump(mode="json"))
    return body


@router.post("/printer/test")
async def test_printer(body: thermal_printer.PrinterSettings, db: AsyncSession = Depends(get_db, scope="function"),
                       principal: Dict[str, Any] = Depends(manager_principal)):
    return await receipt_printing.print_test(db, _rid(principal), body)


@router.get("/printer/preview")
async def preview_layout(paper_width: Literal["58", "80"] = "80", db: AsyncSession = Depends(get_db, scope="function"),
                         principal: Dict[str, Any] = Depends(manager_principal)):
    value = thermal_printer.PrinterSettings.model_construct(paper_width=int(paper_width))
    return await receipt_printing.print_test(db, _rid(principal), value, preview=True)


@router.post("/print")
async def print_orders(body: DraftIn, preview: bool = False, db: AsyncSession = Depends(get_db, scope="function"),
                       principal: Dict[str, Any] = Depends(manager_principal)):
    ids = sorted(set(body.order_ids))
    owned = (await db.execute(text(
        "SELECT count(*) FROM orders WHERE restaurant_id = :rid AND id = ANY(:ids)"
    ), {"rid": _rid(principal), "ids": ids})).scalar()
    if owned != len(ids):
        raise HTTPException(404, "Order not found.")
    return await receipt_printing.print_orders(
        db, _rid(principal), ids, principal.get("userId"), preview)


@router.post("/invoices/{invoice_id}/print")
async def print_invoice(invoice_id: int, preview: bool = False, db: AsyncSession = Depends(get_db, scope="function"),
                        principal: Dict[str, Any] = Depends(manager_principal)):
    return await receipt_printing.print_invoice(db, _rid(principal), invoice_id, preview)


class EntryIn(PaymentIn):
    idempotency_key: str = Field(min_length=8, max_length=80)


class RefundIn(EntryIn):
    reason: str = Field(min_length=3, max_length=300)


class ReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


@router.post("/invoices/{invoice_id}/payments")
async def add_payment(invoice_id: int, body: EntryIn, db: AsyncSession = Depends(get_db, scope="function"),
                      principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.record_payment(
        db, _rid(principal), await _profile(db, principal), invoice_id, amount=body.amount,
        mode=body.mode, reference=body.reference, actor=principal,
        idempotency_key=body.idempotency_key)


@router.post("/invoices/{invoice_id}/refunds")
async def add_refund(invoice_id: int, body: RefundIn, db: AsyncSession = Depends(get_db, scope="function"),
                     principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.record_payment(
        db, _rid(principal), await _profile(db, principal), invoice_id, kind="refund",
        amount=body.amount, mode=body.mode, reference=body.reference, reason=body.reason,
        actor=principal, idempotency_key=body.idempotency_key)


@router.post("/invoices/{invoice_id}/payments/{payment_id}/reverse")
async def reverse_payment(invoice_id: int, payment_id: int, body: ReasonIn,
                          db: AsyncSession = Depends(get_db, scope="function"),
                          principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.record_payment(
        db, _rid(principal), await _profile(db, principal), invoice_id, kind="reversal",
        amount=0, mode="", reverses_payment_id=payment_id, reason=body.reason, actor=principal,
        idempotency_key=f"reverse:{payment_id}")


@router.post("/invoices/{invoice_id}/cancel")
async def cancel(invoice_id: int, body: ReasonIn, db: AsyncSession = Depends(get_db, scope="function"),
                 principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.cancel_invoice(
        db, _rid(principal), await _profile(db, principal), invoice_id, body.reason, principal)


class CreditNoteIn(ReasonIn):
    idempotency_key: str = Field(default_factory=lambda: str(uuid.uuid4()), min_length=8, max_length=80)
    amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)


@router.post("/invoices/{invoice_id}/credit-notes", status_code=201)
async def credit_note(invoice_id: int, body: CreditNoteIn, db: AsyncSession = Depends(get_db, scope="function"),
                      principal: Dict[str, Any] = Depends(manager_principal)):
    return await invoicing.create_credit_note(
        db, _rid(principal), await _profile(db, principal), invoice_id, reason=body.reason,
        amount=body.amount, idempotency_key=body.idempotency_key, actor=principal)


# ---- CA reports ------------------------------------------------------------

@router.get("/reports/{name}")
async def ca_report(
    name: str,
    period: Literal["today", "month", "fy", "custom", "all"] = "month",
    fy: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    format: Literal["json", "xlsx", "csv"] = "json",
    db: AsyncSession = Depends(get_db, scope="function"),
    principal: Dict[str, Any] = Depends(manager_principal),
):
    profile = await _profile(db, principal)
    start, end, label = ca_reports.resolve_period(profile, period, fy, date_from, date_to)
    report = await ca_reports.build(db, _rid(principal), name, start, end)
    if format == "json":
        return {**report, "period": label}

    who = profile.legal_name + (f" (GSTIN {profile.gstin})" if profile.gstin else "")
    await audit(db, "CA_REPORT_EXPORTED", user_id=principal.get("userId"),
                tenant_id=principal.get("tenantId"),
                detail={"report": name, "format": format, "period": label})
    filename = f"{name}_{start:%Y%m%d}_{end:%Y%m%d}.{format}"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"}
    if format == "csv":
        content = "\ufeff" + spreadsheet.to_csv(report, who, label)
        return Response(content, media_type="text/csv; charset=utf-8", headers=headers)
    content = await asyncio.to_thread(spreadsheet.to_xlsx, report, who, label)
    return Response(content, headers=headers,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
