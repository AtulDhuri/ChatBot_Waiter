"""Department display icons.

The icon is stored on the departments row when available. This mapping is
used to backfill existing rows and to give ad-hoc menu departments a sensible
default without requiring a master-data edit.
"""
from __future__ import annotations

import re
from typing import Optional

_RULES = [
    (r"soup|shorba|broth", "🥣"),
    (r"tandoor|kebab|tikka|grill|bbq", "🔥"),
    (r"bread|naan|roti|paratha", "🫓"),
    (r"rice|biryani|pulao", "🍛"),
    (r"chinese|noodle|hakka|manchurian", "🥡"),
    (r"drink|beverage|juice|coffee|tea|chai|lassi|bar|mocktail", "🥤"),
    (r"sweet|dessert|ice ?cream|gulab", "🍨"),
    (r"salad", "🥗"),
    (r"pizza", "🍕"),
    (r"burger", "🍔"),
    (r"curry|gravy|dal|paneer|masala", "🍲"),
    (r"starter|appetizer|snack", "🍢"),
    (r"main course|main|thali", "🍛"),
    (r"chicken|mutton|fish|prawn|meat|egg", "🍗"),
    (r"breakfast", "🍳"),
]
DEFAULT_ICON = "🍽️"


def icon_for_department(name: Optional[str]) -> str:
    value = (name or "").strip().lower()
    for pattern, icon in _RULES:
        if re.search(pattern, value):
            return icon
    return DEFAULT_ICON