"""Data-access layer. All raw SQL lives here so services stay DB-agnostic."""
from __future__ import annotations

import json
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from zoneinfo import ZoneInfo
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services import business_day

# ---------------------------------------------------------------------------
# In-process menu cache
# ---------------------------------------------------------------------------
# Menu data changes only on re-upload or availability toggle — both of which
# call invalidate_menu_cache() to clear the entry immediately.  Between those
# writes the same SELECT fires on every /menu and /manager/setup-data request
# (one per customer page-load), paying a full Supabase round-trip each time.
#
# A simple dict cache keyed on restaurant_id eliminates that round-trip on
# warm hits.  TTL is 60 s as a
# safety net in case an invalidation is missed; it matches the public
# Cache-Control max-age already set on /menu responses.
#
# The cache is per-process and not shared across workers — consistent with the
# auth cache posture.  A stale hit is at most 60 s old.

_MENU_CACHE: dict[int, tuple[float, list]] = {}  # rid -> (expires_at, rows)
_MENU_CACHE_TTL = 60          # seconds
_MENU_CACHE_MAX = 500         # restaurants; prevents unbounded growth


def _menu_cache_get(restaurant_id: int) -> Optional[list]:
    entry = _MENU_CACHE.get(restaurant_id)
    if entry and entry[0] > time.monotonic():
        return entry[1]
    _MENU_CACHE.pop(restaurant_id, None)
    return None


def _menu_cache_set(restaurant_id: int, rows: list) -> None:
    if len(_MENU_CACHE) >= _MENU_CACHE_MAX:
        cutoff = time.monotonic()
        expired = [k for k, (exp, _) in _MENU_CACHE.items() if exp <= cutoff]
        for k in expired[:max(1, _MENU_CACHE_MAX // 10)]:
            _MENU_CACHE.pop(k, None)
        if len(_MENU_CACHE) >= _MENU_CACHE_MAX:
            for k in list(_MENU_CACHE)[: _MENU_CACHE_MAX // 10]:
                _MENU_CACHE.pop(k, None)
    _MENU_CACHE[restaurant_id] = (time.monotonic() + _MENU_CACHE_TTL, rows)


def invalidate_menu_cache(restaurant_id: int) -> None:
    """Drop the cached menu for *restaurant_id*.

    Call this whenever menu_items rows change:
      - clear_menu_items / insert_menu_items  (re-upload)
      - set_menu_item_available               (availability toggle)
    """
    _MENU_CACHE.pop(restaurant_id, None)

def _as_date(value: Optional[str]) -> Optional[date]:
    """Coerce a 'YYYY-MM-DD' string (or date/datetime) to a datetime.date.

    asyncpg binds Python values by type, not by SQL cast, so a date filter
    must be passed a real date object — a bare string raises a DataError
    ('str' object has no attribute 'toordinal'). Returns None for falsy input
    so callers can skip the filter.
    """
    if not value:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise HTTPException(status_code=422, detail="Dates must be valid and in YYYY-MM-DD form.")


# ---- Restaurants ---------------------------------------------------------

async def get_or_create_restaurant(
    session: AsyncSession, slug: str, name: str, update_name: bool = False,
    start_trial: bool = True,
) -> int:
    """Return the restaurant id for ``slug``, creating it if needed.

    The slug is the stable tenant identity (unique). ``name`` is the display
    name and may be shared across outlets. Pass ``update_name=True`` to refresh
    the display name of an existing restaurant (e.g. on menu re-upload).
    """
    # Atomic upsert on the UNIQUE(slug) constraint. This avoids a
    # SELECT-then-INSERT race where two concurrent uploads could both create a
    # row for the same slug (and guarantees exactly one tenant per slug).
    # ON CONFLICT updates the name only when update_name is requested;
    # otherwise it's a no-op update that still returns the existing id.
    row = (
        await session.execute(
            text(
                """
                INSERT INTO restaurants (slug, name)
                VALUES (:slug, :name)
                ON CONFLICT (slug) DO UPDATE
                    SET name = CASE
                        WHEN :update_name THEN EXCLUDED.name
                        ELSE restaurants.name
                    END
                RETURNING id
                """
            ),
            {"slug": slug, "name": name, "update_name": bool(update_name and name)},
        )
    ).first()
    restaurant_id = row[0]
    await ensure_tenant_outlet(session, restaurant_id, name, slug, start_trial=start_trial)
    return restaurant_id


async def ensure_tenant_outlet(
    session: AsyncSession, restaurant_id: int, name: str, slug: str,
    start_trial: bool = True,
) -> None:
    """Keep the tenant/outlet ownership model synchronized with legacy rows."""
    # tenants owns the subscription. A brand-new tenant has NO plan (status
    # PENDING) until the admin chooses and pays for one. If SUBSCRIPTION_TRIAL_DAYS
    # is set above 0 it starts a free trial instead. An existing tenant's
    # subscription is never touched here (only its display name/slug).
    # start_trial=False (admin chose to skip the trial at signup) behaves like
    # SUBSCRIPTION_TRIAL_DAYS=0 for this tenant.
    trial_days = settings.subscription_trial_days if start_trial else 0
    created = (await session.execute(text("""INSERT INTO tenants
        (id, restaurant_name, restaurant_slug, subscription_status, plan_type,
         subscription_start_date, subscription_end_date)
        VALUES (:id,:name,:slug,:status,:plan, now(), now() + make_interval(days => :trial_days))
        ON CONFLICT (id) DO UPDATE SET restaurant_name=EXCLUDED.restaurant_name,
          restaurant_slug=EXCLUDED.restaurant_slug
        RETURNING (xmax = 0) AS inserted, subscription_start_date, subscription_end_date"""), {
        "id": restaurant_id, "name": name, "slug": slug, "trial_days": trial_days,
        "status": "TRIAL" if trial_days > 0 else "PENDING",
        "plan": "TRIAL" if trial_days > 0 else "NONE",
    })).mappings().first()
    if created and created["inserted"] and trial_days > 0:
        await session.execute(text("""INSERT INTO subscription_history
            (tenant_id, event_type, plan_code, period_start, period_end, performed_by)
            VALUES (:id,'TRIAL_STARTED','TRIAL',:s,:e,'system')"""), {
            "id": restaurant_id,
            "s": created["subscription_start_date"], "e": created["subscription_end_date"],
        })
    await session.execute(text("""INSERT INTO outlets
        (id,tenant_id,outlet_name,outlet_slug,legacy_restaurant_id)
        VALUES (:id,:id,:name,:slug,:id)
        ON CONFLICT (id) DO UPDATE SET tenant_id=EXCLUDED.tenant_id,
          outlet_name=EXCLUDED.outlet_name,outlet_slug=EXCLUDED.outlet_slug"""), {
        "id": restaurant_id, "name": name, "slug": slug
    })
    await session.execute(text("UPDATE restaurants SET tenant_id=:id WHERE id=:id"), {"id": restaurant_id})


async def get_restaurant_by_slug(
    session: AsyncSession, slug: str
) -> Optional[Dict[str, Any]]:
    row = (
        await session.execute(
            text(
                "SELECT id, slug, name, upi_vpa, upi_name, payment_mode, subscription_status "
                "FROM restaurants WHERE slug = :slug"
            ),
            {"slug": slug},
        )
    ).mappings().first()
    return dict(row) if row else None


async def get_restaurant_by_id(
    session: AsyncSession, restaurant_id: int
) -> Optional[Dict[str, Any]]:
    row = (
        await session.execute(
            text(
                "SELECT id, slug, name, upi_vpa, upi_name, payment_mode, subscription_status "
                "FROM restaurants WHERE id = :rid"
            ),
            {"rid": restaurant_id},
        )
    ).mappings().first()
    return dict(row) if row else None


async def set_restaurant_payment_mode(
    session: AsyncSession, slug: str, payment_mode: str
) -> None:
    if payment_mode not in ("prepaid", "postpaid"):
        raise ValueError("Unsupported payment mode")
    await session.execute(
        text("UPDATE restaurants SET payment_mode = :mode WHERE slug = :slug"),
        {"mode": payment_mode, "slug": slug},
    )


async def set_restaurant_upi(
    session: AsyncSession, slug: str, upi_vpa: str, upi_name: str
) -> None:
    await session.execute(
        text(
            "UPDATE restaurants SET upi_vpa = :vpa, upi_name = :name "
            "WHERE slug = :slug"
        ),
        {"vpa": upi_vpa, "name": upi_name, "slug": slug},
    )


async def get_receipt_profile(
    session: AsyncSession, restaurant_id: int
) -> Dict[str, Any]:
    """Return the restaurant's printed-receipt header fields as a dict.

    Always returns a dict (empty when nothing has been configured yet) so
    callers can treat every field as optional.
    """
    row = (
        await session.execute(
            text("SELECT receipt_profile FROM restaurants WHERE id = :rid"),
            {"rid": restaurant_id},
        )
    ).mappings().first()
    if not row:
        return {}
    profile = row.get("receipt_profile")
    return dict(profile) if isinstance(profile, dict) else {}


async def set_receipt_profile(
    session: AsyncSession, restaurant_id: int, profile: Dict[str, Any]
) -> Dict[str, Any]:
    """Persist the receipt header fields (overwrites the whole blob)."""
    await session.execute(
        text(
            "UPDATE restaurants SET receipt_profile = CAST(:profile AS JSONB) "
            "WHERE id = :rid"
        ),
        {"rid": restaurant_id, "profile": json.dumps(profile or {})},
    )
    return profile or {}


# ---- Documents (vector store) -------------------------------------------

async def clear_documents(session: AsyncSession, restaurant_id: int) -> None:
    await session.execute(
        text("DELETE FROM documents WHERE restaurant_id = :rid"),
        {"rid": restaurant_id},
    )


async def insert_documents(
    session: AsyncSession,
    restaurant_id: int,
    chunks: List[str],
    embeddings: List[List[float]],
    metadatas: List[Dict[str, Any]],
) -> int:
    inserted = 0
    for content, embedding, meta in zip(chunks, embeddings, metadatas):
        await session.execute(
            text(
                "INSERT INTO documents (restaurant_id, content, embedding, metadata) "
                "VALUES (:rid, :content, :embedding, CAST(:metadata AS JSONB))"
            ),
            {
                "rid": restaurant_id,
                "content": content,
                # pgvector accepts the string form '[1,2,3]'.
                "embedding": "[" + ",".join(str(x) for x in embedding) + "]",
                "metadata": json.dumps(meta),
            },
        )
        inserted += 1
    return inserted


async def similarity_search(
    session: AsyncSession,
    restaurant_id: int,
    query_embedding: List[float],
    top_k: int,
) -> List[Dict[str, Any]]:
    """Cosine-distance nearest neighbours. Lower distance = more similar."""
    vector_literal = "[" + ",".join(str(x) for x in query_embedding) + "]"
    rows = (
        await session.execute(
            text(
                """
                SELECT content, metadata,
                       1 - (embedding <=> CAST(:qvec AS vector)) AS score
                FROM documents
                WHERE restaurant_id = :rid
                ORDER BY embedding <=> CAST(:qvec AS vector)
                LIMIT :k
                """
            ),
            {"qvec": vector_literal, "rid": restaurant_id, "k": top_k},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


# ---- Menu items ----------------------------------------------------------

async def clear_menu_items(session: AsyncSession, restaurant_id: int) -> None:
    await session.execute(
        text("DELETE FROM menu_items WHERE restaurant_id = :rid"),
        {"rid": restaurant_id},
    )
    invalidate_menu_cache(restaurant_id)


def _department_for(it: Dict[str, Any]) -> str:
    """Exactly one department per dish: explicit value, else category, else General."""
    for key in ("department", "category"):
        val = (it.get(key) or "").strip()
        if val:
            return val
    return "General"


async def create_menu_item(
    session: AsyncSession, restaurant_id: int, item: Dict[str, Any], currency: str
) -> Dict[str, Any]:
    row = (
        await session.execute(
            text(
                """
                INSERT INTO menu_items
                    (restaurant_id, name, description, category, department, price, currency)
                VALUES (:rid, :name, :description, :category, :department, :price, :currency)
                RETURNING id
                """
            ),
            {
                "rid": restaurant_id,
                "name": item["name"],
                "description": item.get("description"),
                "category": item.get("category"),
                "department": _department_for(item),
                "price": item.get("price"),
                "currency": currency,
            },
        )
    ).mappings().first()
    invalidate_menu_cache(restaurant_id)
    return {"id": row["id"]}


async def update_menu_item(
    session: AsyncSession, restaurant_id: int, item_id: int, item: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    row = (
        await session.execute(
            text(
                """
                UPDATE menu_items
                   SET name = :name, description = :description,
                       category = :category, department = :department, price = :price
                 WHERE id = :id AND restaurant_id = :rid
                RETURNING id
                """
            ),
            {
                "id": item_id,
                "rid": restaurant_id,
                "name": item["name"],
                "description": item.get("description"),
                "category": item.get("category"),
                "department": _department_for(item),
                "price": item.get("price"),
            },
        )
    ).mappings().first()
    invalidate_menu_cache(restaurant_id)
    return dict(row) if row else None


async def insert_menu_items(
    session: AsyncSession, restaurant_id: int, items: List[Dict[str, Any]]
) -> int:
    if not items:
        return 0
    # Build all parameter dicts first, then execute in a single round-trip
    # via executemany.  The old per-item loop fired one INSERT per row,
    # meaning a 100-item menu paid 100 Supabase round-trips.  executemany
    # batches them into one network call while keeping named-parameter safety.
    params = []
    for it in items:
        zone_prices = it.get("zone_prices") or {}
        available = it.get("available")
        params.append(
            {
                "rid": restaurant_id,
                "name": it.get("name"),
                "description": it.get("description"),
                "category": it.get("category"),
                "department": _department_for(it),
                "price": it.get("price"),
                "currency": it.get("currency", "$"),
                "zone_prices": json.dumps(zone_prices),
                # Default to available unless explicitly set False.
                "available": False if available is False else True,
            }
        )
    await session.execute(
        text(
            """
            INSERT INTO menu_items
                (restaurant_id, name, description, category, department, price,
                 currency, zone_prices, available)
            VALUES (:rid, :name, :description, :category, :department, :price,
                    :currency, CAST(:zone_prices AS JSONB), :available)
            """
        ),
        params,
    )
    # Invalidate so the next read picks up the freshly inserted items.
    invalidate_menu_cache(restaurant_id)
    return len(items)


async def get_menu_items(
    session: AsyncSession, restaurant_id: int
) -> List[Dict[str, Any]]:
    cached = _menu_cache_get(restaurant_id)
    if cached is not None:
        return cached

    rows = (
        await session.execute(
            text(
                """
                SELECT id, name, description, category,
                       COALESCE(NULLIF(btrim(department), ''),
                                NULLIF(btrim(category), ''), 'General') AS department,
                       price, currency, zone_prices, available
                FROM menu_items
                WHERE restaurant_id = :rid
                ORDER BY category NULLS LAST, name
                """
            ),
            {"rid": restaurant_id},
        )
    ).mappings().all()
    result = [dict(r) for r in rows]
    _menu_cache_set(restaurant_id, result)
    return result


async def set_menu_item_available(
    session: AsyncSession, restaurant_id: int, item_id: int, available: bool
) -> Optional[Dict[str, Any]]:
    """Toggle a single dish's availability. Returns the updated row or None."""
    row = (
        await session.execute(
            text(
                """
                UPDATE menu_items SET available = :avail
                WHERE id = :id AND restaurant_id = :rid
                RETURNING id, name, available
                """
            ),
            {"avail": available, "id": item_id, "rid": restaurant_id},
        )
    ).mappings().first()
    # Invalidate so the next read reflects the availability change immediately.
    invalidate_menu_cache(restaurant_id)
    return dict(row) if row else None


async def get_price_lookup(
    session: AsyncSession, restaurant_id: int
) -> Dict[str, Dict[str, Any]]:
    """Return {lowercased_name: {name, price}} for authoritative re-pricing.

    The server never trusts client-sent prices; it maps each cart line to the
    canonical menu item by (case-insensitive) name and uses the stored price.
    """
    rows = await get_menu_items(session, restaurant_id)
    lookup: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if r["name"]:
            # zone_prices is a JSONB map {zone: price}; coerce values to float.
            zp_raw = r.get("zone_prices") or {}
            zone_prices = {
                str(k): float(v)
                for k, v in zp_raw.items()
                if v is not None
            }
            lookup[r["name"].strip().lower()] = {
                "name": r["name"],
                "price": float(r["price"]) if r["price"] is not None else 0.0,
                "zone_prices": zone_prices,
                "category": r.get("category"),
                "available": bool(r.get("available", True)),
            }
    return lookup


# ---- Sessions / carts ----------------------------------------------------

async def create_session(
    session: AsyncSession,
    session_id: str,
    restaurant_id: int,
    table_number: str,
    customer_name: Optional[str] = None,
    order_type: str = "dine_in",
    zone: Optional[str] = None,
    device_id: Optional[str] = None,
    ua_hash: Optional[str] = None,
    ttl_seconds: int = 7200,
) -> None:
    """Create (or refresh) a session row.

    ``device_id`` lets us recognize the same browser on a later rescan and,
    together with ``ua_hash``, pins the session to one client so a replayed
    token from a different device/UA is rejected. ``ttl_seconds`` sets the
    initial inactivity window (``expires_at`` is kept sliding by
    :func:`touch_session` on each authenticated call).
    """
    await session.execute(
        text(
            """
            INSERT INTO sessions
                (id, restaurant_id, table_number, customer_name, order_type,
                 zone, device_id, ua_hash, cart, last_seen_at, expires_at)
            VALUES (
                :id, :rid, :table, :cname, :otype, :zone, :device, :ua,
                '[]'::jsonb,
                now(), now() + make_interval(secs => :ttl)
            )
            ON CONFLICT (id) DO UPDATE
                SET table_number = EXCLUDED.table_number,
                    customer_name = EXCLUDED.customer_name,
                    order_type = EXCLUDED.order_type,
                    zone = EXCLUDED.zone,
                    device_id = EXCLUDED.device_id,
                    ua_hash = EXCLUDED.ua_hash,
                    last_seen_at = now(),
                    expires_at = now() + make_interval(secs => :ttl),
                    updated_at = now()
            """
        ),
        {
            "id": session_id,
            "rid": restaurant_id,
            "table": table_number,
            "cname": customer_name,
            "otype": order_type,
            "zone": zone,
            "device": device_id,
            "ua": ua_hash,
            "ttl": ttl_seconds,
        },
    )


async def get_session_row(
    session: AsyncSession, session_id: str
) -> Optional[Dict[str, Any]]:
    row = (
        await session.execute(
            text(
                "SELECT id, restaurant_id, table_number, customer_name, "
                "order_type, zone, cart, device_id, ua_hash, "
                "last_seen_at, expires_at, "
                "(expires_at IS NOT NULL AND expires_at <= now()) AS is_expired "
                "FROM sessions WHERE id = :id"
            ),
            {"id": session_id},
        )
    ).mappings().first()
    return dict(row) if row else None


async def touch_session(
    session: AsyncSession, session_id: str, ttl_seconds: int = 7200
) -> None:
    """Slide a session's inactivity expiry forward on activity."""
    await session.execute(
        text(
            "UPDATE sessions "
            "SET last_seen_at = now(), "
            "    expires_at = now() + make_interval(secs => :ttl), "
            "    updated_at = now() "
            "WHERE id = :id"
        ),
        {"id": session_id, "ttl": ttl_seconds},
    )


async def end_session(session: AsyncSession, session_id: str) -> None:
    """Immediately expire a session (hard cutoff now).

    Called once all of a session's orders are served so the same device/table
    cannot continue it, and a new guest scanning the same QR gets a fresh
    session that can never see the previous guest's orders.
    """
    if not session_id:
        return
    await session.execute(
        text(
            "UPDATE sessions "
            "SET expires_at = now(), last_seen_at = now(), "
            "    cart = '[]'::jsonb, updated_at = now() "
            "WHERE id = :id"
        ),
        {"id": session_id},
    )


async def find_live_device_session(
    session: AsyncSession,
    restaurant_id: int,
    table_number: str,
    device_id: str,
    ua_hash: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return the most recent non-expired session for this device at this
    table, or None. Used to continue a cart when the same browser rescans.

    When ``ua_hash`` is supplied we also require the stored UA fingerprint to
    match, so a different browser (even sharing a stolen device_id) cannot
    silently continue — it gets a fresh session instead.
    """
    if not device_id:
        return None
    params: Dict[str, Any] = {
        "rid": restaurant_id,
        "tn": table_number,
        "device": device_id,
    }
    ua_clause = ""
    if ua_hash is not None:
        ua_clause = " AND ua_hash = :ua"
        params["ua"] = ua_hash
    row = (
        await session.execute(
            text(
                "SELECT id, restaurant_id, table_number, customer_name, "
                "order_type, zone, cart, device_id, ua_hash, last_seen_at, "
                "expires_at "
                "FROM sessions "
                "WHERE restaurant_id = :rid AND table_number = :tn "
                "  AND device_id = :device"
                + ua_clause +
                "  AND (expires_at IS NULL OR expires_at > now()) "
                "ORDER BY last_seen_at DESC "
                "LIMIT 1"
            ),
            params,
        )
    ).mappings().first()
    return dict(row) if row else None


# ---- QR tokens (opaque table identity) ----------------------------------

async def get_or_create_qr_token(
    session: AsyncSession,
    restaurant_id: int,
    table_number: str,
    token: str,
) -> str:
    """Return the opaque token for (tenant, table), creating it if absent.

    One durable token per physical table sticker. If the table already has a
    token we return the existing one (so re-generating a QR is idempotent and
    doesn't invalidate stickers already printed). ``token`` is the candidate
    used only when inserting a new row.
    """
    row = (
        await session.execute(
            text(
                """
                INSERT INTO qr_tokens (token, restaurant_id, table_number)
                VALUES (:token, :rid, :tn)
                ON CONFLICT (restaurant_id, table_number) DO UPDATE
                    SET active = true
                RETURNING token
                """
            ),
            {"token": token, "rid": restaurant_id, "tn": table_number},
        )
    ).first()
    return row[0]


async def get_or_create_takeaway_qr_token(
    session: AsyncSession,
    restaurant_id: int,
    token: str,
) -> str:
    """Return the durable opaque token for a restaurant's takeaway QR."""
    inserted = (
        await session.execute(
            text(
                """
                INSERT INTO qr_tokens (token, restaurant_id, table_number, token_type)
                VALUES (:token, :rid, NULL, 'takeaway')
                ON CONFLICT DO NOTHING
                RETURNING token
                """
            ),
            {"token": token, "rid": restaurant_id},
        )
    ).first()
    if inserted:
        return inserted[0]
    row = (await session.execute(text(
        "SELECT token FROM qr_tokens WHERE restaurant_id = :rid AND token_type = 'takeaway'"
    ), {"rid": restaurant_id})).first()
    return row[0]


async def resolve_qr_token(
    session: AsyncSession, token: str
) -> Optional[Dict[str, Any]]:
    """Resolve an opaque token to its tenant + table (server-side only).

    Returns a dict with restaurant_id, slug, name, table_number when the token
    exists and is active; otherwise None. The slug/id are for internal routing
    and must never be returned to the customer.
    """
    if not token:
        return None
    row = (
        await session.execute(
            text(
                "SELECT q.restaurant_id, q.table_number, q.token_type, r.slug, r.name, "
                "r.payment_mode "
                "FROM qr_tokens q "
                "JOIN restaurants r ON r.id = q.restaurant_id "
                "WHERE q.token = :token AND q.active = true"
            ),
            {"token": token},
        )
    ).mappings().first()
    return dict(row) if row else None


async def revoke_qr_token(
    session: AsyncSession, restaurant_id: int, table_number: str
) -> None:
    await session.execute(
        text(
            "UPDATE qr_tokens SET active = false "
            "WHERE restaurant_id = :rid AND table_number = :tn"
        ),
        {"rid": restaurant_id, "tn": table_number},
    )


# ---- Tables & zones ------------------------------------------------------

async def get_table_zone(
    session: AsyncSession, restaurant_id: int, table_number: str
) -> Optional[str]:
    """Return the zone for a given table, or None if the table isn't mapped.

    A None result means "use base pricing" — unregistered tables behave
    exactly like the pre-zone system.
    """
    row = (
        await session.execute(
            text(
                "SELECT zone FROM restaurant_tables "
                "WHERE restaurant_id = :rid AND table_number = :tn"
            ),
            {"rid": restaurant_id, "tn": table_number},
        )
    ).first()
    return row[0] if row else None


async def list_tables(
    session: AsyncSession, restaurant_id: int
) -> List[Dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                "SELECT id, table_number, zone FROM restaurant_tables "
                "WHERE restaurant_id = :rid ORDER BY table_number"
            ),
            {"rid": restaurant_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def upsert_table(
    session: AsyncSession, restaurant_id: int, table_number: str, zone: str
) -> Dict[str, Any]:
    """Create or update a table -> zone mapping."""
    row = (
        await session.execute(
            text(
                """
                INSERT INTO restaurant_tables (restaurant_id, table_number, zone)
                VALUES (:rid, :tn, :zone)
                ON CONFLICT (restaurant_id, table_number) DO UPDATE
                    SET zone = EXCLUDED.zone, updated_at = now()
                RETURNING id, table_number, zone
                """
            ),
            {"rid": restaurant_id, "tn": table_number, "zone": zone},
        )
    ).mappings().first()
    return dict(row)


async def replace_tables(
    session: AsyncSession, restaurant_id: int, tables: List[Dict[str, Any]]
) -> int:
    """Bulk-replace the table map (used by JSON menu ingestion).

    Deletes ALL existing tables for the restaurant first, then inserts the
    new set. This makes it idempotent: deleted tables don't linger, renamed
    tables don't leave stale rows.
    """
    await session.execute(
        text("DELETE FROM restaurant_tables WHERE restaurant_id = :rid"),
        {"rid": restaurant_id},
    )
    count = 0
    for t in tables:
        tn = (t.get("table_number") or "").strip()
        zone = (t.get("zone") or "Non-AC").strip() or "Non-AC"
        if not tn:
            continue
        await upsert_table(session, restaurant_id, tn, zone)
        count += 1
    return count


async def update_cart(
    session: AsyncSession, session_id: str, cart: List[Dict[str, Any]]
) -> None:
    await session.execute(
        text(
            "UPDATE sessions SET cart = CAST(:cart AS JSONB), updated_at = now() "
            "WHERE id = :id"
        ),
        {"id": session_id, "cart": json.dumps(cart)},
    )


# ---- Order item lifecycle --------------------------------------------------

# Item-level statuses tracked per menu item inside an order.
ITEM_PENDING   = "pending"
ITEM_ACCEPTED  = "accepted"
ITEM_PREPARING = "preparing"
ITEM_READY     = "ready"
ITEM_SERVED    = "served"
ITEM_CANCELLED = "cancelled"

ALL_ITEM_STATUSES = (
    ITEM_PENDING, ITEM_ACCEPTED, ITEM_PREPARING,
    ITEM_READY, ITEM_SERVED, ITEM_CANCELLED,
)

# Item statuses that keep an item in the active kitchen queue (prep/plating).
ACTIVE_ITEM_STATUSES = (ITEM_PENDING, ITEM_ACCEPTED, ITEM_PREPARING, ITEM_READY)

# Terminal item statuses.
TERMINAL_ITEM_STATUSES = (ITEM_SERVED, ITEM_CANCELLED)

# Order-level statuses (auto-derived from item statuses).
ORDER_NEW          = "new"
ORDER_ACCEPTED     = "accepted"
ORDER_PREPARING    = "preparing"
ORDER_READY        = "ready"
ORDER_PARTIAL      = "partially_served"
ORDER_SERVED       = "served"
ORDER_CANCELLED    = "cancelled"

# Active (kitchen-relevant) order statuses vs terminal ones.
ACTIVE_ORDER_STATUSES = ("new", "accepted", "preparing", "ready", "partially_served")
ALL_ORDER_STATUSES = ("new", "accepted", "preparing", "ready", "partially_served", "served", "cancelled")

# Items that still require kitchen work (not served, not cancelled).
KITCHEN_ACTIVE_ITEM_STATUSES = (ITEM_PENDING, ITEM_ACCEPTED, ITEM_PREPARING, ITEM_READY)

# Production View: only work the chef still has to cook (ready/served/cancelled excluded).
PRODUCTION_ITEM_STATUSES = (ITEM_PENDING, ITEM_ACCEPTED, ITEM_PREPARING)

# Per-item refund-policy keys.
REFUND_POLICY_KEY = "refund_policy"


def _compute_order_status(statuses: List[str]) -> str:
    """Derive the overall order status from its item statuses.

    Rules:
      - Cancelled items do not block completion. If every item is cancelled,
        the order is cancelled.
      - If any non-cancelled item is preparing, the order is preparing.
      - Else if any non-cancelled item is ready, the order is ready.
      - If every non-cancelled item is served, the order is served.
      - Else if some items are served while others remain active, the order is
        partially served.
      - Else (all pending/accepted) the order is new.
    """
    if not statuses:
        return ORDER_NEW

    non_cancelled = [s for s in statuses if s != ITEM_CANCELLED]
    if not non_cancelled:
        return ORDER_CANCELLED

    if all(s == ITEM_SERVED for s in non_cancelled):
        return ORDER_SERVED

    if any(s == ITEM_PREPARING for s in non_cancelled):
        return ORDER_PREPARING

    # Items still awaiting kitchen/service (neither served nor cancelled).
    remaining = [s for s in non_cancelled if s != ITEM_SERVED]
    if all(s == ITEM_READY for s in remaining):
        if any(s == ITEM_SERVED for s in non_cancelled):
            return ORDER_PARTIAL
        return ORDER_READY

    if any(s == ITEM_READY for s in remaining) and not any(
        s == ITEM_SERVED for s in non_cancelled
    ):
        # Some dishes are ready while others are still queued: cooking is underway.
        return ORDER_PREPARING

    if any(s == ITEM_SERVED for s in non_cancelled):
        return ORDER_PARTIAL

    if any(s == ITEM_ACCEPTED for s in non_cancelled):
        return ORDER_ACCEPTED

    return ORDER_NEW


async def _lock_order(session: AsyncSession, order_id: Any) -> None:
    """Serialize concurrent item updates on the same order.

    The kitchen's bulk actions ("Mark served all") PATCH every item of an order
    in parallel. Without this lock each transaction re-reads the sibling items
    before the others commit, and the last writer can store a stale status
    (e.g. 'partially_served' for a fully served order), which then blocks the
    table from closing. Taking the parent row lock before re-reading the items
    makes each recompute see every committed sibling update (READ COMMITTED).

    FOR NO KEY UPDATE (not FOR UPDATE): the history INSERT earlier in the same
    transaction already holds a FOR KEY SHARE lock on this row through its
    foreign key. FOR UPDATE conflicts with KEY SHARE and deadlocks two parallel
    item updates; NO KEY UPDATE does not, yet still serializes the recomputes.
    """
    await session.execute(
        text("SELECT id FROM orders WHERE id = :oid FOR NO KEY UPDATE"), {"oid": order_id}
    )


async def _ensure_not_invoiced(session: AsyncSession, order_id: int) -> None:
    from app.services.invoicing import ensure_not_invoiced

    await ensure_not_invoiced(session, order_id)


async def _recompute_order_total(
    session: AsyncSession, restaurant_id: int, items: List[Dict[str, Any]]
) -> tuple[float, float, float, Dict[str, Any]]:
    """Recompute subtotal/tax/total from non-cancelled order items.

    Each kind (food/beverage/alcohol) is taxed at its own rate (see
    billing.summarize). Also returns the per-kind breakdown, which is stored on
    the order so later rate changes never alter past bills.
    """
    from app.services.billing import KINDS, summarize
    from app.services.tax_profile import rules_for

    s = summarize(items, await rules_for(session, restaurant_id))  # ignores items with status == "cancelled"
    return s["subtotal"], s["tax"], s["total"], {k: s[k] for k in KINDS}


async def create_order_items(
    session: AsyncSession,
    order_id: int,
    restaurant_id: int,
    line_items: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Insert order_items rows for a newly placed order.

    Every item starts in ``pending`` status (awaiting kitchen acceptance).
    Returns the inserted rows as dicts.
    """
    rows: List[Dict[str, Any]] = []
    # The line position is the customer's chosen serving sequence (1 = first).
    for idx, it in enumerate(line_items, start=1):
        row = (
            await session.execute(
                text(
                    """
                    INSERT INTO order_items
                        (order_id, restaurant_id, menu_item_id, name, price,
                         quantity, line_total, instructions, status,
                         previous_status, serve_order, item_type)
                    VALUES
                        (:oid, :rid, :mid, :name, :price, :qty, :lt, :instr,
                         :status, :prev, :so, :itype)
                    RETURNING id, order_id, restaurant_id, menu_item_id, name,
                              price, quantity, line_total, instructions, status,
                              previous_status, cancelled_at, cancelled_by,
                              cancel_reason, created_at, updated_at, serve_order,
                              item_type
                    """
                ),
                {
                    "so": idx,
                    "itype": it.get("item_type") if it.get("item_type") in ("food", "beverage", "alcohol") else "food",
                    "oid": order_id,
                    "rid": restaurant_id,
                    "mid": it.get("menu_item_id"),
                    "name": it.get("name", "Item"),
                    "price": float(it.get("price") or 0),
                    "qty": int(it.get("quantity") or 1),
                    "lt": float(it.get("line_total") or 0),
                    "instr": it.get("instructions") or "",
                    "status": ITEM_PENDING,
                    "prev": None,
                },
            )
        ).mappings().first()
        rows.append(dict(row) if row else {})
    return rows


async def get_order_items(
    session: AsyncSession, order_id: int
) -> List[Dict[str, Any]]:
    """Return all order_items for an order, oldest first."""
    rows = (
        await session.execute(
            text(
                """
                SELECT id, order_id, restaurant_id, menu_item_id, name, price,
                       quantity, line_total, instructions, status,
                       previous_status, cancelled_at, cancelled_by,
                       cancel_reason, created_at, updated_at, serve_order,
                       item_type
                FROM order_items
                WHERE order_id = :oid
                ORDER BY serve_order ASC NULLS LAST, created_at ASC, id ASC
                """
            ),
            {"oid": order_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def get_order_item(
    session: AsyncSession, order_item_id: int
) -> Optional[Dict[str, Any]]:
    """Return a single order_item row with its parent order_id."""
    row = (
        await session.execute(
            text(
                """
                SELECT id, order_id, restaurant_id, menu_item_id, name, price,
                       quantity, line_total, instructions, status,
                       previous_status, cancelled_at, cancelled_by,
                       cancel_reason, created_at, updated_at, serve_order
                FROM order_items
                WHERE id = :id
                """
            ),
            {"id": order_item_id},
        )
    ).mappings().first()
    return dict(row) if row else None


async def get_order_items_by_status(
    session: AsyncSession, restaurant_id: int, statuses: tuple
) -> List[Dict[str, Any]]:
    """Return active-kitchen order items across orders for a restaurant."""
    params: Dict[str, Any] = {"rid": restaurant_id}
    keys = []
    for i, s in enumerate(statuses):
        k = f"s{i}"
        params[k] = s
        keys.append(f":{k}")
    rows = (
        await session.execute(
            text(
                f"""
                SELECT oi.id, oi.order_id, oi.restaurant_id, oi.menu_item_id,
                       oi.name, oi.price, oi.quantity, oi.line_total,
                       oi.instructions, oi.status, oi.previous_status,
                       oi.cancelled_at, oi.cancelled_by, oi.cancel_reason,
                       oi.created_at, oi.updated_at, oi.serve_order,
                       o.order_no, o.table_number, o.order_type,
                       o.customer_name, o.session_id,
                       o.booking_id, o.room_number, rb.booking_no,
                       COALESCE(NULLIF(btrim(mi.department), ''),
                                NULLIF(btrim(mi.category), ''), 'General') AS department,
                       COALESCE(NULLIF(btrim(mi.category), ''), 'General') AS category
                FROM order_items oi
                JOIN orders o ON o.id = oi.order_id
                LEFT JOIN room_bookings rb ON rb.id = o.booking_id
                LEFT JOIN LATERAL (
                    SELECT m.department, m.category
                    FROM menu_items m
                    WHERE m.restaurant_id = oi.restaurant_id
                      AND (m.id = oi.menu_item_id OR lower(m.name) = lower(oi.name))
                    ORDER BY (m.id = oi.menu_item_id) DESC NULLS LAST
                    LIMIT 1
                ) mi ON true
                WHERE oi.restaurant_id = :rid
                  AND oi.status IN ({', '.join(keys)})
                ORDER BY oi.created_at ASC, oi.serve_order ASC NULLS LAST
                """
            ),
            params,
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def get_production_summary(
    session: AsyncSession, restaurant_id: int
) -> Dict[str, Any]:
    """Read-only: active order-item quantities summed per dish, grouped by department.

    "Active" means still to be cooked: pending, accepted or preparing
    (ready, served and cancelled are excluded). The department comes from the menu item, matched by id and
    falling back to name (a menu re-upload nulls order_items.menu_item_id).
    Dishes with no menu match land under 'General'.
    """
    params: Dict[str, Any] = {"rid": restaurant_id}
    keys = []
    for i, s in enumerate(PRODUCTION_ITEM_STATUSES):
        params[f"s{i}"] = s
        keys.append(f":s{i}")
    rows = (
        await session.execute(
            text(
                f"""
                SELECT oi.id, oi.name, oi.quantity, oi.status, o.id AS order_id,
                       o.table_number, o.order_type, o.order_no,
                       COALESCE(oi.created_at, o.created_at) AS placed_at,
                       COALESCE(NULLIF(btrim(mi.department), ''),
                                NULLIF(btrim(mi.category), ''), 'General') AS department
                FROM order_items oi
                JOIN orders o ON o.id = oi.order_id
                LEFT JOIN LATERAL (
                    SELECT m.department, m.category FROM menu_items m
                    WHERE m.restaurant_id = oi.restaurant_id
                      AND (m.id = oi.menu_item_id OR lower(m.name) = lower(oi.name))
                    ORDER BY (m.id = oi.menu_item_id) DESC NULLS LAST
                    LIMIT 1
                ) mi ON true
                WHERE oi.restaurant_id = :rid
                  AND oi.status IN ({', '.join(keys)})
                """
            ),
            params,
        )
    ).mappings().all()

    depts: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        qty = int(r["quantity"] or 0)
        if qty <= 0:
            continue
        dept = depts.setdefault(
            r["department"],
            {"department": r["department"], "items": {}, "order_ids": set()},
        )
        dept["order_ids"].add(r["order_id"])
        item = dept["items"].setdefault(
            (r["name"] or "").strip().lower(),
            {"name": r["name"], "quantity": 0, "ready_quantity": 0,
             "waiting": 0, "preparing": 0, "lines": []},
        )
        item["quantity"] += qty
        # Preparing = being cooked now. Everything else still to cook
        # (pending, accepted) is waiting for the chef to start it.
        if r["status"] == ITEM_PREPARING:
            item["preparing"] += qty
        else:
            item["waiting"] += qty
        # One entry per order line, each with its own placed time (lines are
        # never merged, so two orders from one table show separately).
        item["lines"].append(
            {
                "item_id": r["id"],
                "status": r["status"],
                "label": "Takeaway" if r["order_type"] == "takeaway" else f"Table {r['table_number']}",
                "order_no": r["order_no"],
                "quantity": qty,
                "since": r["placed_at"],
            }
        )

    # Ready inventory: shown beside pending, never subtracted from it (no
    # allocation yet). Dishes with ready stock but no open orders still show.
    ready_rows = (
        await session.execute(
            text(
                """
                SELECT ri.item_key, ri.name, ri.ready_qty,
                       COALESCE(NULLIF(btrim(mi.department), ''),
                                NULLIF(btrim(mi.category), ''), 'General') AS department
                FROM ready_inventory ri
                LEFT JOIN LATERAL (
                    SELECT m.department, m.category FROM menu_items m
                    WHERE m.restaurant_id = ri.restaurant_id
                      AND lower(btrim(m.name)) = ri.item_key
                    LIMIT 1
                ) mi ON true
                WHERE ri.restaurant_id = :rid AND ri.ready_qty > 0
                """
            ),
            {"rid": restaurant_id},
        )
    ).mappings().all()
    for r in ready_rows:
        dept = depts.setdefault(
            r["department"],
            {"department": r["department"], "items": {}, "order_ids": set()},
        )
        item = dept["items"].setdefault(
            r["item_key"],
            {"name": r["name"], "quantity": 0, "ready_quantity": 0,
             "waiting": 0, "preparing": 0, "lines": []},
        )
        item["ready_quantity"] = int(r["ready_qty"])

    out = []
    for d in sorted(depts.values(), key=lambda d: d["department"].lower()):
        items = []
        for it in d["items"].values():
            lines = sorted(it["lines"], key=lambda ln: (ln["since"], ln["item_id"]))
            # Oldest line the chef has not started yet; if every line is
            # already being cooked, fall back to the oldest line overall.
            not_started = [ln for ln in lines if ln["status"] != ITEM_PREPARING]
            oldest_line = (not_started or lines or [None])[0]
            items.append(
                {
                    "waiting_quantity": it["waiting"],
                    "preparing_quantity": it["preparing"],
                    "oldest_line_quantity": oldest_line["quantity"] if oldest_line else None,
                    "oldest_line_since": oldest_line["since"].isoformat() if oldest_line else None,
                    "name": it["name"],
                    # Remaining to cook = ordered minus ready stock, never below 0.
                    # Display-level netting only: ready units are not assigned to
                    # specific orders, so the per-line `sources` stay as ordered.
                    "quantity": max(0, it["quantity"] - it["ready_quantity"]),
                    "pending_quantity": max(0, it["quantity"] - it["ready_quantity"]),
                    "ordered_quantity": it["quantity"],
                    "ready_quantity": it["ready_quantity"],
                    # Oldest active order line of this dish: what to cook first.
                    "oldest_at": lines[0]["since"].isoformat() if lines else None,
                    "sources": [
                        {
                            "item_id": ln["item_id"],
                            "status": ln["status"],
                            "label": ln["label"],
                            "order_no": ln["order_no"],
                            "quantity": ln["quantity"],
                            "since": ln["since"].isoformat(),
                        }
                        for ln in lines
                    ],
                }
            )
        # Oldest waiting dish first; dishes with only ready stock go last.
        items.sort(key=lambda it: (it["oldest_at"] is None, it["oldest_at"] or "", (it["name"] or "").lower()))
        # Department "Oldest": longest wait among lines not started yet; if
        # everything is already cooking, the oldest line still being cooked.
        dept_lines = [ln for it in d["items"].values() for ln in it["lines"]]
        dept_waiting = [ln for ln in dept_lines if ln["status"] != ITEM_PREPARING]
        dept_oldest = min((ln["since"] for ln in (dept_waiting or dept_lines)), default=None)
        out.append(
            {
                "department": d["department"],
                "order_count": len(d["order_ids"]),
                "oldest_since": dept_oldest.isoformat() if dept_oldest else None,
                "waiting_total": sum(it["waiting_quantity"] for it in items),
                "preparing_total": sum(it["preparing_quantity"] for it in items),
                "total_quantity": sum(it["pending_quantity"] for it in items),
                "ready_total_quantity": sum(it["ready_quantity"] for it in items),
                "items": items,
            }
        )
    return {
        "departments": out,
        "total_quantity": sum(d["total_quantity"] for d in out),
        "ready_total_quantity": sum(d["ready_total_quantity"] for d in out),
    }


async def adjust_ready_inventory(
    session: AsyncSession, restaurant_id: int, name: str, delta: int
) -> Optional[Dict[str, Any]]:
    """Add ``delta`` to a dish's ready count (negative = correction, floors at 0).

    The dish must exist on the restaurant's menu; returns None otherwise.
    Tracking only: nothing else (orders, item statuses) is changed.
    """
    key = (name or "").strip().lower()
    menu = (
        await session.execute(
            text(
                "SELECT name FROM menu_items WHERE restaurant_id = :rid "
                "AND lower(btrim(name)) = :k LIMIT 1"
            ),
            {"rid": restaurant_id, "k": key},
        )
    ).mappings().first()
    if menu is None:
        return None
    row = (
        await session.execute(
            text(
                """
                INSERT INTO ready_inventory (restaurant_id, item_key, name, ready_qty)
                VALUES (:rid, :k, :name, GREATEST(0, :d))
                ON CONFLICT (restaurant_id, item_key) DO UPDATE
                    SET ready_qty = GREATEST(0, ready_inventory.ready_qty + :d),
                        name = EXCLUDED.name, updated_at = now()
                RETURNING name, ready_qty
                """
            ),
            # Same key convention as the order-item aggregation (canonical name).
            {"rid": restaurant_id, "k": menu["name"].strip().lower(),
             "name": menu["name"], "d": delta},
        )
    ).mappings().first()
    return {"name": row["name"], "ready_quantity": int(row["ready_qty"])}


async def update_item_status(
    session: AsyncSession,
    order_item_id: int,
    new_status: str,
    changed_by: Optional[int] = None,
    changed_by_role: Optional[str] = None,
    reason: Optional[str] = None,
    order_id: Optional[int] = None,
    restaurant_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Transition a single order item to a new status.

    Records the previous status, writes an item_status_history row, uses up
    ready stock when the item leaves the to-cook set, then recomputes the
    parent order's status (and total) from its item statuses.

    ``order_id`` / ``restaurant_id`` (optional) restrict which row may change,
    so the route doesn't need a separate ownership lookup first.

    Returns the updated row. When nothing changed (not found, outside the
    given scope, already in ``new_status``, terminal, or a simultaneous tap
    won) returns the current row, or None if it doesn't exist, with no side
    effects.
    """
    if new_status not in ALL_ITEM_STATUSES:
        raise ValueError(f"Unknown item status: {new_status}")

    consumes = new_status in (ITEM_READY, ITEM_SERVED)
    # ONE atomic statement for the status change, ready-stock use and the
    # audit row (data-modifying CTEs all run, in one round trip):
    #  * SET sees the pre-update row, so previous_status = the old status.
    #  * The WHERE clause is the guard: of two simultaneous taps only the
    #    first matches; the second finds the row changed and gets 0 rows, so
    #    stock and history are never applied twice.
    updated = (
        await session.execute(
            text(
                f"""
                WITH upd AS (
                    UPDATE order_items
                    SET previous_status = status,
                        status = :new_status,
                        updated_at = now()
                    WHERE id = :id
                      AND status <> :new_status
                      AND status NOT IN ('served', 'cancelled')
                      AND (CAST(:oid AS INTEGER) IS NULL OR order_id = CAST(:oid AS INTEGER))
                      AND (CAST(:rid AS INTEGER) IS NULL OR restaurant_id = CAST(:rid AS INTEGER))
                    RETURNING id, order_id, restaurant_id, menu_item_id, name, price,
                              quantity, line_total, instructions, status,
                              previous_status, cancelled_at, cancelled_by,
                              cancel_reason, created_at, updated_at
                ),
                inv AS (
                    UPDATE ready_inventory ri
                       SET ready_qty = GREATEST(0, ri.ready_qty - upd.quantity),
                           updated_at = now()
                      FROM upd
                     WHERE {'true' if consumes else 'false'}
                       AND upd.previous_status IN ('pending', 'accepted', 'preparing')
                       AND ri.restaurant_id = upd.restaurant_id
                       AND ri.item_key = lower(btrim(upd.name))
                       AND ri.ready_qty > 0
                ),
                hist AS (
                    INSERT INTO item_status_history
                        (order_item_id, order_id, restaurant_id, from_status, to_status,
                         changed_by, changed_by_role, reason, metadata, created_at)
                    SELECT id, order_id, restaurant_id, previous_status, :new_status,
                           :changed_by, :changed_by_role, :reason, '{{}}'::jsonb, now()
                    FROM upd
                )
                SELECT * FROM upd
                """
            ),
            {
                "new_status": new_status,
                "id": order_item_id,
                "oid": order_id,
                "rid": restaurant_id,
                "changed_by": changed_by,
                "changed_by_role": changed_by_role,
                "reason": reason,
            },
        )
    ).mappings().first()
    if updated is None:
        return await get_order_item(session, order_item_id)
    item = dict(updated)
    await _refresh_order_from_items(session, item["order_id"], item["restaurant_id"])
    return item


async def _refresh_order_from_items(
    session: AsyncSession, order_id: int, restaurant_id: int
) -> None:
    """Recompute the parent order's status and totals from its item statuses."""
    await _lock_order(session, order_id)
    items = await get_order_items(session, order_id)
    statuses = [it["status"] for it in items]
    order_status = _compute_order_status(statuses)
    subtotal, tax, total, breakdown = await _recompute_order_total(session, restaurant_id, items)

    await session.execute(
        text(
            """
            UPDATE orders
            SET status = :status, subtotal = :subtotal, tax = :tax,
                tax_breakdown = CAST(:breakdown AS JSONB),
                total = :total, updated_at = now()
            WHERE id = :oid
            """
        ),
        {
            "status": order_status,
            "subtotal": subtotal,
            "tax": tax,
            "total": total,
            "breakdown": json.dumps(breakdown),
            "oid": order_id,
        },
    )


async def bulk_update_item_status(
    session: AsyncSession,
    restaurant_id: int,
    item_ids: List[int],
    new_status: str,
    changed_by: Optional[int] = None,
    changed_by_role: Optional[str] = None,
    reason: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Move many items to ``new_status`` in one transaction (set-based).

    Items that are terminal, already in ``new_status``, or from another
    restaurant are skipped. Same side effects as ``update_item_status``
    (history, ready-stock use, order recompute) but with a handful of queries
    instead of ~7 per item, and no parallel requests fighting over the same
    order rows. Rows are locked in id order so two batches cannot deadlock.
    """
    if new_status not in ALL_ITEM_STATUSES or new_status == ITEM_CANCELLED:
        raise ValueError(f"Unsupported bulk status: {new_status}")
    if not item_ids:
        return []
    rows = (
        await session.execute(
            text(
                """
                UPDATE order_items
                SET previous_status = status, status = :new_status, updated_at = now()
                WHERE id IN (
                    SELECT id FROM order_items
                    WHERE id = ANY(:ids) AND restaurant_id = :rid
                      AND status NOT IN ('served', 'cancelled')
                      AND status <> :new_status
                    ORDER BY id
                    FOR UPDATE
                )
                RETURNING id, order_id, restaurant_id, menu_item_id, name, price,
                          quantity, line_total, instructions, status,
                          previous_status, cancelled_at, cancelled_by,
                          cancel_reason, created_at, updated_at
                """
            ),
            {"new_status": new_status, "ids": list(item_ids), "rid": restaurant_id},
        )
    ).mappings().all()
    updated = [dict(r) for r in rows]
    if not updated:
        return []

    await session.execute(
        text(
            """
            INSERT INTO item_status_history
                (order_item_id, order_id, restaurant_id, from_status, to_status,
                 changed_by, changed_by_role, reason, metadata, created_at)
            VALUES
                (:item_id, :order_id, :rid, :from_status, :to_status,
                 :changed_by, :changed_by_role, :reason, CAST(:metadata AS JSONB), now())
            """
        ),
        [
            {
                "item_id": u["id"],
                "order_id": u["order_id"],
                "rid": restaurant_id,
                "from_status": u["previous_status"],
                "to_status": new_status,
                "changed_by": changed_by,
                "changed_by_role": changed_by_role,
                "reason": reason,
                "metadata": json.dumps({}),
            }
            for u in updated
        ],
    )

    if new_status in (ITEM_READY, ITEM_SERVED):
        used: Dict[str, int] = {}
        for u in updated:
            if u["previous_status"] in PRODUCTION_ITEM_STATUSES:
                key = (u["name"] or "").strip().lower()
                if key:
                    used[key] = used.get(key, 0) + int(u["quantity"] or 0)
        if used:
            await session.execute(
                text(
                    """
                    UPDATE ready_inventory
                       SET ready_qty = GREATEST(0, ready_qty - :q), updated_at = now()
                     WHERE restaurant_id = :rid AND item_key = :k AND ready_qty > 0
                    """
                ),
                [{"rid": restaurant_id, "k": k, "q": q} for k, q in sorted(used.items())],
            )

    for order_id in sorted({u["order_id"] for u in updated}):
        await _refresh_order_from_items(session, order_id, restaurant_id)
    return updated


async def cancel_item(
    session: AsyncSession,
    order_item_id: int,
    cancelled_by: Optional[int] = None,
    cancelled_by_role: Optional[str] = None,
    reason: Optional[str] = None,
    refund_required: bool = False,
    refund_amount: float = 0.0,
    refund_policy: Optional[str] = None,
    allowed: tuple = (ITEM_PENDING, ITEM_ACCEPTED),
) -> Optional[Dict[str, Any]]:
    """Cancel a single order item (by default only when pending or accepted).

    Records cancellation timestamps/actor/reason, writes history +
    item_cancellations, then recomputes the parent order. Returns the item
    row, or None when not found / not cancellable.
    """
    row = (
        await session.execute(
            text(
                """
                SELECT oi.id, oi.order_id, oi.restaurant_id, oi.status,
                       oi.quantity AS previous_quantity, oi.line_total
                FROM order_items oi
                WHERE oi.id = :id
                FOR UPDATE
                """
            ),
            {"id": order_item_id},
        )
    ).mappings().first()
    if not row:
        return None
    if row["status"] not in allowed:
        return None  # by default blocked once preparing/ready/served

    await _lock_order(session, row["order_id"])
    await _ensure_not_invoiced(session, row["order_id"])

    previous_status = row["status"]
    previous_quantity = int(row["previous_quantity"] or 1)
    line_total = float(row["line_total"] or 0)

    updated = (
        await session.execute(
            text(
                """
                UPDATE order_items
                SET status = :cancelled,
                    previous_status = :prev_status,
                    cancelled_at = now(),
                    cancelled_by = :by,
                    cancel_reason = :reason,
                    updated_at = now()
                WHERE id = :id
                RETURNING id, order_id, restaurant_id, menu_item_id, name, price,
                          quantity, line_total, instructions, status,
                          previous_status, cancelled_at, cancelled_by,
                          cancel_reason, created_at, updated_at
                """
            ),
            {
                "cancelled": ITEM_CANCELLED,
                "prev_status": previous_status,
                "by": cancelled_by,
                "reason": reason,
                "id": order_item_id,
            },
        )
    ).mappings().first()
    item = dict(updated) if updated else {}

    await session.execute(
        text(
            """
            INSERT INTO item_status_history
                (order_item_id, order_id, restaurant_id, from_status, to_status,
                 changed_by, changed_by_role, reason, metadata, created_at)
            VALUES
                (:item_id, :order_id, :rid, :from_status, :to_status,
                 :changed_by, :changed_by_role, :reason, CAST(:metadata AS JSONB), now())
            """
        ),
        {
            "item_id": order_item_id,
            "order_id": row["order_id"],
            "rid": row["restaurant_id"],
            "from_status": previous_status,
            "to_status": ITEM_CANCELLED,
            "changed_by": cancelled_by,
            "changed_by_role": cancelled_by_role,
            "reason": reason or "cancelled",
            "metadata": json.dumps({"action": "cancel_item"}),
        },
    )

    await session.execute(
        text(
            """
            INSERT INTO item_cancellations
                (order_item_id, order_id, restaurant_id, cancelled_by,
                 cancelled_by_role, reason, refund_required, refund_amount,
                 refund_status, refund_policy, previous_quantity, new_quantity,
                 created_at)
            VALUES
                (:item_id, :order_id, :rid, :by, :role, :reason,
                 :refund_required, :refund_amount, 'pending', :policy,
                 :prev_qty, 0, now())
            """
        ),
        {
            "item_id": order_item_id,
            "order_id": row["order_id"],
            "rid": row["restaurant_id"],
            "by": cancelled_by,
            "role": cancelled_by_role,
            "reason": reason,
            "refund_required": refund_required,
            "refund_amount": refund_amount,
            "policy": refund_policy,
            "prev_qty": previous_quantity,
        },
    )

    # Recompute parent order status + total.
    await _lock_order(session, row["order_id"])
    items = await get_order_items(session, row["order_id"])
    statuses = [it["status"] for it in items]
    order_status = _compute_order_status(statuses)
    subtotal, tax, total, breakdown = await _recompute_order_total(session, row["restaurant_id"], items)

    await session.execute(
        text(
            """
            UPDATE orders
            SET status = :status, subtotal = :subtotal, tax = :tax,
                tax_breakdown = CAST(:breakdown AS JSONB),
                total = :total, updated_at = now()
            WHERE id = :oid
            """
        ),
        {
            "status": order_status,
            "subtotal": subtotal,
            "tax": tax,
            "total": total,
            "breakdown": json.dumps(breakdown),
            "oid": row["order_id"],
        },
    )
    return item


async def reduce_item_quantity(
    session: AsyncSession,
    order_item_id: int,
    new_quantity: int,
    changed_by: Optional[int] = None,
    changed_by_role: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Reduce an item's quantity; hitting zero auto-converts to cancelled.

    Only allowed on pending/accepted items. Returns the item row or None.
    """
    if new_quantity < 0:
        raise ValueError("Quantity cannot be negative")

    row = (
        await session.execute(
            text(
                """
                SELECT oi.id, oi.order_id, oi.restaurant_id, oi.status,
                       oi.quantity, oi.price, oi.line_total
                FROM order_items oi
                WHERE oi.id = :id
                FOR UPDATE
                """
            ),
            {"id": order_item_id},
        )
    ).mappings().first()
    if not row:
        return None
    if row["status"] not in (ITEM_PENDING, ITEM_ACCEPTED):
        return None

    await _lock_order(session, row["order_id"])
    await _ensure_not_invoiced(session, row["order_id"])

    old_qty = int(row["quantity"] or 1)
    if new_quantity >= old_qty:
        return dict(row)

    price = float(row["price"] or 0)
    new_line_total = round(price * new_quantity, 2)

    if new_quantity == 0:
        return await cancel_item(
            session, order_item_id,
            cancelled_by=changed_by, cancelled_by_role=changed_by_role,
            reason="quantity reduced to zero",
        )

    updated = (
        await session.execute(
            text(
                """
                UPDATE order_items
                SET quantity = :qty, line_total = :lt, updated_at = now()
                WHERE id = :id
                RETURNING id, order_id, restaurant_id, menu_item_id, name, price,
                          quantity, line_total, instructions, status,
                          previous_status, cancelled_at, cancelled_by,
                          cancel_reason, created_at, updated_at
                """
            ),
            {"qty": new_quantity, "lt": new_line_total, "id": order_item_id},
        )
    ).mappings().first()
    item = dict(updated) if updated else {}

    await session.execute(
        text(
            """
            INSERT INTO item_status_history
                (order_item_id, order_id, restaurant_id, from_status, to_status,
                 changed_by, changed_by_role, reason, metadata, created_at)
            VALUES
                (:item_id, :order_id, :rid, :from_status, :to_status,
                 :changed_by, :changed_by_role, :reason, CAST(:metadata AS JSONB), now())
            """
        ),
        {
            "item_id": order_item_id,
            "order_id": row["order_id"],
            "rid": row["restaurant_id"],
            "from_status": row["status"],
            "to_status": row["status"],
            "changed_by": changed_by,
            "changed_by_role": changed_by_role,
            "reason": f"quantity {old_qty} -> {new_quantity}",
            "metadata": json.dumps({"action": "reduce_quantity",
                                    "previous_quantity": old_qty,
                                    "new_quantity": new_quantity}),
        },
    )

    await _lock_order(session, row["order_id"])
    items = await get_order_items(session, row["order_id"])
    statuses = [it["status"] for it in items]
    order_status = _compute_order_status(statuses)
    subtotal, tax, total, breakdown = await _recompute_order_total(session, row["restaurant_id"], items)

    await session.execute(
        text(
            """
            UPDATE orders
            SET status = :status, subtotal = :subtotal, tax = :tax,
                tax_breakdown = CAST(:breakdown AS JSONB),
                total = :total, updated_at = now()
            WHERE id = :oid
            """
        ),
        {
            "status": order_status,
            "subtotal": subtotal,
            "tax": tax,
            "total": total,
            "breakdown": json.dumps(breakdown),
            "oid": row["order_id"],
        },
    )
    return item


async def get_item_status_history(
    session: AsyncSession, order_item_id: int
) -> List[Dict[str, Any]]:
    """Full audit trail for one item: status changes, timestamps, actor."""
    rows = (
        await session.execute(
            text(
                """
                SELECT id, order_item_id, order_id, restaurant_id, from_status,
                       to_status, changed_by, changed_by_role, reason, metadata,
                       created_at
                FROM item_status_history
                WHERE order_item_id = :id
                ORDER BY created_at ASC, id ASC
                """
            ),
            {"id": order_item_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def get_item_cancellations(
    session: AsyncSession, order_id: int
) -> List[Dict[str, Any]]:
    """Cancellation records for an order (audit + refund info)."""
    rows = (
        await session.execute(
            text(
                """
                SELECT id, order_item_id, order_id, restaurant_id, cancelled_by,
                       cancelled_by_role, reason, refund_required, refund_amount,
                       refund_status, refund_policy, previous_quantity,
                       new_quantity, created_at
                FROM item_cancellations
                WHERE order_id = :oid
                ORDER BY created_at DESC
                """
            ),
            {"oid": order_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def get_refund_policy(
    session: AsyncSession, restaurant_id: int
) -> Dict[str, Any]:
    """Return the restaurant's configured refund policy (defaults applied)."""
    row = (
        await session.execute(
            text(
                """
                SELECT setting_value FROM restaurant_settings
                WHERE restaurant_id = :rid AND setting_key = :key
                """
            ),
            {"rid": restaurant_id, "key": REFUND_POLICY_KEY},
        )
    ).mappings().first()
    if row:
        val = row.get("setting_value")
        return dict(val) if isinstance(val, dict) else {}
    return {"mode": "proportional", "prepaid_full_refund": True, "postpaid_no_charge": True}


async def set_refund_policy(
    session: AsyncSession, restaurant_id: int, policy: Dict[str, Any],
    updated_by: Optional[int] = None,
) -> Dict[str, Any]:
    """Upsert the restaurant's refund policy."""
    await session.execute(
        text(
            """
            INSERT INTO restaurant_settings
                (restaurant_id, setting_key, setting_value, updated_by, updated_at)
            VALUES (:rid, :key, CAST(:value AS JSONB), :by, now())
            ON CONFLICT (restaurant_id, setting_key) DO UPDATE
                SET setting_value = EXCLUDED.setting_value,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = now()
            """
        ),
        {
            "rid": restaurant_id,
            "key": REFUND_POLICY_KEY,
            "value": json.dumps(policy or {}),
            "by": updated_by,
        },
    )
    return policy or {}


async def cancel_all_order_items(
    session: AsyncSession, order_id: int,
    cancelled_by: Optional[int] = None, cancelled_by_role: Optional[str] = None,
    reason: Optional[str] = None,
    allowed: tuple = (ITEM_PENDING, ITEM_ACCEPTED),
) -> int:
    """Cancel every item of an order whose status is in ``allowed``.

    Returns the number of items actually cancelled.
    """
    items = await get_order_items(session, order_id)
    count = 0
    for it in items:
        if it.get("status") not in allowed:
            continue
        if await cancel_item(
            session, it["id"],
            cancelled_by=cancelled_by, cancelled_by_role=cancelled_by_role,
            reason=reason or "order cancelled", allowed=allowed,
        ):
            count += 1
    return count


# ---- Orders --------------------------------------------------------------

# Active (kitchen-relevant) statuses vs terminal ones.
ACTIVE_ORDER_STATUSES = ("new", "accepted", "preparing", "ready", "partially_served")
ALL_ORDER_STATUSES = ("new", "accepted", "preparing", "ready", "partially_served", "served", "cancelled")


async def lock_table(session: AsyncSession, restaurant_id: int, table_number: str) -> None:
    """Serialise ordering and payment on one table until the transaction ends.
    Take it before any other write in the transaction, so that the paths that
    use it cannot deadlock each other.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"table:{restaurant_id}:{table_number}"},
    )
async def lock_kitchen(session: AsyncSession, restaurant_id: int) -> None:
    """One item status change or cancellation at a time per outlet.
    These touch item, order and stock rows in different orders, which deadlocks
    when they overlap. Take it before writing anything in the transaction.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"kitchen:{restaurant_id}"},
    )
async def _next_order_no(session: AsyncSession, restaurant_id: int) -> str:
    """Short per-outlet daily sequence like 'A17'.

    The counter row stays locked until the order commits, so simultaneous
    orders get distinct numbers. Numbers restart with each business day. The
    first use on a day starts after any orders already placed that day.
    """
    row = (
        await session.execute(
            text(
                """
                INSERT INTO order_counters (restaurant_id, day, last_no)
                SELECT :rid, t.day, 1 + (
                    SELECT count(*) FROM orders o
                    WHERE o.restaurant_id = :rid
                      AND o.created_at >= (t.day + make_interval(hours => :cutoff))
                                          AT TIME ZONE :tz)
                FROM (SELECT CAST(:day AS date) AS day) t
                ON CONFLICT (restaurant_id, day)
                    DO UPDATE SET last_no = order_counters.last_no + 1
                RETURNING day, last_no
                """
            ),
            {"rid": restaurant_id, "tz": settings.room_bill_timezone,
             "cutoff": settings.business_day_cutoff_hour, "day": business_day.today()},
        )
    ).first()
    # Day-of-year modulo 26 gives a rotating letter prefix (cosmetic).
    letter = chr(ord("A") + (row[0].timetuple().tm_yday % 26))
    return f"{letter}{row[1]}"


async def create_order(
    session: AsyncSession,
    restaurant_id: int,
    table_number: str,
    items: List[Dict[str, Any]],
    subtotal: float,
    tax: float,
    total: float,
    currency: str,
    payment_status: str = "paid_unverified",
    order_type: str = "dine_in",
    customer_name: Optional[str] = None,
    zone: Optional[str] = None,
    session_id: Optional[str] = None,
    device_id: Optional[str] = None,
    tax_breakdown: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    order_no = await _next_order_no(session, restaurant_id)
    row = (
        await session.execute(
            text(
                """
                INSERT INTO orders
                    (restaurant_id, order_no, order_type, table_number,
                     customer_name, zone, session_id, device_id, items,
                     subtotal, tax, total, currency, status, payment_status,
                     tax_breakdown)
                VALUES
                    (:rid, :no, :otype, :table, :cname, :zone, :sid, :did,
                     CAST(:items AS JSONB),
                     :subtotal, :tax, :total, :currency, 'new', :pay,
                     CAST(:breakdown AS JSONB))
                RETURNING id, order_no, order_type, customer_name, zone, status,
                          payment_status, created_at
                """
            ),
            {
                "rid": restaurant_id,
                "no": order_no,
                "otype": order_type,
                "table": table_number,
                "cname": customer_name,
                "zone": zone,
                "sid": session_id,
                "did": device_id,
                "items": json.dumps(items),
                "subtotal": subtotal,
                "tax": tax,
                "total": total,
                "currency": currency,
                "pay": payment_status,
                "breakdown": json.dumps(tax_breakdown) if tax_breakdown else None,
            },
        )
    ).mappings().first()
    order = dict(row)
    # Source of truth for item-level lifecycle: persist each line item as its
    # own order_items row (all start pending). The legacy orders.items JSONB
    # is kept as a denormalized sales snapshot for reports/billing backward
    # compat, but status is driven by order_items.
    order_items_rows = await create_order_items(
        session, order["id"], restaurant_id, items
    )
    order["order_items"] = order_items_rows
    return order


async def close_table(
    session: AsyncSession, restaurant_id: int, table_number: str
) -> int:
    """Force-serve all active orders for a dine-in table (manual override).

    Returns the number of orders closed. Lets staff reset a table so a new
    customer can order fresh.
    """
    result = await session.execute(
        text(
            """
            UPDATE orders SET status = 'served', updated_at = now()
            WHERE restaurant_id = :rid
              AND table_number = :table
              AND order_type = 'dine_in'
              AND status IN ('new', 'preparing', 'ready')
            """
        ),
        {"rid": restaurant_id, "table": table_number},
    )
    return result.rowcount or 0


async def list_orders(
    session: AsyncSession,
    restaurant_id: int,
    statuses: Optional[tuple] = None,
) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {"rid": restaurant_id}
    where = "restaurant_id = :rid"
    if statuses:
        # Build an IN clause with bound params.
        keys = []
        for i, s in enumerate(statuses):
            k = f"s{i}"
            params[k] = s
            keys.append(f":{k}")
        # The stored status can be stale, so also pick up any order that still
        # has a non-terminal line item; the final filter below uses the status
        # derived from the line items.
        where += (
            f" AND (status IN ({', '.join(keys)}) OR EXISTS ("
            "SELECT 1 FROM order_items oi WHERE oi.order_id = orders.id "
            "AND oi.status NOT IN ('served', 'cancelled')))"
        )
    rows = (
        await session.execute(
            text(
                f"""
                SELECT id, order_no, order_type, table_number, customer_name,
                       zone, items, subtotal, tax, total, currency, status,
                       payment_status, created_at
                FROM orders
                WHERE {where}
                ORDER BY created_at ASC
                """
            ),
            params,
        )
    ).mappings().all()
    orders = [dict(r) for r in rows]
    items_by_order = await get_order_items_for_orders(
        session, [order["id"] for order in orders]
    )
    for order in orders:
        order["order_items"] = items_by_order.get(order["id"], [])
        if order["order_items"]:
            order["status"] = _compute_order_status(
                [it["status"] for it in order["order_items"]]
            )
    if statuses:
        orders = [o for o in orders if o["status"] in statuses]
    return orders


async def day_summary(
    session: AsyncSession, restaurant_id: int,
    date_from: Optional[str] = None, date_to: Optional[str] = None,
) -> Dict[str, Any]:
    """Sales and collections for a range of business days, and what is unpaid now.
    Sales are orders placed in the range. Collections are money received in the
    range, whenever the order was placed: invoice payments less refunds and
    reversals, plus orders paid without an invoice.
    """
    today = business_day.today()
    dfrom, dto = _as_date(date_from), _as_date(date_to)
    if dfrom is None and dto is None:
        dfrom = dto = today
    params = {"rid": restaurant_id, **business_day.params(),
              "dfrom": dfrom or date.min, "dto": dto or date.max}
    def between(column: str) -> str:
        return f"{business_day.sql(column)} BETWEEN :dfrom AND :dto"
    sales = (await session.execute(text(
        "SELECT count(*), COALESCE(sum(total), 0) FROM orders "
        f"WHERE restaurant_id = :rid AND status <> 'cancelled' AND {between('created_at')}"
    ), params)).first()
    invoiced = (await session.execute(text(
        "SELECT COALESCE(sum(CASE WHEN kind = 'payment' THEN amount ELSE -amount END), 0) "
        f"FROM invoice_payments WHERE restaurant_id = :rid AND {between('paid_at')}"
    ), params)).scalar_one()
    direct = (await session.execute(text(
        "SELECT COALESCE(sum(total), 0) FROM orders o "
        "WHERE restaurant_id = :rid AND status <> 'cancelled' AND payment_status = 'verified' "
        f"AND {between('o.paid_at')} AND NOT EXISTS "
        "(SELECT 1 FROM invoice_orders io WHERE io.order_id = o.id AND io.active)"
    ), params)).scalar_one()
    unpaid = (await session.execute(text(
        "SELECT id, total FROM orders WHERE restaurant_id = :rid "
        "AND status <> 'cancelled' AND payment_status <> 'verified'"
    ), {"rid": restaurant_id})).all()
    # Allows for part payments on invoiced orders.
    from app.services import invoicing
    due = await invoicing.amount_due(session, restaurant_id, [r[0] for r in unpaid])
    return {
        "business_day": today.isoformat(),
        "cutoff_hour": settings.business_day_cutoff_hour,
        "sales_orders": int(sales[0]),
        "sales": float(sales[1]),
        "collections": float(invoiced + direct),
        "outstanding_orders": len(unpaid),
        "outstanding": float(sum(r[1] for r in unpaid) if due is None else due),
    }
async def list_manager_orders(
    session: AsyncSession,
    restaurant_id: int,
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    include_carried: bool = True,
) -> List[Dict[str, Any]]:
    """Orders for the manager dashboard, newest first.
    Dates are inclusive 'YYYY-MM-DD' business days; with neither given, the
    current one. An order belongs to the day it was placed (``in_range``).
    When the range includes the current day, orders still needing attention are
    added whatever their day (``include_carried``): unpaid ones, and those of
    room bookings that have not checked out.
    """
    params: Dict[str, Any] = {"rid": restaurant_id, **business_day.params()}
    where = "orders.restaurant_id = :rid"
    if status:
        where += " AND orders.status = :status"
        params["status"] = status
    # asyncpg binds by Python type, so pass real date objects (not strings):
    # a str here raises DataError ("'str' object has no attribute 'toordinal'").
    dfrom = _as_date(date_from)
    dto = _as_date(date_to)
    today = business_day.today()
    if dfrom is None and dto is None:
        dfrom = dto = today
    day = business_day.sql("orders.created_at")
    bounds = []
    if dfrom is not None:
        bounds.append(f"{day} >= :dfrom")
        params["dfrom"] = dfrom
    if dto is not None:
        bounds.append(f"{day} <= :dto")
        params["dto"] = dto
    in_range = " AND ".join(bounds)
    wanted = in_range
    if include_carried and (dfrom is None or dfrom <= today) and (dto is None or dto >= today):
        wanted = (f"(({in_range}) OR rb.status = 'OPEN' OR "
                  "(orders.status <> 'cancelled' AND orders.payment_status <> 'verified'))")
    where += f" AND {wanted}"
    rows = (
        await session.execute(
            text(
                f"""
                SELECT orders.id, orders.order_no, orders.session_id,
                       orders.order_type, orders.table_number, orders.customer_name,
                       orders.zone, orders.items, orders.subtotal, orders.tax,
                       orders.total, orders.currency, orders.status,
                       orders.payment_status, orders.created_at, orders.tax_breakdown,
                       orders.booking_id, orders.room_number, rb.booking_no,
                       inv.invoice_number, ({in_range}) AS in_range
                FROM orders
                LEFT JOIN room_bookings rb ON rb.id = orders.booking_id
                LEFT JOIN invoice_orders io ON io.order_id = orders.id AND io.active
                LEFT JOIN invoices inv ON inv.id = io.invoice_id
                WHERE {where}
                ORDER BY orders.created_at DESC
                """
            ),
            params,
        )
    ).mappings().all()
    orders = [dict(r) for r in rows]
    items_by_order = await get_order_items_for_orders(
        session, [order["id"] for order in orders]
    )
    for order in orders:
        lifecycle_items = items_by_order.get(order["id"], [])
        if lifecycle_items:
            order["items"] = [
                {
                    "name": it["name"],
                    "price": float(it["price"]),
                    "quantity": it["quantity"],
                    "line_total": float(it["line_total"]),
                    "instructions": it.get("instructions") or "",
                    "status": it["status"],
                    "id": it["id"],
                    "serve_order": it.get("serve_order"),
                    "item_type": it.get("item_type") or "food",
                }
                for it in lifecycle_items
            ]
            order["status"] = _compute_order_status(
                [it["status"] for it in lifecycle_items]
            )
    return orders


async def get_order(
    session: AsyncSession, order_id: int
) -> Optional[Dict[str, Any]]:
    row = (
        await session.execute(
            text(
                "SELECT id, restaurant_id, order_no, order_type, table_number, "
                "customer_name, zone, session_id, device_id, items, subtotal, "
                "tax, total, currency, status, payment_status, created_at "
                "FROM orders WHERE id = :id"
            ),
            {"id": order_id},
        )
    ).mappings().first()
    if not row:
        return None
    order = dict(row)
    order["order_items"] = await get_order_items(session, order_id)
    return order


async def update_order_status(
    session: AsyncSession, order_id: int, status: str
) -> None:
    await session.execute(
        text(
            "UPDATE orders SET status = :status, updated_at = now() "
            "WHERE id = :id"
        ),
        {"id": order_id, "status": status},
    )


async def update_order_payment(
    session: AsyncSession, order_id: int, payment_status: str
) -> None:
    await session.execute(
        text(
            "UPDATE orders SET payment_status = :pay, updated_at = now() "
            "WHERE id = :id"
        ),
        {"id": order_id, "pay": payment_status},
    )


# ---- Session-scoped order views (customer-facing isolation) --------------

async def list_session_orders(
    session: AsyncSession, session_id: str
) -> List[Dict[str, Any]]:
    """Return ONLY the orders placed in the given session, oldest first.

    This is what the customer's device sees: never other customers' orders,
    even at the same physical table. Each order is an independent transaction
    with its own status.
    """
    if not session_id:
        return []
    rows = (
        await session.execute(
            text(
                """
                SELECT id, order_no, order_type, table_number, customer_name,
                       zone, items, subtotal, tax, total, currency, status,
                       payment_status, created_at
                FROM orders
                WHERE session_id = :sid
                ORDER BY created_at ASC
                """
            ),
            {"sid": session_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def close_session_orders(
    session: AsyncSession, session_id: str
) -> int:
    """Mark served, paid orders closed at settlement time."""
    result = await session.execute(
        text(
            "UPDATE orders SET closed_at = now(), updated_at = now() "
            "WHERE session_id = :sid AND status = 'served' "
            "AND payment_status = 'verified' AND closed_at IS NULL"
        ),
        {"sid": session_id},
    )
    return result.rowcount or 0


async def session_orders_all_served_and_paid(
    session: AsyncSession, session_id: str
) -> bool:
    """True when every order is terminal and its payment is verified.

    Cancelled orders do not require payment. This keeps the customer's order
    history visible until the table is both served and paid.

    At least one order must actually have been served: if the guest
    cancelled everything they are still at the table and may order again,
    so the session must stay open (ending it here left the widget with no
    session token, and the next order failed).
    """
    if not session_id:
        return False
    row = (
        await session.execute(
            text(
                "SELECT count(*) AS total, "
                "       count(*) FILTER (WHERE status IN ('served', 'cancelled') "
                "         AND (status = 'cancelled' OR payment_status = 'verified')) AS closed, "
                "       count(*) FILTER (WHERE status = 'served') AS served "
                "FROM orders WHERE session_id = :sid"
            ),
            {"sid": session_id},
        )
    ).mappings().first()
    return bool(row and row["total"] and row["served"] and row["total"] == row["closed"])


async def mark_session_paid(
    session: AsyncSession, session_id: str, order_ids: List[int]
) -> int:
    """Mark the given non-cancelled orders of a postpaid session paid.

    ``order_ids`` must be the orders that were just billed. An order placed
    while settlement is running is not in the list and stays unpaid.
    """
    result = await session.execute(
        text(
            "UPDATE orders SET payment_status = 'verified', updated_at = now() "
            "WHERE session_id = :sid AND id = ANY(:ids) AND status <> 'cancelled' "
            "AND payment_status <> 'verified'"
        ),
        {"sid": session_id, "ids": order_ids},
    )
    return result.rowcount or 0


async def session_orders_all_served(
    session: AsyncSession, session_id: str
) -> bool:
    """True when the session has at least one order and every one of its
    orders is in a terminal state (served or cancelled).

    Used to end a session so a new customer at the same table starts clean.
    """
    if not session_id:
        return False
    row = (
        await session.execute(
            text(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (
                           WHERE status NOT IN ('served', 'cancelled')
                       ) AS open_count
                FROM orders
                WHERE session_id = :sid
                """
            ),
            {"sid": session_id},
        )
    ).mappings().first()
    if not row or (row["total"] or 0) == 0:
        return False
    return (row["open_count"] or 0) == 0


def _category_sql(alias: str = "", only: str = "") -> str:
    """SELECT-list fragment summing subtotal and tax per kind from the stored
    ``tax_breakdown``. Orders without one (placed before the split existed)
    count entirely as food, using their stored subtotal/tax, so the category
    figures always add up to the order totals. ``only`` is an optional SQL
    condition applied to every sum (e.g. "o.status = 'served'")."""
    from app.services.billing import KINDS

    a = f"{alias}." if alias else ""
    flt = f" FILTER (WHERE {only})" if only else ""
    parts = []
    for kind in KINDS:
        for field in ("subtotal", "tax"):
            if kind == "food":
                legacy = f"{a}{field}"
            else:
                legacy = "0"
            parts.append(
                f"COALESCE(sum(CASE WHEN {a}tax_breakdown IS NULL THEN {legacy} "
                f"ELSE COALESCE(({a}tax_breakdown->'{kind}'->>'{field}')::numeric, 0) "
                f"END){flt}, 0) AS {kind}_{field}"
            )
    return ",\n               ".join(parts)


def _category_dict(row: Any) -> Dict[str, Dict[str, float]]:
    from app.services.billing import KINDS

    out: Dict[str, Dict[str, float]] = {}
    for kind in KINDS:
        sub = float(row[f"{kind}_subtotal"] or 0)
        tax = float(row[f"{kind}_tax"] or 0)
        out[kind] = {
            "subtotal": round(sub, 2),
            "tax": round(tax, 2),
            "total": round(sub + tax, 2),
        }
    return out


async def sales_report(
    session: AsyncSession,
    restaurant_id: int,
    date_from: Optional[str],
    date_to: Optional[str],
) -> Dict[str, Any]:
    """Aggregate sales for an outlet over an optional date range (inclusive).

    Excludes cancelled orders from revenue. Dates are 'YYYY-MM-DD' business days.
    """
    params: Dict[str, Any] = {"rid": restaurant_id, **business_day.params()}
    where = "restaurant_id = :rid AND status <> 'cancelled'"
    day = business_day.sql("created_at")
    # Bind real date objects; see list_manager_orders for why strings fail.
    dfrom = _as_date(date_from)
    dto = _as_date(date_to)
    if dfrom is not None:
        where += f" AND {day} >= :dfrom"
        params["dfrom"] = dfrom
    if dto is not None:
        where += f" AND {day} <= :dto"
        params["dto"] = dto

    totals = (
        await session.execute(
            text(
                f"""
                SELECT count(*) AS order_count,
                       COALESCE(sum(subtotal), 0) AS subtotal,
                       COALESCE(sum(tax), 0) AS tax,
                       COALESCE(sum(total), 0) AS total,
                       {_category_sql()}
                FROM orders WHERE {where}
                """
            ),
            params,
        )
    ).mappings().first()

    # Per-status counts.
    status_rows = (
        await session.execute(
            text(
                f"SELECT status, count(*) AS n FROM orders WHERE {where} "
                f"GROUP BY status"
            ),
            params,
        )
    ).mappings().all()

    # Top items: unnest the items JSONB array.
    item_rows = (
        await session.execute(
            text(
                f"""
                SELECT it->>'name' AS name,
                       sum((it->>'quantity')::int) AS qty,
                       sum((it->>'line_total')::numeric) AS revenue
                FROM orders, jsonb_array_elements(items) AS it
                WHERE {where}
                GROUP BY it->>'name'
                ORDER BY qty DESC
                LIMIT 20
                """
            ),
            params,
        )
    ).mappings().all()

    return {
        "order_count": int(totals["order_count"]),
        "subtotal": float(totals["subtotal"]),
        "tax": float(totals["tax"]),
        "total": float(totals["total"]),
        "by_category": _category_dict(totals),
        "by_status": {r["status"]: int(r["n"]) for r in status_rows},
        "top_items": [
            {
                "name": r["name"],
                "quantity": int(r["qty"]),
                "revenue": float(r["revenue"]),
            }
            for r in item_rows
        ],
    }


async def analytics_dashboard(
    session: AsyncSession,
    restaurant: Optional[str],
    date_from: Optional[str],
    date_to: Optional[str],
) -> Dict[str, Any]:
    """Return merchant analytics aggregates for one outlet or all outlets.

    Revenue is intentionally limited to served orders, while order volume and
    status counts include every non-cancelled order in the selected range.
    Dates are inclusive business days, matching the existing reports API.
    """
    params: Dict[str, Any] = {**business_day.params()}
    where = "1=1"
    day = business_day.sql("o.created_at")
    if restaurant and restaurant != "all":
        where += " AND r.slug = :restaurant"
        params["restaurant"] = restaurant
    dfrom = _as_date(date_from)
    dto = _as_date(date_to)
    if dfrom is not None:
        where += f" AND {day} >= :dfrom"
        params["dfrom"] = dfrom
    if dto is not None:
        where += f" AND {day} <= :dto"
        params["dto"] = dto

    totals = (await session.execute(text(f"""
        SELECT count(*) FILTER (WHERE o.status <> 'cancelled') AS orders,
               count(*) FILTER (WHERE o.status = 'served') AS completed_orders,
               count(*) FILTER (WHERE o.status <> 'cancelled' AND o.order_type = 'dine_in') AS dine_in_orders,
               count(*) FILTER (WHERE o.status <> 'cancelled' AND o.order_type = 'takeaway') AS takeaway_orders,
               count(*) FILTER (WHERE o.status = 'cancelled') AS cancelled,
               COALESCE(sum(o.total) FILTER (WHERE o.status = 'served'), 0) AS revenue,
               COALESCE(sum(o.tax) FILTER (WHERE o.status = 'served'), 0) AS tax,
               {_category_sql("o", "o.status = 'served'")}
        FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
        WHERE {where}
    """), params)).mappings().first()

    status_rows = (await session.execute(text(f"""
        SELECT o.status, count(*) AS n
        FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
        WHERE {where}
        GROUP BY o.status
    """), params)).mappings().all()

    trend_rows = (await session.execute(text(f"""
        SELECT {day} AS day,
               count(*) FILTER (WHERE o.status <> 'cancelled') AS orders,
               COALESCE(sum(o.total) FILTER (WHERE o.status = 'served'), 0) AS revenue
        FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
        WHERE {where}
        GROUP BY 1 ORDER BY day
    """), params)).mappings().all()

    item_rows = (await session.execute(text(f"""
        SELECT it->>'name' AS name,
               sum((it->>'quantity')::int) AS qty,
               sum((it->>'line_total')::numeric) AS revenue
        FROM orders o JOIN restaurants r ON r.id = o.restaurant_id,
             jsonb_array_elements(o.items) AS it
        WHERE {where} AND o.status = 'served'
        GROUP BY it->>'name' ORDER BY qty DESC LIMIT 10
    """), params)).mappings().all()

    summary_rows = (await session.execute(text(f"""
        SELECT {day} AS day,
               count(*) FILTER (WHERE o.status <> 'cancelled') AS orders,
               COALESCE(sum(o.total) FILTER (WHERE o.status = 'served'), 0) AS revenue,
               count(*) FILTER (WHERE o.status = 'served') AS completed_orders
        FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
        WHERE {where}
        GROUP BY 1 ORDER BY day DESC
    """), params)).mappings().all()

    params["outlet_all"] = restaurant == "all"
    params["outlet_slug"] = restaurant or ""
    outlet_rows = (await session.execute(text(f"""
        SELECT r.slug, r.name,
               COALESCE(sum(o.total) FILTER (WHERE o.status = 'served'), 0) AS revenue,
               count(o.id) FILTER (WHERE o.status <> 'cancelled') AS orders
        FROM restaurants r LEFT JOIN orders o ON o.restaurant_id = r.id
          AND ({' AND '.join(where.split(' AND ')[1:]) if ' AND ' in where else '1=1'})
        GROUP BY r.id, r.slug, r.name
        HAVING (:outlet_all OR r.slug = :outlet_slug)
        ORDER BY revenue DESC, r.name
    """), params)).mappings().all()

    table_where = "1=1"
    table_params: Dict[str, Any] = {}
    if restaurant and restaurant != "all":
        table_where += " AND r.slug = :table_restaurant"
        table_params["table_restaurant"] = restaurant
    active = (await session.execute(text(f"""
        SELECT count(DISTINCT o.table_number) AS n
        FROM orders o JOIN restaurants r ON r.id = o.restaurant_id
        WHERE {table_where} AND o.order_type = 'dine_in'
          AND o.status IN ('new','preparing','ready')
          AND o.table_number <> '-'
    """), table_params)).scalar() or 0

    return {
        "currency": settings.currency if 'settings' in globals() else "$",
        "total_revenue": float(totals["revenue"] or 0),
        "total_orders": int(totals["orders"] or 0),
        "completed_orders": int(totals["completed_orders"] or 0),
        "dine_in_orders": int(totals["dine_in_orders"] or 0),
        "takeaway_orders": int(totals["takeaway_orders"] or 0),
        "cancelled_orders": int(totals["cancelled"] or 0),
        "tax": float(totals["tax"] or 0),
        "by_category": _category_dict(totals),
        "active_tables": int(active),
        "total_staff": settings.staff_count,
        "by_status": {r["status"]: int(r["n"]) for r in status_rows},
        "trend": [{"date": str(r["day"]), "orders": int(r["orders"] or 0), "revenue": float(r["revenue"] or 0)} for r in trend_rows],
        "top_items": [{"name": r["name"], "quantity": int(r["qty"] or 0), "revenue": float(r["revenue"] or 0)} for r in item_rows],
        "summary": [{"date": str(r["day"]), "orders": int(r["orders"] or 0), "revenue": float(r["revenue"] or 0), "aov": float(r["revenue"] or 0) / int(r["completed_orders"] or 1) if r["completed_orders"] else 0} for r in summary_rows],
        "outlets": [{"slug": r["slug"], "name": r["name"], "revenue": float(r["revenue"] or 0), "orders": int(r["orders"] or 0)} for r in outlet_rows],
    }


async def list_restaurants(session: AsyncSession) -> List[Dict[str, Any]]:
    rows = (await session.execute(text("SELECT slug, name FROM restaurants ORDER BY name, slug"))).mappings().all()
    return [dict(r) for r in rows]


async def get_order_items_for_orders(
    session: AsyncSession, order_ids: List[int]
) -> Dict[int, List[Dict[str, Any]]]:
    """Load lifecycle rows for multiple orders with one query."""
    if not order_ids:
        return {}
    params: Dict[str, Any] = {}
    placeholders = []
    for index, order_id in enumerate(order_ids):
        key = f"oid{index}"
        params[key] = order_id
        placeholders.append(f":{key}")
    query = f"""
        SELECT id, order_id, restaurant_id, menu_item_id, name, price,
               quantity, line_total, instructions, status,
               previous_status, cancelled_at, cancelled_by,
               cancel_reason, created_at, updated_at, serve_order, item_type
        FROM order_items
        WHERE order_id IN ({", ".join(placeholders)})
        ORDER BY serve_order ASC NULLS LAST, created_at ASC, id ASC
    """
    rows = (await session.execute(text(query), params)).mappings().all()
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row["order_id"], []).append(dict(row))
    return grouped



# ---- Departments (master data) ------------------------------------------

_DEPT_COLS = "id, restaurant_id, name, display_order, is_active, created_at, icon"


async def list_departments(
    session: AsyncSession, restaurant_id: int, include_inactive: bool = True
) -> List[Dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                f"SELECT {_DEPT_COLS} FROM departments WHERE restaurant_id = :rid "
                + ("" if include_inactive else "AND is_active ")
                + "ORDER BY display_order, lower(name)"
            ),
            {"rid": restaurant_id},
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def create_department(
    session: AsyncSession,
    restaurant_id: int,
    name: str,
    display_order: int,
    icon: str = "",
) -> Dict[str, Any]:
    row = (
        await session.execute(
            text(
                f"INSERT INTO departments (restaurant_id, name, display_order, icon) "
                f"VALUES (:rid, :name, :ord, :icon) RETURNING {_DEPT_COLS}"
            ),
            {"rid": restaurant_id, "name": name, "ord": display_order, "icon": icon},
        )
    ).mappings().first()
    return dict(row)


async def update_department(
    session: AsyncSession,
    restaurant_id: int,
    dept_id: int,
    name: str,
    display_order: int,
    icon: str = "",
) -> Optional[Dict[str, Any]]:
    row = (
        await session.execute(
            text(
                f"UPDATE departments SET name = :name, display_order = :ord, icon = :icon "
                f"WHERE id = :id AND restaurant_id = :rid RETURNING {_DEPT_COLS}"
            ),
            {
                "id": dept_id,
                "rid": restaurant_id,
                "name": name,
                "ord": display_order,
                "icon": icon,
            },
        )
    ).mappings().first()
    return dict(row) if row else None


async def set_department_active(
    session: AsyncSession, restaurant_id: int, dept_id: int, is_active: bool
) -> Optional[Dict[str, Any]]:
    row = (
        await session.execute(
            text(
                f"UPDATE departments SET is_active = :a "
                f"WHERE id = :id AND restaurant_id = :rid RETURNING {_DEPT_COLS}"
            ),
            {"id": dept_id, "rid": restaurant_id, "a": is_active},
        )
    ).mappings().first()
    return dict(row) if row else None
