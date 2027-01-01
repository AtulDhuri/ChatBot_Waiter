"""One consolidated food bill for a room booking: items by date, tax once at the end."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import repository as repo
from app.modules.rooms import repository as rooms_repo
from app.services import billing, invoice_render, invoicing, tax_profile
from app.config import settings


def day_label(day: str) -> str:
    return datetime.strptime(day, "%Y-%m-%d").strftime("%d %b %Y") if day else "Unknown date"


def _add(taxes: Dict[str, float], label: str, amount: Any) -> None:
    if float(amount or 0):
        taxes[label] = round(taxes.get(label, 0.0) + float(amount), 2)


def _add_line_taxes(taxes: Dict[str, float], lines: List[Dict[str, Any]],
                    treatment: str, rate: str) -> None:
    for line in lines:
        pct = float(line[rate] or 0)
        if line[treatment] == "taxable":
            _add(taxes, f"CGST {pct / 2:g}%", line.get("cgst", line.get("cgst_amount")))
            _add(taxes, f"SGST {pct / 2:g}%", line.get("sgst", line.get("sgst_amount")))
            _add(taxes, "IGST", line.get("igst", line.get("igst_amount")))
        else:
            _add(taxes, f"Other tax {pct:g}%", line.get("other", line.get("other_tax_amount")))


async def build(db: AsyncSession, rid: int, booking: Dict[str, Any]) -> Dict[str, Any]:
    orders = [o for o in await rooms_repo.booking_orders(db, int(booking["id"]))
              if o["status"] != "cancelled"]
    ids = [int(o["id"]) for o in orders]
    by_id = {int(o["id"]): o for o in orders}
    live = await invoicing.live_invoices_for_orders(db, ids)
    rules = await tax_profile.rules_for(db, rid)
    lines: List[Dict[str, Any]] = []
    taxes: Dict[str, float] = {}
    subtotal = total = rounding = 0.0
    numbers: List[str] = []

    # Kitchen progress of each item, shown on screen only (never printed).
    statuses = {int(i["id"]): i["status"]
                for rows in (await repo.get_order_items_for_orders(db, ids)).values() for i in rows}

    def line(order_id, item_id, name, quantity, price, amount):
        lines.append({"order_id": int(order_id), "name": name, "quantity": int(quantity),
                      "price": float(price), "amount": float(amount),
                      "status": statuses.get(int(item_id or 0))})

    # Billed food comes from what was stored on the invoice.
    for invoice_id in sorted(set(live.values())):
        inv = await invoicing.invoice_detail(db, rid, invoice_id)
        numbers.append(inv["invoice_number"])
        for item in inv["items"]:
            line(item["order_id"], item["order_item_id"], item["description"], item["quantity"],
                 item["unit_price"], item["gross_amount"])
        _add_line_taxes(taxes, inv["items"], "tax_treatment", "tax_rate")
        subtotal += float(inv["gross_amount"])
        rounding += float(inv["rounding_amount"])
        total += float(inv["total_amount"])

    pending = [i for i in ids if i not in live]
    rows = await repo.get_order_items_for_orders(db, pending) if pending else {}
    items = [dict(item, order_id=oid) for oid in pending for item in rows.get(oid, [])
             if item["status"] != "cancelled"]
    if items and rules:
        draft = await invoicing.draft(db, rid, rules, pending)
        for item in draft["lines"]:
            line(item["order_id"], item["order_item_id"], item["description"], item["quantity"],
                 item["unit_price"], item["gross"])
        _add_line_taxes(taxes, draft["lines"], "treatment", "rate")
        subtotal += float(draft["gross"])
        rounding += float(draft["rounding"])
        total += float(draft["total"])
    elif items:
        for item in items:
            line(item["order_id"], item["id"], item["name"], item["quantity"], item["price"],
                 item["line_total"])
        bill = billing.summarize(items)
        for kind in billing.KINDS:
            part = bill[kind]
            if part.get("cgst") is not None:
                _add(taxes, f"CGST {part['cgst_rate'] * 100:g}%", part["cgst"])
                _add(taxes, f"SGST {part['sgst_rate'] * 100:g}%", part["sgst"])
            else:
                _add(taxes, f"{kind.title()} tax {part['tax_rate'] * 100:g}%", part["tax"])
        subtotal += bill["subtotal"]
        total += bill["total"]

    days: Dict[str, List[Dict[str, Any]]] = {}
    for entry in sorted(lines, key=lambda x: x["order_id"]):
        order = by_id[entry["order_id"]]
        day = rooms_repo._local_day(order["created_at"], settings.room_bill_timezone)
        days.setdefault(day, []).append({**entry, "order_no": order["order_no"]})

    total = round(total, 2)
    due = await invoicing.amount_due(db, rid, ids)
    due = total if due is None else float(due)
    return {
        "booking_no": booking["booking_no"], "guest_name": booking["guest_name"],
        "rooms": booking.get("rooms") or [],
        "currency": (orders[0]["currency"] if orders else None) or settings.currency,
        "days": [{"date": d, "label": day_label(d), "lines": days[d],
                  "amount": round(sum(x["amount"] for x in days[d]), 2)} for d in sorted(days)],
        "subtotal": round(subtotal, 2),
        "taxes": [{"label": k, "amount": v} for k, v in taxes.items()],
        "rounding": round(rounding, 2),
        "total": total,
        "paid": max(round(total - due, 2), 0.0),
        "due": round(due, 2),
        "invoice_numbers": numbers,
        "order_ids": ids,
    }


def render(folio: Dict[str, Any], seller: Dict[str, Any], scripts: str = "") -> str:
    """72mm statement. Not a tax invoice: official numbers are listed if issued."""
    e, amt, row = invoice_render._e, invoice_render._amt, invoice_render._row
    table = ["<table><tr><th>Item</th><th class='n'>Qty</th><th class='n'>Rate</th>"
             "<th class='n'>Amount</th></tr>"]
    for day in folio["days"]:
        table.append(f"<tr class='b'><td colspan='4'>{e(day['label'])}</td></tr>")
        table += [f"<tr><td>{e(x['name'])}</td><td class='n'>{x['quantity']}</td>"
                  f"<td class='n'>{amt(x['price'])}</td><td class='n'>{amt(x['amount'])}</td></tr>"
                  for x in day["lines"]]
    table.append("</table>")
    totals = [row("Subtotal", amt(folio["subtotal"]))]
    totals += [row(t["label"], amt(t["amount"])) for t in folio["taxes"]]
    if folio["rounding"]:
        totals.append(row("Round off", amt(folio["rounding"])))
    totals.append(f"<tr class='big'><td>TOTAL</td><td class='n'>{e(folio['currency'])} "
                  f"{amt(folio['total'])}</td></tr>")
    if folio["paid"]:
        totals += [row("Already paid", amt(folio["paid"])), row("Due", amt(folio["due"]), bold=True)]
    invoices = (f"<div>Invoices: {e(', '.join(folio['invoice_numbers']))}</div>"
                if folio["invoice_numbers"] else "")
    body = (invoice_render._header(seller, "ROOM FOOD BILL")
            + "<div class='c'>Not a tax invoice</div>"
            + f"<div>Booking ID: <b>{e(folio['booking_no'])}</b></div>"
            + f"<div>Guest: {e(folio['guest_name'])}</div>"
            + f"<div>Room Number: {e(', '.join(folio['rooms']))}</div>{invoices}<hr>"
            + "".join(table) + "<hr><table>" + "".join(totals) + "</table><hr>"
            + f"<div class='c'>{e(seller.get('footer') or 'Thank You')}</div>")
    return invoice_render.page(f"Room food bill {folio['booking_no']}",
                               [f"<div class='receipt'>{body}</div>"], scripts, autoprint=True)
