"""CA reports. Each returns sheets of typed columns, rows and totals.

Invoice balances are aggregated per invoice before anything is summed, so a
bill with several payments still counts as one sale.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import invoicing
from app.services.tax_profile import TaxProfile, ZERO, money

# Column types: text, money, int, date, rate
_SUMMED = {"money", "int"}
_CUSTOMER_TYPES = {"walk_in": "Walk-in", "dine_in": "Dine-in",
                   "takeaway": "Takeaway", "room_guest": "Hotel Room Guest"}


def resolve_period(
    profile: TaxProfile, period: str, fy: Optional[str] = None,
    date_from: Optional[date] = None, date_to: Optional[date] = None,
) -> tuple[date, date, str]:
    today = invoicing.local_now(profile).date()
    if period == "today":
        start = end = today
    elif period == "month":
        start = today.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    elif period == "fy":
        fy = fy or invoicing.financial_year(today)
        start, end = invoicing.fy_range(fy)
        return start, end, f"FY {fy} ({start:%d-%m-%Y} to {end:%d-%m-%Y})"
    elif period == "custom":
        if not date_from or not date_to or date_from > date_to:
            raise HTTPException(422, "Give a valid from and to date.")
        start, end = date_from, date_to
    elif period == "all":
        return date(2000, 1, 1), date(9999, 12, 31), "All dates"
    else:
        raise HTTPException(422, "Unknown period.")
    return start, end, f"{start:%d-%m-%Y} to {end:%d-%m-%Y}"


def _sheet(name: str, columns: List[tuple], rows: List[list], *, total_rows: Optional[List[list]] = None,
           note: str = "", totals: bool = True) -> Dict[str, Any]:
    """``total_rows`` limits which rows are summed (e.g. excluding cancelled)."""
    total = None
    if totals and rows:
        counted = rows if total_rows is None else total_rows
        total = [sum((r[i] for r in counted), ZERO if kind == "money" else 0) if kind in _SUMMED else None
                 for i, (_, kind) in enumerate(columns)]
        total[0] = "TOTAL"
    return {"name": name, "columns": columns, "rows": rows, "totals": total, "note": note}


async def _rows(db: AsyncSession, sql: str, params: Dict[str, Any]):
    return (await db.execute(text(sql), params)).mappings().all()


# ---- Sales registers -------------------------------------------------------

_REGISTER_COLUMNS = [
    ("Financial Year", "text"), ("Invoice Date", "date"), ("Invoice Number", "text"),
    ("Customer Name", "text"), ("Customer GSTIN", "text"), ("Customer Type", "text"),
    ("Room Number", "text"), ("Taxable Amount", "money"), ("Discount", "money"),
    ("CGST", "money"), ("SGST", "money"), ("IGST", "money"), ("Other Taxes", "money"),
    ("Rounding Adjustment", "money"), ("Invoice Total", "money"), ("Credit Notes", "money"),
    ("Amount Received", "money"), ("Outstanding Amount", "money"),
    ("Payment Status", "text"), ("Invoice Status", "text"),
]


async def _invoices_between(db, rid, start, end):
    return await invoicing.list_invoices(
        db, rid, "AND i.issue_date BETWEEN :start AND :end", {"start": start, "end": end})


async def sales_register(db, rid, start, end) -> Dict[str, Any]:
    invoices = await _invoices_between(db, rid, start, end)
    rows = [[
        i["financial_year"], i["issue_date"], i["invoice_number"], i["customer_name"],
        i["customer_gstin"], _CUSTOMER_TYPES[i["customer_type"]], i["room_number"],
        i["taxable_amount"], i["discount_amount"], i["cgst_amount"], i["sgst_amount"],
        i["igst_amount"], i["other_tax_amount"], i["rounding_amount"], i["total_amount"],
        i["credit_total"], money(i["amount_received"]), i["outstanding"],
        i["payment_status"].replace("_", " ").title(), i["status"].title(),
    ] for i in invoices]
    live = [r for r, i in zip(rows, invoices) if i["status"] == "issued"]
    return _sheet("Sales Register", _REGISTER_COLUMNS, rows, total_rows=live,
                  note="Totals cover issued invoices only. Balances are as of the export time.")


async def outstanding(db, rid, start, end) -> Dict[str, Any]:
    columns = [("Invoice Number", "text"), ("Invoice Date", "date"), ("Customer", "text"),
               ("Room Number", "text"), ("Invoice Total", "money"), ("Credit Notes", "money"),
               ("Amount Received", "money"), ("Outstanding Amount", "money"),
               ("Last Payment Date", "date")]
    rows = [[i["invoice_number"], i["issue_date"], i["customer_name"], i["room_number"],
             i["total_amount"], i["credit_total"], money(i["amount_received"]), i["outstanding"],
             i["last_payment_date"]]
            for i in await _invoices_between(db, rid, start, end) if i["outstanding"] > 0]
    return _sheet("Outstanding Payments", columns, rows)


async def payment_collection(db, rid, start, end) -> Dict[str, Any]:
    columns = [("Payment Date", "date"), ("Invoice Number", "text"), ("Customer", "text"),
               ("Entry Type", "text"), ("Payment Mode", "text"), ("Payment Amount", "money"),
               ("Payment Reference", "text"), ("Collected By", "text")]
    data = await _rows(db, """
        SELECT p.payment_date, i.invoice_number, i.customer_name, p.kind, p.mode,
               CASE WHEN p.kind = 'payment' THEN p.amount ELSE -p.amount END AS amount,
               p.reference, p.collected_by_name
        FROM invoice_payments p JOIN invoices i ON i.id = p.invoice_id
        WHERE p.restaurant_id = :rid AND p.payment_date BETWEEN :start AND :end
        ORDER BY p.payment_date, p.id
    """, {"rid": rid, "start": start, "end": end})
    rows = [[r["payment_date"], r["invoice_number"], r["customer_name"], r["kind"].title(),
             r["mode"].upper(), r["amount"], r["reference"], r["collected_by_name"]] for r in data]
    return _sheet("Payment Collection", columns, rows,
                  note="Filtered by payment date. Refunds and reversals are negative.")


async def cancelled_invoices(db, rid, start, end) -> Dict[str, Any]:
    columns = [("Invoice Number", "text"), ("Invoice Date", "date"), ("Cancellation Date", "date"),
               ("Original Invoice Total", "money"), ("Cancellation Reason", "text"),
               ("Cancelled By", "text"), ("Related Adjustment Reference", "text")]
    data = await _rows(db, """
        SELECT i.invoice_number, i.issue_date, i.total_amount, i.cancel_reason,
               i.cancelled_by_name, i.cancelled_at, i.seller->>'timezone' AS tz,
               (SELECT string_agg(DISTINCT n.invoice_number, ', ')
                  FROM invoice_orders o
                  JOIN invoice_orders no2 ON no2.order_id = o.order_id AND no2.invoice_id > o.invoice_id
                  JOIN invoices n ON n.id = no2.invoice_id AND n.status = 'issued'
                 WHERE o.invoice_id = i.id) AS replacement,
               (i.cancelled_at AT TIME ZONE (i.seller->>'timezone'))::date AS cancel_day
        FROM invoices i
        WHERE i.restaurant_id = :rid AND i.status = 'cancelled'
          AND i.issue_date BETWEEN :start AND :end
        ORDER BY i.issue_date, i.id
    """, {"rid": rid, "start": start, "end": end})
    rows = [[r["invoice_number"], r["issue_date"], r["cancel_day"], r["total_amount"],
             r["cancel_reason"], r["cancelled_by_name"],
             f"Replaced by {r['replacement']}" if r["replacement"] else None] for r in data]
    return _sheet("Cancelled Invoices", columns, rows, note="Filtered by invoice date.")


async def credit_note_register(db, rid, start, end) -> Dict[str, Any]:
    columns = [("Credit Note Number", "text"), ("Credit Note Date", "date"),
               ("Original Invoice Number", "text"), ("Customer", "text"),
               ("Customer GSTIN", "text"), ("Taxable Adjustment", "money"),
               ("Tax Adjustment", "money"), ("Rounding", "money"), ("Total Credit Amount", "money"),
               ("Tax Adjustable", "text"), ("Reason", "text")]
    data = await _rows(db, """
        SELECT c.credit_note_number, c.issue_date, i.invoice_number, i.customer_name,
               i.customer_gstin, c.taxable_amount,
               c.cgst_amount + c.sgst_amount + c.igst_amount + c.other_tax_amount AS tax,
               c.rounding_amount, c.total_amount, c.tax_adjustable, c.reason
        FROM credit_notes c JOIN invoices i ON i.id = c.invoice_id
        WHERE c.restaurant_id = :rid AND c.issue_date BETWEEN :start AND :end
        ORDER BY c.issue_date, c.id
    """, {"rid": rid, "start": start, "end": end})
    rows = [[r["credit_note_number"], r["issue_date"], r["invoice_number"], r["customer_name"],
             r["customer_gstin"], r["taxable_amount"], r["tax"], r["rounding_amount"],
             r["total_amount"], "Yes" if r["tax_adjustable"] else "No", r["reason"]] for r in data]
    return _sheet("Credit Notes", columns, rows)


# ---- GST summaries ---------------------------------------------------------

_SUMMARY_COLUMNS = [
    ("Reporting Period", "text"), ("Supply Type", "text"), ("Tax Treatment", "text"),
    ("Tax Rate %", "rate"), ("Taxable Sales", "money"), ("Exempt/Nil-Rated Sales", "money"),
    ("Non-GST / No-GST Sales", "money"), ("CGST", "money"), ("SGST", "money"), ("IGST", "money"),
    ("Other Taxes", "money"), ("Credit Note Taxable Adjustment", "money"),
    ("Credit Note Tax Adjustment", "money"), ("Credit Note Value", "money"),
    ("Net Total Tax", "money"), ("Net Invoice Value", "money"),
]


async def gst_summary(db, rid, start, end) -> Dict[str, Any]:
    params = {"rid": rid, "start": start, "end": end}
    buckets: Dict[tuple, Dict[str, Any]] = {}

    def bucket(month, b2b, treatment, rate):
        return buckets.setdefault((month, b2b, treatment, rate), dict.fromkeys(
            ("taxable", "exempt", "other_supply", "cgst", "sgst", "igst", "other",
             "cn_taxable", "cn_tax", "cn_value", "value"), ZERO))

    for r in await _rows(db, """
        SELECT to_char(i.issue_date, 'YYYY-MM') AS month, (i.customer_gstin IS NOT NULL) AS b2b,
               l.tax_treatment AS treatment, l.tax_rate AS rate, SUM(l.taxable_amount) AS taxable,
               SUM(l.cgst_amount) AS cgst, SUM(l.sgst_amount) AS sgst, SUM(l.igst_amount) AS igst,
               SUM(l.other_tax_amount) AS other, SUM(l.total_amount) AS total
        FROM invoices i JOIN invoice_items l ON l.invoice_id = i.id
        WHERE i.restaurant_id = :rid AND i.status = 'issued' AND i.issue_date BETWEEN :start AND :end
        GROUP BY 1, 2, 3, 4
    """, params):
        b = bucket(r["month"], r["b2b"], r["treatment"], r["rate"])
        column = ("taxable" if r["treatment"] == "taxable"
                  else "exempt" if r["treatment"] in ("nil", "exempt") else "other_supply")
        b[column] += r["taxable"]
        for key in ("cgst", "sgst", "igst", "other"):
            b[key] += r[key]
        b["value"] += r["total"]

    for r in await _rows(db, """
        SELECT to_char(c.issue_date, 'YYYY-MM') AS month, (i.customer_gstin IS NOT NULL) AS b2b,
               l.tax_treatment AS treatment, l.tax_rate AS rate, c.tax_adjustable,
               SUM(l.taxable_amount) AS taxable,
               SUM(l.cgst_amount + l.sgst_amount + l.igst_amount + l.other_tax_amount) AS tax,
               SUM(l.total_amount) AS total
        FROM credit_notes c JOIN invoices i ON i.id = c.invoice_id
             JOIN credit_note_lines l ON l.credit_note_id = c.id
        WHERE c.restaurant_id = :rid AND c.issue_date BETWEEN :start AND :end
        GROUP BY 1, 2, 3, 4, 5
    """, params):
        b = bucket(r["month"], r["b2b"], r["treatment"], r["rate"])
        if r["tax_adjustable"]:
            b["cn_taxable"] += r["taxable"]
            b["cn_tax"] += r["tax"]
        b["cn_value"] += r["total"]
        b["value"] -= r["total"]

    rows = []
    for (month, b2b, treatment, rate), b in sorted(buckets.items()):
        tax = b["cgst"] + b["sgst"] + b["igst"] + b["other"] - b["cn_tax"]
        rows.append([month, "B2B" if b2b else "B2C", treatment.replace("_", "-"), rate,
                     b["taxable"], b["exempt"], b["other_supply"], b["cgst"], b["sgst"],
                     b["igst"], b["other"], b["cn_taxable"], b["cn_tax"], b["cn_value"],
                     tax, b["value"]])

    # Round-off belongs to no tax rate; show it so the value column reconciles.
    for r in await _rows(db, """
        SELECT month, SUM(amount) AS amount FROM (
            SELECT to_char(issue_date, 'YYYY-MM') AS month, rounding_amount AS amount FROM invoices
             WHERE restaurant_id = :rid AND status = 'issued' AND issue_date BETWEEN :start AND :end
            UNION ALL
            SELECT to_char(issue_date, 'YYYY-MM'), -rounding_amount FROM credit_notes
             WHERE restaurant_id = :rid AND issue_date BETWEEN :start AND :end
        ) x GROUP BY month HAVING SUM(amount) <> 0 ORDER BY month
    """, params):
        rows.append([r["month"], "", "Round off", None] + [ZERO] * 11 + [r["amount"]])
    return _sheet("GST Summary", _SUMMARY_COLUMNS, rows,
                  note="Cancelled invoices are excluded. Credit notes are reported in their own month.")


async def hsn_summary(db, rid, start, end) -> Dict[str, Any]:
    columns = [("HSN/SAC", "text"), ("Supply Type", "text"), ("Tax Rate %", "rate"),
               ("Quantity", "int"), ("Total Value", "money"), ("Taxable Value", "money"),
               ("CGST", "money"), ("SGST", "money"), ("IGST", "money"), ("Other Taxes", "money")]
    data = await _rows(db, """
        SELECT l.hsn_sac, CASE WHEN i.customer_gstin IS NULL THEN 'B2C' ELSE 'B2B' END AS supply,
               l.tax_rate, SUM(l.quantity) AS qty, SUM(l.total_amount) AS total,
               SUM(l.taxable_amount) AS taxable, SUM(l.cgst_amount) AS cgst,
               SUM(l.sgst_amount) AS sgst, SUM(l.igst_amount) AS igst, SUM(l.other_tax_amount) AS other
        FROM invoices i JOIN invoice_items l ON l.invoice_id = i.id
        WHERE i.restaurant_id = :rid AND i.status = 'issued' AND i.issue_date BETWEEN :start AND :end
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
    """, {"rid": rid, "start": start, "end": end})
    rows = [[r["hsn_sac"], r["supply"], r["tax_rate"], int(r["qty"]), r["total"], r["taxable"],
             r["cgst"], r["sgst"], r["igst"], r["other"]] for r in data]
    return _sheet("HSN SAC Summary", columns, rows, note="Before credit notes.")


async def documents_issued(db, rid, start, end) -> Dict[str, Any]:
    columns = [("Document", "text"), ("Series", "text"), ("From", "text"), ("To", "text"),
               ("Total Issued", "int"), ("Cancelled", "int"), ("Net Issued", "int")]
    data = await _rows(db, """
        SELECT doc, series,
               (array_agg(number ORDER BY serial))[1] AS first,
               (array_agg(number ORDER BY serial DESC))[1] AS last,
               count(*) AS total, count(*) FILTER (WHERE cancelled) AS cancelled
        FROM (
            SELECT 'Invoice' AS doc, invoice_number AS number,
                   regexp_replace(invoice_number, '/[0-9]+$', '') AS series,
                   substring(invoice_number from '[0-9]+$')::int AS serial,
                   status = 'cancelled' AS cancelled
            FROM invoices WHERE restaurant_id = :rid AND issue_date BETWEEN :start AND :end
            UNION ALL
            SELECT 'Credit Note', credit_note_number,
                   regexp_replace(credit_note_number, '/[0-9]+$', ''),
                   substring(credit_note_number from '[0-9]+$')::int, false
            FROM credit_notes WHERE restaurant_id = :rid AND issue_date BETWEEN :start AND :end
        ) d GROUP BY doc, series ORDER BY doc DESC, series
    """, {"rid": rid, "start": start, "end": end})
    rows = [[r["doc"], r["series"], r["first"], r["last"], r["total"], r["cancelled"],
             r["total"] - r["cancelled"]] for r in data]
    return _sheet("Documents Issued", columns, rows)


async def b2b_invoices(db, rid, start, end) -> Dict[str, Any]:
    register = await sales_register(db, rid, start, end)
    rows = [r for r in register["rows"] if r[4] and r[-1] == "Issued"]
    return _sheet("B2B Invoices", _REGISTER_COLUMNS, rows)


REPORTS = {
    "sales-register": ("Detailed Sales Register", [sales_register]),
    "gst-summary": ("Monthly GST Summary", [gst_summary]),
    "financial-year": ("Financial Year Sales Register", [sales_register, gst_summary]),
    "payments": ("Payment Collection Report", [payment_collection]),
    "outstanding": ("Outstanding Payments Report", [outstanding]),
    "cancelled": ("Cancelled Invoice Register", [cancelled_invoices]),
    "credit-notes": ("Credit Note Register", [credit_note_register]),
    "gst-return-data": ("GST Return Preparation Data (not a portal upload file)",
                        [b2b_invoices, gst_summary, hsn_summary, documents_issued,
                         credit_note_register]),
}


async def build(db: AsyncSession, restaurant_id: int, name: str, start: date, end: date) -> Dict[str, Any]:
    if name not in REPORTS:
        raise HTTPException(404, "Unknown report.")
    title, builders = REPORTS[name]
    return {"title": title, "sheets": [await b(db, restaurant_id, start, end) for b in builders]}
