"""Tenant-level subscription: evaluation, grace period, caching and renewal.

The subscription lives on the ``tenants`` row, so every user of a tenant sees
the same state. ``evaluate`` is a pure function (easy to reason about and
test); everything that touches the database goes through this module so the
rules are defined in exactly one place.

Stored ``subscription_status`` is TRIAL / ACTIVE / EXPIRED / SUSPENDED.
The *effective* state is derived from the end date at request time, so no
cron job is needed to flip a tenant to EXPIRED:

    today <= end date                   -> TRIAL / ACTIVE   (allowed)
    end date < today <= end + grace     -> GRACE            (allowed + warning)
    today > end + grace                 -> EXPIRED          (blocked)

Dates are compared as calendar days in ``settings.subscription_timezone``, so
an end date of 05-Jan with 3 grace days allows 06, 07 and 08 Jan and blocks 09.
"""
from __future__ import annotations

import calendar
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Dict, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings

logger = logging.getLogger("waiter.subscription")

EXPIRED_MESSAGE = "Subscription expired. Please renew your plan to continue."
SUSPENDED_MESSAGE = "Account suspended. Please contact support."
NO_PLAN_MESSAGE = "No active plan. Choose a plan to get started."
MAX_RENEWAL_MONTHS = 60

# Plan code -> months, used when a caller renews by plan instead of duration.
# The subscription_plans table is the long-term source; this is only a default
# for installs where the table has not been customised.
_DEFAULT_PLAN_MONTHS = {"MONTHLY": 1, "YEARLY": 12}


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def _tz() -> tzinfo:
    name = (settings.subscription_timezone or "UTC").strip()
    if name.upper() == "UTC":
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # unknown zone or tzdata missing (common on Windows)
        logger.warning("Unknown SUBSCRIPTION_TIMEZONE %r; using UTC.", name)
        return timezone.utc


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def add_months(value: datetime, months: int) -> datetime:
    """Calendar-aware month addition (31-Jan + 1 month = 28/29-Feb)."""
    index = value.month - 1 + months
    year = value.year + index // 12
    month = index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


# ---------------------------------------------------------------------------
# Evaluation (pure)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SubscriptionState:
    tenant_id: int
    plan: str                      # plan code, e.g. TRIAL / MONTHLY / YEARLY
    plan_name: str
    status: str                    # stored: TRIAL / ACTIVE / EXPIRED / SUSPENDED
    effective_status: str          # TRIAL / ACTIVE / GRACE / EXPIRED / SUSPENDED
    start_date: datetime
    end_date: datetime
    grace_period_days: int
    days_remaining: int            # whole days until end date (0 once past)
    in_grace: bool
    grace_days_remaining: int      # days left in grace (0 outside grace)
    grace_ends_on: date
    allowed: bool
    message: Optional[str]         # block reason, or warning while in grace

    @property
    def blocked(self) -> bool:
        return not self.allowed

    @property
    def warning(self) -> Optional[str]:
        return self.message if self.allowed else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tenantId": self.tenant_id,
            "plan": self.plan,
            "planName": self.plan_name,
            "status": self.effective_status,
            "storedStatus": self.status,
            # A tenant that never chose a plan has no meaningful period.
            "startDate": None if self.effective_status == "NO_PLAN" else self.start_date.isoformat(),
            "endDate": None if self.effective_status == "NO_PLAN" else self.end_date.isoformat(),
            "daysRemaining": self.days_remaining,
            "gracePeriod": {
                "days": self.grace_period_days,
                "active": self.in_grace,
                "daysRemaining": self.grace_days_remaining,
                "endsOn": self.grace_ends_on.isoformat(),
            },
            "accessAllowed": self.allowed,
            "message": self.message,
        }


def evaluate(
    *,
    tenant_id: int,
    status: str,
    plan: str,
    start_date: datetime,
    end_date: datetime,
    plan_name: Optional[str] = None,
    grace_period_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> SubscriptionState:
    grace = settings.subscription_grace_days if grace_period_days is None else max(0, int(grace_period_days))
    status = (status or "TRIAL").upper()
    tz = _tz()
    today = (now or now_utc()).astimezone(tz).date()
    end_day = _aware(end_date).astimezone(tz).date()
    grace_end = end_day + timedelta(days=grace)
    days_remaining = max(0, (end_day - today).days)

    def build(effective: str, allowed: bool, message: Optional[str], in_grace: bool = False, grace_left: int = 0):
        return SubscriptionState(
            tenant_id=tenant_id, plan=plan or status, plan_name=plan_name or plan or status, status=status, effective_status=effective,
            start_date=start_date, end_date=end_date, grace_period_days=grace,
            days_remaining=days_remaining, in_grace=in_grace, grace_days_remaining=grace_left,
            grace_ends_on=grace_end, allowed=allowed, message=message,
        )

    if status == "SUSPENDED":
        return build("SUSPENDED", False, SUSPENDED_MESSAGE)
    if status == "PENDING":
        # Signed up but never bought a plan.
        plan_name = "No active plan"
        return build("NO_PLAN", False, NO_PLAN_MESSAGE)
    if status == "EXPIRED":
        # Explicitly expired (e.g. set by an operator); renewal is the only way out.
        return build("EXPIRED", False, EXPIRED_MESSAGE)
    if today <= end_day:
        return build(status, True, None)
    if today <= grace_end:
        left = (grace_end - today).days
        return build(
            "GRACE", True,
            f"Your subscription expired on {end_day.isoformat()}. "
            f"Access will be blocked in {left + 1} day(s) unless you renew.",
            in_grace=True, grace_left=left + 1,
        )
    return build("EXPIRED", False, EXPIRED_MESSAGE)


def _state_from_row(row: Dict[str, Any]) -> SubscriptionState:
    return evaluate(
        tenant_id=int(row["id"]),
        status=row["subscription_status"],
        plan=row.get("plan_type") or row["subscription_status"],
        plan_name=row.get("plan_name"),
        start_date=row["subscription_start_date"],
        end_date=row["subscription_end_date"],
        grace_period_days=row.get("grace_period_days"),
    )


# ---------------------------------------------------------------------------
# Reads + per-process cache
# ---------------------------------------------------------------------------
# Cached per tenant (not per token) so every user of a tenant shares one entry.
# Renewals invalidate the local entry; other workers pick the change up within
# the TTL. Keep the TTL short: it is the worst-case delay for an operator
# suspending a tenant on a different worker.

_CACHE_TTL = 15.0
_CACHE_MAX = 5000
_CACHE: Dict[int, tuple[float, Dict[str, Any]]] = {}

_TENANT_QUERY = text("""
    SELECT t.id, t.restaurant_name, t.restaurant_slug, t.subscription_status, t.plan_type,
           p.name AS plan_name, t.subscription_start_date, t.subscription_end_date,
           t.grace_period_days
    FROM tenants t LEFT JOIN subscription_plans p ON p.code = t.plan_type
    WHERE t.id = :tid
""")


def invalidate_tenant(tenant_id: int) -> None:
    _CACHE.pop(int(tenant_id), None)


async def _load_row(db: AsyncSession, tenant_id: int) -> Optional[Dict[str, Any]]:
    row = (await db.execute(_TENANT_QUERY, {"tid": int(tenant_id)})).mappings().first()
    return dict(row) if row else None


async def get_state(db: AsyncSession, tenant_id: int, *, use_cache: bool = True) -> Optional[SubscriptionState]:
    """Return the tenant's current state, or None if the tenant does not exist.

    The raw row is cached, not the state, so grace/expiry flips at midnight
    without waiting for the cache to turn over.
    """
    tid = int(tenant_id)
    if use_cache:
        hit = _CACHE.get(tid)
        if hit and hit[0] > time.monotonic():
            return _state_from_row(hit[1])
    row = await _load_row(db, tid)
    if row is None:
        _CACHE.pop(tid, None)
        return None
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[tid] = (time.monotonic() + _CACHE_TTL, row)
    return _state_from_row(row)


async def get_state_standalone(tenant_id: int) -> Optional[SubscriptionState]:
    """Same as get_state but opens its own session (for middleware)."""
    hit = _CACHE.get(int(tenant_id))
    if hit and hit[0] > time.monotonic():
        return _state_from_row(hit[1])
    from app.db.database import session_scope
    async with session_scope() as db:
        return await get_state(db, tenant_id)


def block_code(state: SubscriptionState) -> str:
    return {
        "SUSPENDED": "SUBSCRIPTION_SUSPENDED",
        "NO_PLAN": "SUBSCRIPTION_REQUIRED",
    }.get(state.effective_status, "SUBSCRIPTION_EXPIRED")


def block_error(state: SubscriptionState) -> HTTPException:
    """402 with a stable machine-readable code in a header."""
    return HTTPException(
        status_code=402,
        detail=state.message or EXPIRED_MESSAGE,
        headers={"X-Subscription-Code": block_code(state)},
    )


def ensure_allowed(state: Optional[SubscriptionState]) -> Optional[SubscriptionState]:
    """Raise 402 if the subscription blocks access. A missing tenant is not
    this layer's concern (callers already reject unknown users)."""
    if state is not None and state.blocked:
        raise block_error(state)
    return state


# ---------------------------------------------------------------------------
# Renewal
# ---------------------------------------------------------------------------

async def renew_subscription(
    db: AsyncSession,
    tenant_id: int,
    duration_in_months: int,
    *,
    plan_code: Optional[str] = None,
    amount: Optional[float] = None,
    currency: Optional[str] = None,
    payment_ref: Optional[str] = None,
    performed_by: Optional[str] = None,
) -> SubscriptionState:
    """Renew a tenant's subscription.

    * Still running (end date >= now): the new period starts at the existing
      end date, so no paid time is lost.
    * Already past the end date (including the grace period), or still on a
      free trial: the new period starts now and any unused trial is dropped.

    Sets status ACTIVE and rewrites start/end dates. The tenant row is locked
    for the duration of the transaction, so two concurrent renewals add up
    instead of overwriting each other.
    """
    if isinstance(duration_in_months, bool) or not isinstance(duration_in_months, int):
        raise ValueError("durationInMonths must be an integer.")
    if not 1 <= duration_in_months <= MAX_RENEWAL_MONTHS:
        raise ValueError(f"durationInMonths must be between 1 and {MAX_RENEWAL_MONTHS}.")

    row = (await db.execute(text(
        "SELECT id, plan_type, subscription_status, subscription_end_date FROM tenants WHERE id = :tid FOR UPDATE"
    ), {"tid": int(tenant_id)})).mappings().first()
    if row is None:
        raise LookupError("Tenant not found.")

    now = now_utc()
    previous_end = row["subscription_end_date"]
    # Extend from the old end date only when a real, unexpired plan exists. A
    # tenant with no plan yet (PENDING) always starts now. A free trial is not
    # a paid plan: buying during a trial ends it and the paid period starts now.
    if row["subscription_status"] not in ("PENDING", "EXPIRED", "SUSPENDED", "TRIAL") and _aware(previous_end) >= now:
        period_start = _aware(previous_end)
    else:
        period_start = now
    period_end = add_months(period_start, duration_in_months)
    plan = (plan_code or "").strip().upper() or _plan_for_months(duration_in_months)

    await db.execute(text("""
        UPDATE tenants SET subscription_status='ACTIVE', plan_type=:plan,
               subscription_start_date=:s, subscription_end_date=:e
        WHERE id=:tid"""), {"plan": plan, "s": period_start, "e": period_end, "tid": int(tenant_id)})
    # Legacy mirror, still read by older code paths.
    await db.execute(text("UPDATE restaurants SET subscription_status='ACTIVE' WHERE tenant_id=:tid"),
                     {"tid": int(tenant_id)})
    await db.execute(text("""
        INSERT INTO subscription_history
          (tenant_id, event_type, plan_code, duration_months, previous_end_date,
           period_start, period_end, amount, currency, payment_ref, performed_by)
        VALUES (:tid,'RENEWED',:plan,:months,:prev,:s,:e,:amount,:currency,:ref,:by)"""), {
        "tid": int(tenant_id), "plan": plan, "months": duration_in_months, "prev": previous_end,
        "s": period_start, "e": period_end, "amount": amount, "currency": currency,
        "ref": payment_ref, "by": performed_by,
    })
    invalidate_tenant(tenant_id)
    state = await get_state(db, tenant_id, use_cache=False)
    assert state is not None
    return state


def _plan_for_months(months: int) -> str:
    for code, m in _DEFAULT_PLAN_MONTHS.items():
        if m == months:
            return code
    return "MONTHLY" if months < 12 else "YEARLY"


async def get_history(db: AsyncSession, tenant_id: int, limit: int = 50) -> list[Dict[str, Any]]:
    rows = (await db.execute(text("""
        SELECT id, event_type, plan_code, duration_months, previous_end_date,
               period_start, period_end, amount, currency, payment_ref, performed_by, created_at
        FROM subscription_history WHERE tenant_id=:tid ORDER BY created_at DESC, id DESC LIMIT :n"""),
        {"tid": int(tenant_id), "n": max(1, min(limit, 200))})).mappings().all()
    return [{k: (v.isoformat() if isinstance(v, datetime) else (float(v) if k == "amount" and v is not None else v))
             for k, v in dict(r).items()} for r in rows]


async def list_plans(db: AsyncSession) -> list[Dict[str, Any]]:
    """Plans an admin can choose from (the free trial is not purchasable)."""
    rows = (await db.execute(text("""
        SELECT code, name, duration_months, price, currency
        FROM subscription_plans WHERE active AND code <> 'TRIAL'
        ORDER BY duration_months, code"""))).mappings().all()
    return [{"code": r["code"], "name": r["name"], "durationMonths": r["duration_months"],
             "price": float(r["price"]), "currency": r["currency"]} for r in rows]