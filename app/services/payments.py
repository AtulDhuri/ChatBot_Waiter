"""UPI display-payment helpers.

Builds a standard UPI deep-link ("upi://pay?...") that any UPI app
(GPay, PhonePe, Paytm, BHIM, bank apps) can parse when encoded as a QR.
This is a *display* payment: the guest pays and the restaurant confirms
receipt in their own UPI app. No gateway, no secrets, no webhooks.

Spec reference: NPCI UPI deep-linking / QR (pa, pn, am, cu, tn parameters).
"""
from __future__ import annotations

from urllib.parse import quote
from typing import Optional

from sqlalchemy import text

from app.config import settings


def build_upi_uri(
    payee_vpa: str,
    payee_name: str,
    amount: float,
    note: Optional[str] = None,
    currency: str = "INR",
) -> str:
    """Return a UPI deep-link string for the given payee and amount.

    - pa: payee address (VPA, e.g. name@bank)
    - pn: payee name
    - am: amount (two decimals)
    - cu: currency (UPI only supports INR today)
    - tn: transaction note (e.g. "Table 12 - Seaside Grill")
    """
    params = [
        ("pa", payee_vpa),
        ("pn", payee_name),
        ("am", f"{amount:.2f}"),
        ("cu", currency),
    ]
    if note:
        # UPI apps cap the note at 50 chars; shorter also keeps the QR less dense.
        params.append(("tn", note[:50]))
    # Keep "@" literal in the VPA: the NPCI format uses pa=name@bank and some
    # UPI apps reject the percent-encoded form (name%40bank).
    query = "&".join(
        f"{k}={quote(str(v), safe='@' if k == 'pa' else '')}" for k, v in params
    )
    return f"upi://pay?{query}"


async def outlet_upi(db, restaurant) -> tuple[str, str]:
    """(VPA, payee name) for an outlet; ("", "") when it has none.

    The .env payee is used only while the server has a single outlet. With
    more than one it would send a business's money to someone else.
    """
    if not restaurant:
        return "", ""
    name = restaurant.get("upi_name") or ""
    if restaurant.get("upi_vpa"):
        return restaurant["upi_vpa"], name or restaurant.get("name") or settings.restaurant_name
    outlets = (await db.execute(text("SELECT count(*) FROM restaurants"))).scalar_one()
    if outlets != 1 or not settings.upi_vpa:
        return "", ""
    return settings.upi_vpa, (
        name or settings.upi_payee_name or restaurant.get("name") or settings.restaurant_name)


def is_valid_vpa(vpa: Optional[str]) -> bool:
    """Loose validation: a UPI VPA looks like 'handle@provider'."""
    if not vpa or "@" not in vpa:
        return False
    local, _, provider = vpa.partition("@")
    return bool(local) and bool(provider)
