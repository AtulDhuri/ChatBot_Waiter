"""72mm thermal-width HTML for invoices and provisional bills (browser printing)."""
from __future__ import annotations

import json
from decimal import Decimal
from html import escape
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from app.services import payments
from app.services.tax_profile import ZERO, money

_PAYMENT_LABELS = {"paid": "PAID", "partial": "PARTLY PAID", "unpaid": "UNPAID",
                   "refund_due": "REFUND DUE", "cancelled": "CANCELLED"}

_STYLE = """
@page { margin: 0; size: 80mm auto; }
body { font: 12px/1.35 'Courier New', monospace; color: #000; margin: 0; }
.receipt { width: 72mm; margin: 0 auto; padding: 3mm 0 6mm; page-break-after: always; }
.receipt:last-of-type { page-break-after: auto; }
.c { text-align: center; } .b { font-weight: bold; } .big { font-size: 15px; font-weight: bold; }
hr { border: 0; border-top: 1px dashed #000; margin: 4px 0; }
table { width: 100%; border-collapse: collapse; }
td, th { padding: 1px 0; vertical-align: top; text-align: left; }
.n, .num { text-align: right; white-space: nowrap; padding-left: 4px; }
tr.sec td, tr.sub td { font-weight: bold; }
.qr { display: flex; justify-content: center; margin: 6px 0; }
"""


def _e(value: Any) -> str:
    return escape("" if value is None else str(value))


def _amt(value: Any) -> str:
    return f"{money(value):,.2f}"


def _row(label: str, value: str, bold: bool = False) -> str:
    cls = " class='b'" if bold else ""
    return f"<tr{cls}><td>{_e(label)}</td><td class='n'>{value}</td></tr>"


def page(title: str, bodies: List[str], scripts: str = "", autoprint: bool = False) -> str:
    if autoprint:
        scripts += "<script>window.addEventListener('load',function(){window.print();});</script>"
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{_e(title)}</title>"
            f"<style>{_STYLE}</style></head><body>{''.join(bodies)}{scripts}</body></html>")


def _item_table(lines: List[Dict[str, Any]]) -> str:
    out = ["<table><tr><th>Item</th><th class='n'>Qty</th><th class='n'>Rate</th>"
           "<th class='n'>Amount</th></tr>"]
    day = None
    for line in lines:
        if line.get("day") and line["day"] != day:
            day = line["day"]
            out.append(f"<tr class='b'><td colspan='4'>{_e(day)}</td></tr>")
        code = f" <small>[{_e(line['hsn_sac'])}]</small>" if line.get("hsn_sac") else ""
        out.append(
            f"<tr><td>{_e(line['description'])}{code}</td><td class='n'>{line['quantity']}</td>"
            f"<td class='n'>{_amt(line['unit_price'])}</td>"
            f"<td class='n'>{_amt(line['gross'])}</td></tr>")
    out.append("</table>")
    return "".join(out)


def _totals(doc: Dict[str, Any], lines: List[Dict[str, Any]]) -> str:
    rows = [_row("Subtotal", _amt(doc["gross"]))]
    if money(doc["discount"]):
        rows.append(_row("Discount", "-" + _amt(doc["discount"])))
    rows.append(_row("Taxable value", _amt(doc["taxable"])))
    # Tax broken up per rate.
    groups: Dict[tuple, Dict[str, Decimal]] = {}
    for line in lines:
        group = groups.setdefault((line["treatment"], line["rate"]),
                                  {k: ZERO for k in ("taxable", "cgst", "sgst", "igst", "other")})
        for key in group:
            group[key] += money(line[key])
    for (treatment, rate), g in sorted(groups.items()):
        rate = Decimal(str(rate))
        if treatment == "taxable":
            half = f"{(rate / 2).normalize():f}"
            rows.append(_row(f"CGST {half}% on {_amt(g['taxable'])}", _amt(g["cgst"])))
            rows.append(_row(f"SGST {half}% on {_amt(g['taxable'])}", _amt(g["sgst"])))
            if g["igst"]:
                rows.append(_row("IGST", _amt(g["igst"])))
        elif treatment == "non_gst" and g["other"]:
            rows.append(_row(f"Other tax {rate.normalize():f}% on {_amt(g['taxable'])}", _amt(g["other"])))
        elif treatment in ("nil", "exempt"):
            rows.append(_row(f"{treatment.title()} supply", _amt(g["taxable"])))
    if money(doc["rounding"]):
        rows.append(_row("Round off", _amt(doc["rounding"])))
    rows.append(f"<tr class='big'><td>TOTAL</td><td class='n'>{_e(doc['currency'])} {_amt(doc['total'])}</td></tr>")
    return "<table>" + "".join(rows) + "</table>"


def _header(seller: Dict[str, Any], title: str) -> str:
    parts = [f"<div class='big'>{_e(seller.get('name'))}</div>"]
    if seller.get("legal_name") and seller.get("legal_name") != seller.get("name"):
        parts.append(f"<div>{_e(seller['legal_name'])}</div>")
    if seller.get("address"):
        parts.append(f"<div>{_e(seller['address'])}</div>")
    for key, label in (("phone", "Tel. "), ("fssai", "FSSAI "), ("gstin", "GSTIN ")):
        if seller.get(key):
            parts.append(f"<div>{label}{_e(seller[key])}</div>")
    return f"<div class='c'>{''.join(parts)}</div><hr><div class='c b'>{_e(title)}</div><hr>"


def _party(customer: Dict[str, Any]) -> str:
    fields = (("customer_name", "Customer"), ("customer_gstin", "GSTIN"),
              ("customer_address", "Address"), ("contact_number", "Phone"),
              ("table_number", "Table"), ("room_number", "Room Number"),
              ("booking_reference", "Booking ref"), ("notes", "Note"))
    return "".join(f"<div>{label}: {_e(customer[k])}</div>" for k, label in fields if customer.get(k))


def invoice_body(inv: Dict[str, Any], upi: Optional[Dict[str, str]] = None, qr_id: str = "qr0") -> str:
    """One finalized invoice, built only from what was stored at issue."""
    seller = inv["seller"] if isinstance(inv["seller"], dict) else json.loads(inv["seller"])
    lines = [{**i, "gross": i["gross_amount"], "taxable": i["taxable_amount"],
              "treatment": i["tax_treatment"], "rate": i["tax_rate"], "cgst": i["cgst_amount"],
              "sgst": i["sgst_amount"], "igst": i["igst_amount"], "other": i["other_tax_amount"]}
             for i in inv["items"]]
    doc = {"currency": inv["currency"], "gross": inv["gross_amount"],
           "discount": inv["discount_amount"], "taxable": inv["taxable_amount"],
           "rounding": inv["rounding_amount"], "total": inv["total_amount"]}
    when = inv["issued_at"].astimezone(ZoneInfo(seller["timezone"]))
    out = [_header(seller, inv["document_title"])]
    if inv["status"] == "cancelled":
        out.append(f"<div class='c big'>*** CANCELLED ***</div><div class='c'>{_e(inv['cancel_reason'])}</div><hr>")
    if seller.get("registration") == "composition":
        out.append("<div class='c'>Composition taxable person, not eligible to collect tax on supplies</div><hr>")
    out.append(f"<div class='b'>Invoice No: {_e(inv['invoice_number'])}</div>"
               f"<div>Date: {when.strftime('%d-%m-%Y %H:%M')}</div>")
    if seller.get("registration") == "regular":
        out.append(f"<div>Place of supply: State code {_e(seller.get('state_code'))}</div>")
    out.append(_party(inv) + "<hr>" + _item_table(lines) + "<hr>" + _totals(doc, lines) + "<hr>")
    pay = [_row("Amount received", _amt(inv["amount_received"]))]
    if money(inv["credit_total"]):
        pay.append(_row("Credit notes", _amt(inv["credit_total"])))
    pay.append(_row("Outstanding", _amt(inv["outstanding"])))
    if money(inv["refund_due"]):
        pay.append(_row("Refund due", _amt(inv["refund_due"])))
    pay.append(_row("Payment status", _PAYMENT_LABELS[inv["payment_status"]], bold=True))
    out.append("<table>" + "".join(pay) + "</table>")
    if upi and money(inv["outstanding"]) > 0 and payments.is_valid_vpa(upi.get("vpa")):
        uri = payments.build_upi_uri(payee_vpa=upi["vpa"], payee_name=upi.get("name") or seller["name"],
                                     amount=float(inv["outstanding"]), note=inv["invoice_number"])
        literal = json.dumps(uri).replace("<", "\\u003c")
        out.append(f"<div class='qr' id='{qr_id}'></div><div class='c'>Scan to pay {_amt(inv['outstanding'])}</div>"
                   f"<script src='/qrcode.min.js'></script>"
                   f"<script>if(window.QRCode)new QRCode(document.getElementById('{qr_id}'),"
                   f"{{text:{literal},width:150,height:150}});</script>")
    out.append(f"<hr><div class='c'>{_e(seller.get('footer') or 'Thank You')}</div>")
    return f"<div class='receipt'>{''.join(out)}</div>"


def provisional_body(draft: Dict[str, Any], seller: Dict[str, Any]) -> str:
    """Pre-invoice bill: no official number, clearly labelled."""
    lines = draft["lines"]
    out = [_header(seller, "PROVISIONAL BILL"),
           "<div class='c'>Not a tax invoice</div>",
           _party(draft.get("customer") or {}), "<hr>",
           _item_table(lines), "<hr>", _totals(draft, lines),
           f"<hr><div class='c'>{_e(seller.get('footer') or 'Thank You')}</div>"]
    return f"<div class='receipt'>{''.join(out)}</div>"
