"""The restaurant's operational day.

A day runs from BUSINESS_DAY_CUTOFF_HOUR (04:00 by default) to the same hour
next morning, in the restaurant's timezone, so a table that orders before
midnight and pays after it stays on one day. Used by operational screens and
order numbers. Invoices and GST reports use the calendar date.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict
from zoneinfo import ZoneInfo

from app.config import settings


def today() -> date:
    now = datetime.now(ZoneInfo(settings.room_bill_timezone))
    return (now - timedelta(hours=settings.business_day_cutoff_hour)).date()


def sql(column: str) -> str:
    """SQL expression for the business day of a timestamptz column.

    ``column`` must be a fixed column name. Bind ``params()`` with it.
    """
    return f"(({column} AT TIME ZONE :bd_tz) - make_interval(hours => :bd_cutoff))::date"


def params() -> Dict[str, Any]:
    return {"bd_tz": settings.room_bill_timezone, "bd_cutoff": settings.business_day_cutoff_hour}
