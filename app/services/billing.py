"""Bill calculation and invoice rendering (HTML, optional PDF)."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from html import escape
from typing import Any, Dict, List, Optional

from app.config import settings
from app.services.tax_profile import TaxProfile, tax_on

logger = logging.getLogger(__name__)

FOOD = "food"
BEVERAGE = "beverage"
ALCOHOL = "alcohol"
KINDS = (FOOD, BEVERAGE, ALCOHOL)
_LABELS = {FOOD: "Food", BEVERAGE: "Beverages", ALCOHOL: "Alcohol"}

# Kinds whose tax is shown as an equal CGST + SGST split (GST 5% -> 2.5% + 2.5%).
SPLIT_KINDS = (FOOD,)


def _money(value: float) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _pct(rate: float) -> str:
    """5, 2.5, 18 -> '5%', '2.5%', '18%'; 0 -> 'exempt'."""
    if not rate:
        return "exempt"
    return f"{round(rate * 100, 2):g}%"

# Menu categories (or, failing that, item names) matching these words are
# billed as alcohol; then beverages; everything else is food.
_ALCOHOL_PATTERN = re.compile(
    r"\b(alcohol(ic)?|beers?|wines?|spirits?|whisky|whiskey|scotch|vodka|rum|"
    r"gin|brandy|tequila|champagne|liquors?|cocktails?|bar)\b",
    re.IGNORECASE,
)
_BEVERAGE_PATTERN = re.compile(
    r"\b(beverages?|drinks?|juices?|shakes?|smoothies?|mocktails?|coffee|tea|"
    r"chai|lassi|soda|sodas?|soft drinks?|water|milkshakes?|cold drinks?|"
    r"buttermilk|chaas|lemonade)\b",
    re.IGNORECASE,
)


def classify_item(category: Optional[str], name: Optional[str] = None) -> str:
    """Return ``"alcohol"``, ``"beverage"`` or ``"food"`` for a menu item."""
    basis = (category or "").strip() or (name or "")
    if _ALCOHOL_PATTERN.search(basis):
        return ALCOHOL
    return BEVERAGE if _BEVERAGE_PATTERN.search(basis) else FOOD


def _normalize_type(value: Any) -> str:
    return value if value in KINDS else FOOD


def tax_rates() -> Dict[str, float]:
    return {k: settings.tax_rate(k) for k in KINDS}


def summarize(
    lines: List[Dict[str, Any]], profile: Optional[TaxProfile] = None
) -> Dict[str, Any]:
    """Split lines by kind and tax each part at its own rate.

    Each line needs ``line_total`` and optionally ``item_type``. Lines with
    ``status == "cancelled"`` are ignored. Returns the combined subtotal, tax
    and total plus a per-kind ``food`` / ``beverage`` / ``alcohol`` breakdown.

    With a ``profile`` (the outlet's configured tax rules) those rates and
    treatments apply instead of the environment defaults.
    """
    rates = tax_rates()
    if profile is not None:
        rates = {k: float(profile.treatment_for(k)[1]) / 100 for k in KINDS}
    subtotals = {k: 0.0 for k in KINDS}
    for ln in lines:
        if ln.get("status") == "cancelled":
            continue
        subtotals[_normalize_type(ln.get("item_type"))] += float(ln.get("line_total") or 0)

    sections: Dict[str, Dict[str, float]] = {}
    for kind in KINDS:
        sub = round(subtotals[kind], 2)
        tax = round(sub * rates[kind], 2)
        split = None
        if profile is not None:
            treatment, rate, _ = profile.treatment_for(kind)
            split = tax_on(_money(sub), treatment, rate)
            tax = float(sum(split.values()))
        sections[kind] = {
            "subtotal": sub,
            "tax_rate": rates[kind],
            "tax": tax,
            "total": round(sub + tax, 2),
        }
        if split is not None:
            if split["cgst"]:
                sections[kind].update(
                    cgst_rate=round(rates[kind] / 2, 6), cgst=float(split["cgst"]),
                    sgst_rate=round(rates[kind] / 2, 6), sgst=float(split["sgst"]),
                )
        elif kind in SPLIT_KINDS:
            # Equal CGST/SGST; any odd paisa goes to SGST so they add up to tax.
            cgst = float((_money(tax) / 2).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            sections[kind].update(
                cgst_rate=round(rates[kind] / 2, 6),
                cgst=cgst,
                sgst_rate=round(rates[kind] / 2, 6),
                sgst=round(tax - cgst, 2),
            )

    subtotal = round(sum(s["subtotal"] for s in sections.values()), 2)
    tax = round(sum(s["tax"] for s in sections.values()), 2)
    return {
        "subtotal": subtotal,
        "tax": tax,
        # Blended rate, kept for clients that only show a single tax line.
        "tax_rate": round(tax / subtotal, 4) if subtotal else 0.0,
        "total": round(subtotal + tax, 2),
        **sections,
    }


def calculate_bill(
    cart: List[Dict[str, Any]], profile: Optional[TaxProfile] = None
) -> Dict[str, Any]:
    """Compute line totals, food/beverage split, tax and grand total.

    Each cart item is expected to have ``name``, ``price`` and ``quantity``,
    and optionally ``item_type`` ("food", "beverage" or "alcohol"; default food).
    """
    line_items: List[Dict[str, Any]] = []
    for item in cart:
        price = float(item.get("price") or 0)
        qty = int(item.get("quantity") or 1)
        line_total = round(price * qty, 2)
        line_items.append(
            {
                "name": item.get("name", "Item"),
                "price": round(price, 2),
                "quantity": qty,
                "line_total": line_total,
                "item_type": _normalize_type(item.get("item_type")),
                # Free-text customer note (empty string when none). Stored in
                # the order's items JSONB and shown to kitchen/manager.
                "instructions": (item.get("instructions") or ""),
            }
        )

    return {
        "line_items": line_items,
        **summarize(line_items, profile),
        "currency": settings.currency,
    }


def _section_rows(bill: Dict[str, Any], cur: str) -> str:
    """Invoice rows: items grouped by type, each group with its own tax."""
    out: List[str] = []
    for kind, label in _LABELS.items():
        items = [li for li in bill["line_items"] if li.get("item_type") == kind]
        if not items:
            continue
        sec = bill[kind]
        out.append(f"<tr class='sec'><td colspan='4'>{label}</td></tr>")
        for li in items:
            out.append(
                f"<tr><td>{escape(str(li['name']))}</td><td class='num'>{li['quantity']}</td>"
                f"<td class='num'>{cur}{li['price']:.2f}</td>"
                f"<td class='num'>{cur}{li['line_total']:.2f}</td></tr>"
            )
        out.append(
            f"<tr class='sub'><td colspan='3' class='num'>{label} Subtotal</td>"
            f"<td class='num'>{cur}{sec['subtotal']:.2f}</td></tr>"
        )
        out.append(
            f"<tr class='sub'><td colspan='3' class='num'>{label} Tax ({_pct(sec['tax_rate'])})</td>"
            f"<td class='num'>{cur}{sec['tax']:.2f}</td></tr>"
        )
        if "cgst" in sec and sec["tax_rate"]:
            for part in ("cgst", "sgst"):
                out.append(
                    f"<tr class='gst'><td colspan='3' class='num'>"
                    f"{part.upper()} ({_pct(sec[part + '_rate'])})</td>"
                    f"<td class='num'>{cur}{sec[part]:.2f}</td></tr>"
                )
    return "\n".join(out)


def render_invoice_html(
    bill: Dict[str, Any], table_number: str, restaurant_name: Optional[str] = None
) -> str:
    restaurant_name = restaurant_name or settings.restaurant_name
    cur = bill["currency"]
    rows = _section_rows(bill, cur)
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Provisional Bill</title>
<style>
  body {{ font-family: Arial, Helvetica, sans-serif; color:#222; margin:24px; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .meta {{ color:#666; font-size:13px; margin-bottom:16px; }}
  table {{ width:100%; border-collapse:collapse; font-size:14px; }}
  th, td {{ padding:8px 6px; border-bottom:1px solid #eee; text-align:left; }}
  th.num, td.num {{ text-align:right; }}
  tfoot td {{ border:none; font-weight:bold; }}
  tr.sec td {{ background:#f5f5f5; font-weight:bold; }}
  tr.sub td {{ font-weight:bold; }}
  tr.gst td {{ color:#666; font-size:13px; }}
  .total {{ font-size:16px; }}
</style></head>
<body>
  <h1>{escape(str(restaurant_name))}</h1>
  <h2>Provisional Bill</h2>
  <div class="meta">Not a tax invoice &middot; Table {escape(str(table_number))} &middot; {now}</div>
  <table>
    <thead><tr><th>Item</th><th class="num">Qty</th>
      <th class="num">Price</th><th class="num">Total</th></tr></thead>
    <tbody>{rows}</tbody>
    <tfoot>
      <tr class="total"><td colspan="3" class="num">Grand Total</td>
        <td class="num">{cur}{bill['total']:.2f}</td></tr>
    </tfoot>
  </table>
  <p class="meta">Thank you for dining with us!</p>
</body></html>"""


def render_invoice_pdf(html: str) -> Optional[bytes]:
    """Render invoice HTML to PDF bytes. Returns None if WeasyPrint missing."""
    try:
        from weasyprint import HTML

        return HTML(string=html).write_pdf()
    except Exception as exc:  # pragma: no cover - optional dep / system libs
        logger.warning("PDF rendering unavailable (%s).", exc)
        return None

