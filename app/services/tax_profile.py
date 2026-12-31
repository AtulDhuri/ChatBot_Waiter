"""Per-outlet tax configuration and the one tax calculation.

Stored in ``restaurant_settings`` under ``tax_profile``. While it is missing or
disabled, orders keep using the environment tax rates and no invoices are issued.
Rates are always what the restaurant entered; nothing here defaults them.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SETTING_KEY = "tax_profile"
KINDS = ("food", "beverage", "alcohol")
PAISA = Decimal("0.01")
ZERO = Decimal("0.00")
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_PREFIX_RE = re.compile(r"^[A-Z0-9-]{1,8}$")


def money(value: Any) -> Decimal:
    return Decimal(str(value or 0)).quantize(PAISA, rounding=ROUND_HALF_UP)


def payable(total: Any, profile: Optional["TaxProfile"]) -> float:
    """The amount to ask a guest for: rounded to the rupee if so configured."""
    if profile and profile.round_off:
        return float(money(total).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return float(money(total))


def valid_gstin(value: str) -> bool:
    """Format plus the standard mod-36 check digit."""
    if not GSTIN_RE.match(value):
        return False
    chars = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    total = 0
    for i, ch in enumerate(value[:14]):
        product = chars.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return chars[(36 - total % 36) % 36] == value[14]


class TaxClass(BaseModel):
    """How one kind of item is taxed.

    ``non_gst`` covers supplies outside GST (e.g. liquor); its rate is the
    state levy, reported as "other tax".
    """

    treatment: Literal["taxable", "nil", "exempt", "non_gst"]
    rate: Decimal = Field(default=Decimal("0"), ge=0, le=100, max_digits=6, decimal_places=3)
    hsn_sac: str = Field(default="", max_length=8, pattern=r"^\d{0,8}$")

    @model_validator(mode="after")
    def _rate_matches_treatment(self):
        if self.treatment == "taxable" and self.rate <= 0:
            raise ValueError("A taxable class needs a GST rate above zero.")
        if self.treatment in ("nil", "exempt") and self.rate:
            raise ValueError("Nil-rated and exempt classes cannot have a rate.")
        return self


class TaxProfile(BaseModel):
    enabled: bool = True
    registration: Literal["regular", "composition", "unregistered"]
    legal_name: str = Field(min_length=2, max_length=160)
    address: str = Field(min_length=5, max_length=400)
    gstin: str = ""
    timezone: str = "Asia/Kolkata"
    invoice_prefix: str = "RES"
    credit_note_prefix: str = "CN"
    number_width: int = Field(default=6, ge=3, le=8)
    round_off: bool = False
    payment_modes: List[str] = Field(default_factory=lambda: ["cash", "upi", "card", "other"])
    classes: Dict[Literal["food", "beverage", "alcohol"], TaxClass]

    @field_validator("gstin", "invoice_prefix", "credit_note_prefix")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("legal_name", "address")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @field_validator("payment_modes")
    @classmethod
    def _modes(cls, value: List[str]) -> List[str]:
        clean = [m.strip().lower()[:20] for m in value if m.strip()]
        return list(dict.fromkeys(clean + ["other"]))

    @model_validator(mode="after")
    def _consistent(self):
        if self.registration == "unregistered":
            if self.gstin:
                raise ValueError("An unregistered business cannot show a GSTIN.")
        elif not valid_gstin(self.gstin):
            raise ValueError("Enter a valid 15-character GSTIN.")
        try:
            ZoneInfo(self.timezone)
        except Exception as exc:
            raise ValueError("Unknown timezone.") from exc
        for prefix in (self.invoice_prefix, self.credit_note_prefix):
            if not _PREFIX_RE.match(prefix):
                raise ValueError("A series prefix is 1-8 letters, digits or hyphens.")
            # PREFIX/YY-YY/NNNNNN, limited to 16 characters by CGST rule 46(b).
            if len(prefix) + 7 + self.number_width > 16:
                raise ValueError(
                    f"'{prefix}' with {self.number_width} digits exceeds the 16-character "
                    "invoice number limit."
                )
        if self.invoice_prefix == self.credit_note_prefix:
            raise ValueError("Invoices and credit notes need different prefixes.")
        missing = [k for k in KINDS if k not in self.classes]
        if missing:
            raise ValueError(f"Set the tax treatment for: {', '.join(missing)}.")
        return self

    def treatment_for(self, kind: str) -> tuple[str, Decimal, str]:
        """(treatment, rate percent, HSN/SAC) actually applied to ``kind``."""
        cls = self.classes[kind if kind in KINDS else "food"]
        # Only a regular GST registrant may collect GST from a customer.
        if self.registration != "regular" and cls.treatment != "non_gst":
            return "no_gst", Decimal("0"), cls.hsn_sac
        return cls.treatment, cls.rate, cls.hsn_sac


async def load(db: AsyncSession, restaurant_id: int) -> Optional[TaxProfile]:
    raw = (await db.execute(text(
        "SELECT setting_value FROM restaurant_settings "
        "WHERE restaurant_id = :rid AND setting_key = :key"
    ), {"rid": restaurant_id, "key": SETTING_KEY})).scalar()
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = json.loads(raw)
    return TaxProfile.model_validate(raw)


async def rules_for(db: AsyncSession, restaurant_id: int) -> Optional[TaxProfile]:
    """The profile to price orders with, or None for the legacy env rates."""
    profile = await load(db, restaurant_id)
    return profile if profile and profile.enabled else None


async def save(
    db: AsyncSession, restaurant_id: int, profile: TaxProfile, user_id: Optional[int]
) -> None:
    await db.execute(text("""
        INSERT INTO restaurant_settings (restaurant_id, setting_key, setting_value, updated_by)
        VALUES (:rid, :key, CAST(:value AS JSONB), :by)
        ON CONFLICT (restaurant_id, setting_key) DO UPDATE
            SET setting_value = EXCLUDED.setting_value,
                updated_by = EXCLUDED.updated_by, updated_at = now()
    """), {"rid": restaurant_id, "key": SETTING_KEY,
           "value": profile.model_dump_json(), "by": user_id})


def tax_on(taxable: Decimal, treatment: str, rate: Decimal) -> Dict[str, Decimal]:
    """Tax on one rate group. CGST and SGST are each half the rate, so equal."""
    cgst = sgst = other = ZERO
    if treatment == "taxable":
        cgst = sgst = money(taxable * rate / 200)
    elif treatment == "non_gst":
        other = money(taxable * rate / 100)
    return {"cgst": cgst, "sgst": sgst, "igst": ZERO, "other": other}
