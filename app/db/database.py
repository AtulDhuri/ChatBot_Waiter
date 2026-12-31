"""Async SQLAlchemy engine, session factory, and schema bootstrap."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy import text

from app.config import settings

logger = logging.getLogger("waiter.db")

def _build_connect_args() -> dict:
    """asyncpg connect args tuned for Supabase.

    - The transaction pooler (port 6543) multiplexes connections and does NOT
      support prepared statements, so we disable asyncpg's statement cache and
      give each prepared statement a unique name to avoid collisions.
    - Supabase requires TLS, so we request SSL.
    """
    args: dict = {}
    if settings.db_requires_ssl:
        # Encrypt the connection (sslmode=require) without failing on the
        # self-signed chain Supabase's pooler presents. This mirrors libpq's
        # default behaviour for cloud Postgres and avoids CERTIFICATE_VERIFY
        # errors on Windows where the CA chain isn't in the local trust store.
        import ssl as _ssl

        ctx = _ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = _ssl.CERT_NONE
        args["ssl"] = ctx
    if settings.is_supabase_pooler:
        import uuid

        args["statement_cache_size"] = 0
        args["prepared_statement_name_func"] = lambda: f"__asyncpg_{uuid.uuid4()}__"
    return args


# Connections are kept open and reused, including against the Supabase
# transaction pooler: a new TLS connection per request cost ~1-4 s, which made
# kitchen status taps lag. This is safe with the pooler because the prepared
# statement cache is off and names are unique (see _build_connect_args), and
# all session state used here is transaction-scoped (SET LOCAL, xact locks).
# pool_recycle drops connections before the pooler's idle timeout; pre_ping
# replaces any that died anyway. DB_NULLPOOL=true restores the old behaviour.
_engine_kwargs: dict = {
    "echo": False,
    "pool_pre_ping": True,
    "connect_args": _build_connect_args(),
}
if settings.is_supabase_pooler and settings.db_nullpool:
    from sqlalchemy.pool import NullPool

    _engine_kwargs["poolclass"] = NullPool
elif settings.is_supabase_pooler:
    _engine_kwargs["pool_size"] = 5
    _engine_kwargs["max_overflow"] = 10
    _engine_kwargs["pool_recycle"] = 300
elif settings.is_supabase_session_pooler:
    # Session mode: statement caching stays ON (one round trip per query
    # instead of two). Small pool, since each connection holds a server slot.
    _engine_kwargs["pool_size"] = 5
    _engine_kwargs["max_overflow"] = 5
    _engine_kwargs["pool_recycle"] = 300
else:
    _engine_kwargs["pool_size"] = 10
    _engine_kwargs["max_overflow"] = 20

def _engine_url():
    """DATABASE_URL, plus pooler-safe dialect options.

    SQLAlchemy's asyncpg dialect keeps its own prepared-statement cache on
    each connection. Through the Supabase transaction pooler a reused
    connection may land on a different backend where that statement doesn't
    exist ("prepared statement ... does not exist"), so it must be off when
    connections are pooled (asyncpg's own cache is already off).
    """
    from sqlalchemy.engine import make_url

    url = make_url(settings.database_url)
    if settings.is_supabase_pooler:
        url = url.update_query_dict({"prepared_statement_cache_size": "0"})
    return url


engine = create_async_engine(_engine_url(), **_engine_kwargs)

AsyncSessionLocal = async_sessionmaker(
    bind=engine, expire_on_commit=False, class_=AsyncSession
)


# ---- Schema DDL ----------------------------------------------------------

_SCHEMA_STATEMENTS = [
    "CREATE EXTENSION IF NOT EXISTS vector;",
    # One row per restaurant/tenant so we can scale to multiple outlets.
    """
    CREATE TABLE IF NOT EXISTS restaurants (
        id          SERIAL PRIMARY KEY,
        slug        TEXT UNIQUE NOT NULL,
        name        TEXT NOT NULL,
        upi_vpa     TEXT,
        upi_name    TEXT,
        payment_mode TEXT NOT NULL DEFAULT 'prepaid',
        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    # Backfill columns for pre-existing installs (idempotent).
    "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS upi_vpa TEXT;",
    "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS upi_name TEXT;",
    "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS payment_mode TEXT NOT NULL DEFAULT 'prepaid';",
    "ALTER TABLE restaurants DROP CONSTRAINT IF EXISTS restaurants_payment_mode_check;",
    "ALTER TABLE restaurants ADD CONSTRAINT restaurants_payment_mode_check CHECK (payment_mode IN ('prepaid', 'postpaid'));",
    "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS tenant_id INTEGER;",
    "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS subscription_status TEXT NOT NULL DEFAULT 'TRIAL';",
    """
    CREATE TABLE IF NOT EXISTS tenants (
        id INTEGER PRIMARY KEY,
        restaurant_name TEXT NOT NULL,
        restaurant_slug TEXT UNIQUE NOT NULL,
        subscription_status TEXT NOT NULL DEFAULT 'TRIAL',
        plan_type TEXT NOT NULL DEFAULT 'TRIAL',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    # --- Tenant-level subscription (tenants is the source of truth) ---------
    # plan_type holds a subscription_plans.code. grace_period_days NULL means
    # "use SUBSCRIPTION_GRACE_DAYS from settings".
    # NOT NULL with a trial-length default: pre-existing rows get a fresh
    # trial window and the application always sets explicit dates on insert.
    "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS subscription_start_date TIMESTAMPTZ NOT NULL DEFAULT now();",
    "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS subscription_end_date TIMESTAMPTZ NOT NULL DEFAULT now() + interval '15 days';",
    "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS grace_period_days INTEGER;",
    "ALTER TABLE tenants DROP CONSTRAINT IF EXISTS tenants_subscription_status_check;",
    "ALTER TABLE tenants ADD CONSTRAINT tenants_subscription_status_check CHECK (subscription_status IN ('TRIAL','ACTIVE','EXPIRED','SUSPENDED','PENDING'));",
    "ALTER TABLE tenants DROP CONSTRAINT IF EXISTS tenants_grace_period_days_check;",
    "ALTER TABLE tenants ADD CONSTRAINT tenants_grace_period_days_check CHECK (grace_period_days IS NULL OR grace_period_days >= 0);",
    "CREATE INDEX IF NOT EXISTS tenants_subscription_end_idx ON tenants(subscription_end_date);",
    """
    CREATE TABLE IF NOT EXISTS subscription_plans (
        code TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        duration_months INTEGER NOT NULL DEFAULT 1 CHECK (duration_months >= 0),
        price NUMERIC(12, 2) NOT NULL DEFAULT 0,
        currency TEXT NOT NULL DEFAULT 'INR',
        active BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    """
    INSERT INTO subscription_plans (code, name, duration_months, price) VALUES
        ('TRIAL', 'Free Trial', 0, 0),
        ('MONTHLY', 'Monthly', 1, 0),
        ('YEARLY', 'Yearly', 12, 0)
    ON CONFLICT (code) DO NOTHING;
    """,
    # Append-only ledger: trial start, renewals, and later payments/upgrades.
    """
    CREATE TABLE IF NOT EXISTS subscription_history (
        id SERIAL PRIMARY KEY,
        tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
        event_type TEXT NOT NULL,
        plan_code TEXT,
        duration_months INTEGER,
        previous_end_date TIMESTAMPTZ,
        period_start TIMESTAMPTZ,
        period_end TIMESTAMPTZ,
        amount NUMERIC(12, 2),
        currency TEXT,
        payment_ref TEXT,
        performed_by TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS subscription_history_tenant_idx ON subscription_history(tenant_id, created_at DESC);",
    # Placeholder test prices so checkout works; change them in the table.
    "UPDATE subscription_plans SET price = 999 WHERE code = 'MONTHLY' AND price = 0;",
    "UPDATE subscription_plans SET price = 9999 WHERE code = 'YEARLY' AND price = 0;",
    # One row per checkout attempt. provider_order_id is the idempotency key:
    # a row flips to 'paid' exactly once, and only that flip renews the tenant.
    """
    CREATE TABLE IF NOT EXISTS payment_orders (
        id SERIAL PRIMARY KEY,
        tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
        plan_code TEXT NOT NULL,
        duration_months INTEGER NOT NULL,
        amount_paise BIGINT NOT NULL CHECK (amount_paise > 0),
        currency TEXT NOT NULL DEFAULT 'INR',
        provider TEXT NOT NULL DEFAULT 'razorpay',
        provider_order_id TEXT NOT NULL UNIQUE,
        provider_payment_id TEXT UNIQUE,
        status TEXT NOT NULL DEFAULT 'created' CHECK (status IN ('created','paid','failed')),
        failure_reason TEXT,
        created_by INTEGER,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        paid_at TIMESTAMPTZ
    );
    """,
    "CREATE INDEX IF NOT EXISTS payment_orders_tenant_idx ON payment_orders(tenant_id, created_at DESC);",
    """
    CREATE TABLE IF NOT EXISTS outlets (
        id INTEGER PRIMARY KEY,
        tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
        outlet_name TEXT NOT NULL,
        outlet_slug TEXT NOT NULL,
        legacy_restaurant_id INTEGER UNIQUE NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, outlet_slug)
    );
    """,
    """
    INSERT INTO tenants (id, restaurant_name, restaurant_slug, subscription_status, plan_type)
    SELECT id, name, slug, subscription_status, 'TRIAL' FROM restaurants
    ON CONFLICT (id) DO UPDATE SET restaurant_name=EXCLUDED.restaurant_name,
        restaurant_slug=EXCLUDED.restaurant_slug;
    """,
    """
    INSERT INTO outlets (id, tenant_id, outlet_name, outlet_slug, legacy_restaurant_id)
    SELECT id, id, name, slug, id FROM restaurants
    ON CONFLICT (id) DO UPDATE SET tenant_id=EXCLUDED.tenant_id,
        outlet_name=EXCLUDED.outlet_name, outlet_slug=EXCLUDED.outlet_slug;
    """,
    "UPDATE restaurants SET tenant_id = id WHERE tenant_id IS NULL;",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'restaurants_tenant_fk') THEN ALTER TABLE restaurants ADD CONSTRAINT restaurants_tenant_fk FOREIGN KEY (tenant_id) REFERENCES tenants(id); END IF; END $$;",
    # phone, GSTIN, footer). Stored as a JSONB blob so staff can edit the shop's
    # legal/receipt details from the manager dashboard without a schema change
    # per field. Defaults to an empty object; the receipt simply omits any blank.
    "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS receipt_profile JSONB NOT NULL DEFAULT '{}'::jsonb;",
    "ALTER TABLE restaurants ADD COLUMN IF NOT EXISTS subscription_status TEXT NOT NULL DEFAULT 'TRIAL';",
    "ALTER TABLE restaurants DROP CONSTRAINT IF EXISTS restaurants_subscription_status_check;",
    "ALTER TABLE restaurants ADD CONSTRAINT restaurants_subscription_status_check CHECK (subscription_status IN ('TRIAL','ACTIVE','EXPIRED','SUSPENDED'));",
    # Merchant identity and audit tables. Restaurants remain outlets; tenant_id
    # is the merchant/restaurant owner boundary used by authenticated APIs.
    """
    CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY, email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
        tenant_id INTEGER NOT NULL, outlet_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        role TEXT NOT NULL CHECK (role IN ('admin','manager','kitchen','staff')),
        active BOOLEAN NOT NULL DEFAULT true, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS name TEXT NOT NULL DEFAULT '';",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT NOT NULL DEFAULT 'admin';",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'ACTIVE';",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login TIMESTAMPTZ;",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'users_tenant_fk') THEN ALTER TABLE users ADD CONSTRAINT users_tenant_fk FOREIGN KEY (tenant_id) REFERENCES tenants(id); END IF; END $$;",
    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM users GROUP BY lower(username) HAVING count(*) > 1) THEN CREATE UNIQUE INDEX IF NOT EXISTS users_username_global_idx ON users(lower(username)); END IF; END $$;",
    """
    CREATE TABLE IF NOT EXISTS audit_logs (
        id SERIAL PRIMARY KEY, event_type TEXT NOT NULL, user_id INTEGER,
        tenant_id INTEGER, detail JSONB NOT NULL DEFAULT '{}'::jsonb,
        client_ip TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS audit_logs_event_idx ON audit_logs(event_type, created_at);",
    """
    CREATE TABLE IF NOT EXISTS password_reset_tokens (
        id SERIAL PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        token_hash TEXT NOT NULL UNIQUE,
        expires_at TIMESTAMPTZ NOT NULL,
        used_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS password_reset_user_idx ON password_reset_tokens(user_id, expires_at);",
    """
    CREATE TABLE IF NOT EXISTS documents (
        id            SERIAL PRIMARY KEY,
        restaurant_id INTEGER REFERENCES restaurants(id) ON DELETE CASCADE,
        content       TEXT NOT NULL,
        embedding     VECTOR({dim}),
        metadata      JSONB NOT NULL DEFAULT '{{}}'::jsonb,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    # Structured menu items extracted from the PDF.
    # NOTE: ``price`` is the base price (Non-AC / default zone). Per-zone
    # overrides live in ``zone_prices`` (JSONB map {zone: price}); zones not
    # listed there fall back to ``price``. ``available`` toggles sold-out.
    """
    CREATE TABLE IF NOT EXISTS menu_items (
        id            SERIAL PRIMARY KEY,
        restaurant_id INTEGER REFERENCES restaurants(id) ON DELETE CASCADE,
        name          TEXT NOT NULL,
        description   TEXT,
        category      TEXT,
        price         NUMERIC(10, 2),
        currency      TEXT DEFAULT '$',
        zone_prices   JSONB NOT NULL DEFAULT '{}'::jsonb,
        available     BOOLEAN NOT NULL DEFAULT true,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    # Backfill the zone/availability columns for pre-existing installs. Both
    # default to no-op values so existing menus bill and show exactly as before.
    "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS zone_prices JSONB NOT NULL DEFAULT '{}'::jsonb;",
    "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS available BOOLEAN NOT NULL DEFAULT true;",
    # Department master (Soup, Tandoor, Main Course, ...). Standalone for now;
    # nothing references it, so existing menu/order flows are unaffected.
    # Mirrors migrations/001_create_departments.sql.
    """
    CREATE TABLE IF NOT EXISTS departments (
        id            SERIAL PRIMARY KEY,
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        name          TEXT NOT NULL,
        display_order INTEGER NOT NULL DEFAULT 0,
        is_active     BOOLEAN NOT NULL DEFAULT true,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS departments_rid_name_idx ON departments(restaurant_id, lower(name));",
    "CREATE INDEX IF NOT EXISTS departments_rid_order_idx ON departments(restaurant_id, display_order);",
    # Department per dish (Soup, Tandoor, Beverage, ...). Plain nullable text;
    # backfilled from category so every existing item has exactly one department.
    # Mirrors migrations/002_add_menu_item_department.sql.
    "ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS department TEXT;",
    "UPDATE menu_items SET department = COALESCE(NULLIF(btrim(category), ''), 'General') WHERE department IS NULL OR btrim(department) = '';",
    # Ready inventory: dishes the chef has cooked and marked ready, tracked per
    # restaurant by dish name (same key orders use). Not tied to any order;
    # no allocation yet. Mirrors migrations/003_create_ready_inventory.sql.
    """
    CREATE TABLE IF NOT EXISTS ready_inventory (
        id            SERIAL PRIMARY KEY,
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        item_key      TEXT NOT NULL,
        name          TEXT NOT NULL,
        ready_qty     INTEGER NOT NULL DEFAULT 0 CHECK (ready_qty >= 0),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (restaurant_id, item_key)
    );
    """,
    # Predefined tables, each mapped to a pricing zone. Customers never pick a
    # zone; the table they sit at decides it. A table that is not registered
    # here defaults to the base price (zone resolves to NULL -> no override).
    """
    CREATE TABLE IF NOT EXISTS restaurant_tables (
        id            SERIAL PRIMARY KEY,
        restaurant_id INTEGER REFERENCES restaurants(id) ON DELETE CASCADE,
        table_number  TEXT NOT NULL,
        zone          TEXT NOT NULL DEFAULT 'Non-AC',
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (restaurant_id, table_number)
    );
    """,
    "CREATE INDEX IF NOT EXISTS restaurant_tables_rid_idx ON restaurant_tables(restaurant_id);",
    # Opaque QR tokens. Each physical table sticker encodes one durable, random
    # token that maps to a (tenant, table). The customer only ever sees this
    # token; the slug/tenant_id never leaves the server. `active` lets staff
    # revoke a sticker (e.g. reprint) without deleting history.
    """
    CREATE TABLE IF NOT EXISTS qr_tokens (
        token         TEXT PRIMARY KEY,
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        table_number  TEXT NOT NULL,
        active        BOOLEAN NOT NULL DEFAULT true,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (restaurant_id, table_number)
    );
    """,
    "ALTER TABLE qr_tokens ADD COLUMN IF NOT EXISTS token_type TEXT NOT NULL DEFAULT 'table';",
    "ALTER TABLE qr_tokens ALTER COLUMN table_number DROP NOT NULL;",
    "CREATE UNIQUE INDEX IF NOT EXISTS qr_tokens_takeaway_idx ON qr_tokens(restaurant_id) WHERE token_type = 'takeaway';",
    # Sessions tied to a table number.
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id            TEXT PRIMARY KEY,
        restaurant_id INTEGER REFERENCES restaurants(id) ON DELETE CASCADE,
        table_number  TEXT NOT NULL,
        customer_name TEXT,
        order_type    TEXT NOT NULL DEFAULT 'dine_in',
        cart          JSONB NOT NULL DEFAULT '[]'::jsonb,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS customer_name TEXT;",
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS order_type TEXT NOT NULL DEFAULT 'dine_in';",
    # Zone resolved from the table at session start (NULL = base price).
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS zone TEXT;",
    # Short-lived session lifecycle: `device_id` recognizes the same browser on
    # rescan (so we can continue its cart), `last_seen_at` drives sliding
    # inactivity expiry, and `expires_at` is the hard cutoff enforced on every
    # authenticated call. Backfill expires_at for pre-existing rows generously.
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS device_id TEXT;",
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now();",
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;",
    # SHA-256 of the User-Agent that first minted the session. Together with
    # device_id this pins the token to one browser/device so a captured token
    # replayed from a different client is detected and rejected. Nullable so
    # pre-existing sessions (minted before pinning) stay usable.
    "ALTER TABLE sessions ADD COLUMN IF NOT EXISTS ua_hash TEXT;",
    "CREATE INDEX IF NOT EXISTS sessions_device_idx ON sessions(restaurant_id, table_number, device_id);",
    # Placed orders — the permanent sales record and kitchen queue.
    """
    CREATE TABLE IF NOT EXISTS orders (
        id             SERIAL PRIMARY KEY,
        restaurant_id  INTEGER REFERENCES restaurants(id) ON DELETE CASCADE,
        order_no       TEXT NOT NULL,
        order_type     TEXT NOT NULL DEFAULT 'dine_in',
        table_number   TEXT NOT NULL,
        customer_name  TEXT,
        items          JSONB NOT NULL DEFAULT '[]'::jsonb,
        subtotal       NUMERIC(10, 2) NOT NULL DEFAULT 0,
        tax            NUMERIC(10, 2) NOT NULL DEFAULT 0,
        total          NUMERIC(10, 2) NOT NULL DEFAULT 0,
        currency       TEXT DEFAULT '$',
        status         TEXT NOT NULL DEFAULT 'new',
        payment_status TEXT NOT NULL DEFAULT 'paid_unverified',
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    # Backfill for pre-existing installs (idempotent).
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_type TEXT NOT NULL DEFAULT 'dine_in';",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS customer_name TEXT;",
    # Zone frozen onto the order at placement so past bills never change if a
    # table's zone is later reassigned.
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS zone TEXT;",
    # Each order is bound to the session (and device) that placed it. This is
    # what lets a customer see ONLY their own session's orders, keeps every
    # scan/order a separate transaction (never merged by table), and lets us
    # end a session once all of its orders are served. Nullable so pre-existing
    # orders (placed before this column existed) stay valid.
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS session_id TEXT;",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS device_id TEXT;",
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;",
    "CREATE INDEX IF NOT EXISTS orders_session_idx ON orders(session_id);",
    "CREATE INDEX IF NOT EXISTS orders_closed_idx ON orders(closed_at);",
    "CREATE INDEX IF NOT EXISTS orders_restaurant_idx ON orders(restaurant_id);",
    "CREATE INDEX IF NOT EXISTS orders_status_idx ON orders(status);",
    "CREATE INDEX IF NOT EXISTS orders_created_idx ON orders(created_at);",
    # Security audit trail. Replay attempts (a token used from a different
    # device/UA than it was bound to) are recorded here so staff monitoring can
    # surface and alert on suspicious activity per outlet.
    """
    CREATE TABLE IF NOT EXISTS security_events (
        id             SERIAL PRIMARY KEY,
        event_type     TEXT NOT NULL,
        restaurant_id  INTEGER,
        session_id     TEXT,
        table_number   TEXT,
        detail         JSONB NOT NULL DEFAULT '{}'::jsonb,
        client_ip      TEXT,
        created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS security_events_type_idx ON security_events(event_type);",
    "CREATE INDEX IF NOT EXISTS security_events_rid_idx ON security_events(restaurant_id);",
    "CREATE INDEX IF NOT EXISTS security_events_created_idx ON security_events(created_at);",
    # Similarity index for fast ANN retrieval.
    """
    CREATE INDEX IF NOT EXISTS documents_embedding_idx
    ON documents USING ivfflat (embedding vector_cosine_ops)
    WITH (lists = 100);
    """,
    "CREATE INDEX IF NOT EXISTS documents_restaurant_idx ON documents(restaurant_id);",
    "CREATE INDEX IF NOT EXISTS menu_items_restaurant_idx ON menu_items(restaurant_id);",
    "CREATE INDEX IF NOT EXISTS sessions_restaurant_idx ON sessions(restaurant_id);",
    # Item-level lifecycle tracking tables.
    # Each order item is a separate row with its own status lifecycle
    # (pending -> accepted -> preparing -> ready -> served, or cancelled).
    """
    CREATE TABLE IF NOT EXISTS order_items (
        id            SERIAL PRIMARY KEY,
        order_id      INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        menu_item_id  INTEGER REFERENCES menu_items(id) ON DELETE SET NULL,
        name          TEXT NOT NULL,
        price         NUMERIC(10, 2) NOT NULL DEFAULT 0,
        quantity      INTEGER NOT NULL DEFAULT 1,
        line_total    NUMERIC(10, 2) NOT NULL DEFAULT 0,
        instructions  TEXT DEFAULT '',
        status        TEXT NOT NULL DEFAULT 'pending',
        previous_status TEXT,
        cancelled_at  TIMESTAMPTZ,
        cancelled_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
        cancel_reason TEXT,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (order_id, menu_item_id, name)
    );
    """,
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending';",
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS previous_status TEXT;",
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;",
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS cancelled_by INTEGER REFERENCES users(id) ON DELETE SET NULL;",
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS cancel_reason TEXT;",
    # Customer-chosen serving sequence (1 = serve first). NULL on legacy rows.
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS serve_order INTEGER;",
    # 'food' or 'beverage': each is taxed at its own rate. Legacy rows = food.
    "ALTER TABLE order_items ADD COLUMN IF NOT EXISTS item_type TEXT NOT NULL DEFAULT 'food';",
    # Per-kind {subtotal, tax_rate, tax, total} frozen on the order so past bills
    # keep the rates that applied. NULL on orders placed before this existed.
    "ALTER TABLE orders ADD COLUMN IF NOT EXISTS tax_breakdown JSONB;",
    "ALTER TABLE order_items DROP CONSTRAINT IF EXISTS order_items_status_check;",
    "ALTER TABLE order_items ADD CONSTRAINT order_items_status_check CHECK (status IN ('pending', 'accepted', 'preparing', 'ready', 'served', 'cancelled'));",
    "CREATE INDEX IF NOT EXISTS order_items_order_idx ON order_items(order_id);",
    "CREATE INDEX IF NOT EXISTS order_items_status_idx ON order_items(status);",
    "CREATE INDEX IF NOT EXISTS order_items_restaurant_idx ON order_items(restaurant_id);",
    # 004_voice_kot_execution: allow a KOT line to be split by quantity
    # (voice "2 ready" on a line of 3), and remember confirmed voice commands
    # for idempotency. Reverse with migrations/004_voice_kot_execution.down.sql.
    "ALTER TABLE order_items DROP CONSTRAINT IF EXISTS order_items_order_id_menu_item_id_name_key;",
    """
    CREATE TABLE IF NOT EXISTS voice_command_executions (
        execution_id  TEXT PRIMARY KEY,
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        user_id       INTEGER,
        request_hash  TEXT NOT NULL,
        status        TEXT NOT NULL,
        result        JSONB,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS voice_command_executions_rid_idx ON voice_command_executions (restaurant_id, created_at);",
    """
    CREATE TABLE IF NOT EXISTS item_status_history (
        id            SERIAL PRIMARY KEY,
        order_item_id INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
        order_id      INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        from_status   TEXT,
        to_status     TEXT NOT NULL,
        changed_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
        changed_by_role TEXT,
        reason       TEXT,
        metadata      JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "CREATE INDEX IF NOT EXISTS item_status_history_item_idx ON item_status_history(order_item_id, created_at);",
    "CREATE INDEX IF NOT EXISTS item_status_history_order_idx ON item_status_history(order_id, created_at);",
    """
    CREATE TABLE IF NOT EXISTS item_cancellations (
        id                SERIAL PRIMARY KEY,
        order_item_id     INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
        order_id          INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        restaurant_id     INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        cancelled_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
        cancelled_by_role TEXT,
        reason           TEXT,
        refund_required  BOOLEAN NOT NULL DEFAULT false,
        refund_amount    NUMERIC(10, 2) NOT NULL DEFAULT 0,
        refund_status    TEXT NOT NULL DEFAULT 'pending',
        refund_policy    TEXT,
        previous_quantity INTEGER NOT NULL DEFAULT 1,
        new_quantity     INTEGER NOT NULL DEFAULT 0,
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
    );
    """,
    "ALTER TABLE item_cancellations ADD COLUMN IF NOT EXISTS refund_required BOOLEAN NOT NULL DEFAULT false;",
    "ALTER TABLE item_cancellations ADD COLUMN IF NOT EXISTS refund_amount NUMERIC(10, 2) NOT NULL DEFAULT 0;",
    "ALTER TABLE item_cancellations ADD COLUMN IF NOT EXISTS refund_status TEXT NOT NULL DEFAULT 'pending';",
    "ALTER TABLE item_cancellations ADD COLUMN IF NOT EXISTS refund_policy TEXT;",
    "ALTER TABLE item_cancellations ADD COLUMN IF NOT EXISTS previous_quantity INTEGER NOT NULL DEFAULT 1;",
    "ALTER TABLE item_cancellations ADD COLUMN IF NOT EXISTS new_quantity INTEGER NOT NULL DEFAULT 0;",
    "ALTER TABLE item_cancellations DROP CONSTRAINT IF EXISTS item_cancellations_refund_status_check;",
    "ALTER TABLE item_cancellations ADD CONSTRAINT item_cancellations_refund_status_check CHECK (refund_status IN ('pending', 'processed', 'failed', 'not_required'));",
    "CREATE INDEX IF NOT EXISTS item_cancellations_order_idx ON item_cancellations(order_id, created_at);",
    """
    CREATE TABLE IF NOT EXISTS restaurant_settings (
        id                  SERIAL PRIMARY KEY,
        restaurant_id       INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        setting_key         TEXT NOT NULL,
        setting_value       JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_by          INTEGER REFERENCES users(id) ON DELETE SET NULL,
        updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
        UNIQUE (restaurant_id, setting_key)
    );
    """,
    "CREATE INDEX IF NOT EXISTS restaurant_settings_rid_idx ON restaurant_settings(restaurant_id);",
    # Backfill default refund policy for existing restaurants.
    """
    INSERT INTO restaurant_settings (restaurant_id, setting_key, setting_value)
    SELECT r.id, 'refund_policy', '{"mode": "proportional", "prepaid_full_refund": true, "postpaid_no_charge": true}'::jsonb
    FROM restaurants r
    ON CONFLICT (restaurant_id, setting_key) DO NOTHING;
    """,
    # Enable realtime for new tables. Guard the publication check so this schema
    # also runs on a plain offline PostgreSQL instance without Supabase.
    """
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime')
         AND NOT EXISTS (SELECT 1 FROM pg_publication_tables WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = 'order_items')
      THEN ALTER PUBLICATION supabase_realtime ADD TABLE public.order_items;
      END IF;
    END $$;
    """,
    """
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime')
         AND NOT EXISTS (SELECT 1 FROM pg_publication_tables WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = 'item_status_history')
      THEN ALTER PUBLICATION supabase_realtime ADD TABLE public.item_status_history;
      END IF;
    END $$;
    """,
    """
    DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime')
         AND NOT EXISTS (SELECT 1 FROM pg_publication_tables WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = 'item_cancellations')
      THEN ALTER PUBLICATION supabase_realtime ADD TABLE public.item_cancellations;
      END IF;
    END $$;
    """,
    # The realtime hub (app/services/realtime_hub.py) also subscribes to
    # orders and menu_items. On a fresh Supabase project they are not in the
    # publication, which makes the subscription fail.
    """
    DO $$
    DECLARE t text;
    BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_publication WHERE pubname = 'supabase_realtime') THEN
        RETURN;
      END IF;
      FOREACH t IN ARRAY ARRAY['orders', 'menu_items'] LOOP
        IF to_regclass('public.' || t) IS NOT NULL
           AND NOT EXISTS (
             SELECT 1 FROM pg_publication_tables
             WHERE pubname = 'supabase_realtime' AND schemaname = 'public' AND tablename = t
           ) THEN
          EXECUTE format('ALTER PUBLICATION supabase_realtime ADD TABLE public.%I', t);
        END IF;
      END LOOP;
    END $$;
    """,
    # ---- Row-level security (Supabase Data API / Realtime lockdown) --------
    # The backend connects as a BYPASSRLS role, so none of this affects it.
    # Browsers never receive any Supabase URL/key/token, and anyone who finds
    # the anon key anyway must see nothing:
    #   1. RLS on for every public table, all anon/authenticated grants revoked,
    #      no policies for those roles.
    #   2. Only service_role (used by the server-side realtime relay) may read
    #      the realtime tables.
    # Runs on every boot so tables added later are locked down too. Skipped
    # on plain Postgres (no Supabase roles / auth.jwt()).
    """
    DO $$
    DECLARE t text;
    BEGIN
      FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
      END LOOP;

      IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon')
         OR NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated')
         OR to_regprocedure('auth.jwt()') IS NULL THEN
        RETURN;
      END IF;

      FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' LOOP
        EXECUTE format('REVOKE ALL ON public.%I FROM anon, authenticated', t);
      END LOOP;
      EXECUTE 'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon, authenticated';
      EXECUTE 'REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM anon, authenticated';

      -- Browsers never query Supabase (realtime is relayed by the server via
      -- /events/*), so anon/authenticated get no policies at all. Remove any
      -- policies left by earlier versions.
      FOR t IN SELECT tablename FROM pg_policies
               WHERE schemaname = 'public'
                 AND policyname IN ('dineos_staff_select', 'dineos_customer_select') LOOP
        EXECUTE format('DROP POLICY IF EXISTS dineos_staff_select ON public.%I', t);
        EXECUTE format('DROP POLICY IF EXISTS dineos_customer_select ON public.%I', t);
      END LOOP;

      -- The server-side relay authenticates as service_role (BYPASSRLS).
      IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        FOREACH t IN ARRAY ARRAY['orders', 'order_items', 'menu_items'] LOOP
          IF to_regclass('public.' || t) IS NOT NULL THEN
            EXECUTE format('GRANT SELECT ON public.%I TO service_role', t);
          END IF;
        END LOOP;
      END IF;
    END $$;
    """,
    # ---- Offline PostgreSQL realtime -------------------------------------
    # Plain PostgreSQL has no Supabase Realtime service. These triggers send
    # small NOTIFY payloads with only routing keys; each module process LISTENs
    # on the same channel and tells its own browsers to refetch.
    """
    CREATE OR REPLACE FUNCTION dineos_notify_change() RETURNS trigger AS $func$
    DECLARE
        rec jsonb;
    BEGIN
        IF TG_TABLE_NAME = 'orders' THEN
            rec := jsonb_build_object(
                'id', COALESCE(NEW.id, OLD.id),
                'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
                'session_id', COALESCE(NEW.session_id, OLD.session_id),
                'status', COALESCE(NEW.status, OLD.status),
                'payment_status', COALESCE(NEW.payment_status, OLD.payment_status)
            );
        ELSIF TG_TABLE_NAME = 'order_items' THEN
            rec := jsonb_build_object(
                'id', COALESCE(NEW.id, OLD.id),
                'order_id', COALESCE(NEW.order_id, OLD.order_id),
                'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
                'status', COALESCE(NEW.status, OLD.status)
            );
        ELSIF TG_TABLE_NAME = 'menu_items' THEN
            rec := jsonb_build_object(
                'id', COALESCE(NEW.id, OLD.id),
                'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
                'available', COALESCE(NEW.available, OLD.available)
            );
        ELSIF TG_TABLE_NAME = 'waiter_table_states' THEN
            rec := jsonb_build_object(
                'restaurant_id', COALESCE(NEW.restaurant_id, OLD.restaurant_id),
                'table_key', COALESCE(NEW.table_key, OLD.table_key),
                'state', COALESCE(NEW.state, OLD.state)
            );
        ELSE
            rec := '{}'::jsonb;
        END IF;
        PERFORM pg_notify(
            'dineos_changes',
            jsonb_build_object(
                'table', TG_TABLE_NAME,
                'type', TG_OP,
                'record', rec
            )::text
        );
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END;
    $func$ LANGUAGE plpgsql;
    """,
    "DROP TRIGGER IF EXISTS dineos_orders_notify ON orders;",
    """
    CREATE TRIGGER dineos_orders_notify
    AFTER INSERT OR UPDATE OR DELETE ON orders
    FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();
    """,
    "DROP TRIGGER IF EXISTS dineos_order_items_notify ON order_items;",
    """
    CREATE TRIGGER dineos_order_items_notify
    AFTER INSERT OR UPDATE OR DELETE ON order_items
    FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();
    """,
    "DROP TRIGGER IF EXISTS dineos_menu_items_notify ON menu_items;",
    """
    CREATE TRIGGER dineos_menu_items_notify
    AFTER INSERT OR UPDATE OR DELETE ON menu_items
    FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();
    """,
    # ---- Waiter table service ---------------------------------------------
    # The waiter module uses the existing restaurant_tables mapping. Only the
    # transient service state (bill requested / clean / parcel reservation)
    # is waiter-owned.
    """
    CREATE TABLE IF NOT EXISTS waiter_table_states (
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        table_key     TEXT NOT NULL,
        state         TEXT NOT NULL CHECK (state IN ('bill', 'clean', 'parcel')),
        updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (restaurant_id, table_key)
    );
    """,
    "CREATE INDEX IF NOT EXISTS waiter_table_states_rid_idx ON waiter_table_states(restaurant_id);",
    "DROP TRIGGER IF EXISTS dineos_waiter_states_notify ON waiter_table_states;",
    """
    CREATE TRIGGER dineos_waiter_states_notify
    AFTER INSERT OR UPDATE OR DELETE ON waiter_table_states
    FOR EACH ROW EXECUTE FUNCTION dineos_notify_change();
    """,
    # A manager/customer settlement of the final open order also moves the
    # waiter table to clean, so all modules see the same table lifecycle.
    """
    CREATE OR REPLACE FUNCTION dineos_sync_waiter_table() RETURNS trigger AS $func$
    DECLARE
        key text;
    BEGIN
        IF NEW.payment_status = 'verified'
           AND NEW.status = 'served'
           AND (
                NEW.order_type = 'dine_in'
                OR (NEW.order_type = 'takeaway' AND NEW.table_number ~ '^P[0-9]+$')
           )
           AND NOT EXISTS (
                SELECT 1 FROM orders o
                WHERE o.restaurant_id = NEW.restaurant_id
                  AND o.table_number = NEW.table_number
                  AND o.id <> NEW.id
                  AND o.closed_at IS NULL
                  AND (o.payment_status <> 'verified' OR o.status <> 'served')
           )
        THEN
            key := CASE
                WHEN NEW.order_type = 'takeaway' AND NEW.table_number ~ '^P[0-9]+$'
                    THEN NEW.table_number
                ELSE 'D' || NEW.table_number
            END;
            INSERT INTO waiter_table_states (restaurant_id, table_key, state)
            VALUES (NEW.restaurant_id, key, 'clean')
            ON CONFLICT (restaurant_id, table_key) DO UPDATE
                SET state = 'clean', updated_at = now();
        END IF;
        RETURN NEW;
    END;
    $func$ LANGUAGE plpgsql;
    """,
    "DROP TRIGGER IF EXISTS dineos_orders_waiter_sync ON orders;",
    """
    CREATE TRIGGER dineos_orders_waiter_sync
    AFTER UPDATE OF payment_status, status ON orders
    FOR EACH ROW
    WHEN (NEW.payment_status = 'verified' AND NEW.status = 'served')
    EXECUTE FUNCTION dineos_sync_waiter_table();
    """,
    # ---- Staff roles -------------------------------------------------------
    # Waiter is a first-class staff role for table service.
    "ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;",
    "ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('admin','manager','kitchen','waiter','staff'));",
    # ---- Waiter section assignments --------------------------------------
    # Sections are the existing restaurant_tables.zone values. A waiter can be
    # assigned to one or more sections; no assignment means no table access.
    """
    CREATE TABLE IF NOT EXISTS waiter_sections (
        restaurant_id INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
        user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        section       TEXT NOT NULL,
        created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY (user_id, section)
    );
    """,
    "CREATE INDEX IF NOT EXISTS waiter_sections_rid_idx ON waiter_sections(restaurant_id);",
    # ---- Department icons --------------------------------------------------
    # Icons are stored on the department row and used by the picture KOT.
    "ALTER TABLE departments ADD COLUMN IF NOT EXISTS icon TEXT NOT NULL DEFAULT '';",
    """
    UPDATE departments SET icon = CASE
        WHEN lower(name) ~ 'soup|shorba|broth' THEN '🥣'
        WHEN lower(name) ~ 'tandoor|kebab|tikka|grill|bbq' THEN '🔥'
        WHEN lower(name) ~ 'bread|naan|roti|paratha' THEN '🫓'
        WHEN lower(name) ~ 'rice|biryani|pulao' THEN '🍛'
        WHEN lower(name) ~ 'chinese|noodle|hakka|manchurian' THEN '🥡'
        WHEN lower(name) ~ 'drink|beverage|juice|coffee|tea|chai|lassi|bar|mocktail' THEN '🥤'
        WHEN lower(name) ~ 'sweet|dessert|ice ?cream|gulab' THEN '🍨'
        WHEN lower(name) ~ 'salad' THEN '🥗'
        WHEN lower(name) ~ 'pizza' THEN '🍕'
        WHEN lower(name) ~ 'burger' THEN '🍔'
        WHEN lower(name) ~ 'curry|gravy|dal|paneer|masala' THEN '🍲'
        WHEN lower(name) ~ 'starter|appetizer|snack' THEN '🍢'
        WHEN lower(name) ~ 'main course|main|thali' THEN '🍛'
        WHEN lower(name) ~ 'chicken|mutton|fish|prawn|meat|egg' THEN '🍗'
        WHEN lower(name) ~ 'breakfast' THEN '🍳'
        ELSE '🍽️'
    END
    WHERE icon IS NULL OR btrim(icon) = '';
    """,
]


async def init_db() -> None:
    """Create extension, tables and indexes if they do not exist.

    Only statements that contain the ``{dim}`` placeholder are run through
    ``str.format``; the rest are executed verbatim. This is important because
    some DDL contains literal braces (e.g. ``'{}'::jsonb`` defaults) that
    ``str.format`` would otherwise try to interpret as replacement fields.
    """
    # Several processes can start at once (multiple workers, or a new deploy
    # overlapping the old instance). Running the DDL concurrently can deadlock
    # (each holds a table lock the other needs), so:
    #   1. a transaction-level advisory lock lets only one process migrate at
    #      a time (the others wait, then find every statement already applied);
    #   2. a deadlock / lock timeout against ordinary traffic is retried, which
    #      is safe because every statement is idempotent and the whole run is
    #      one transaction that rolls back on failure.
    attempts = 5
    for attempt in range(1, attempts + 1):
        try:
            async with engine.begin() as conn:
                await conn.execute(text("SET LOCAL lock_timeout = '30s'"))
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"), {"key": _MIGRATION_LOCK_KEY}
                )
                await _run_schema_statements(conn)
            return
        except Exception as exc:
            if attempt < attempts and _is_lock_conflict(exc):
                delay = attempt * 2
                logger.warning(
                    "Schema bootstrap hit a lock conflict (attempt %d/%d); retrying in %ds.",
                    attempt, attempts, delay,
                )
                await asyncio.sleep(delay)
                continue
            raise


# Arbitrary constant shared by every instance of this app.
_MIGRATION_LOCK_KEY = 7_426_190_331


def _is_lock_conflict(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "deadlock detected" in msg or "lock timeout" in msg or "could not obtain lock" in msg


async def _run_schema_statements(conn) -> None:
    for index, stmt in enumerate(_SCHEMA_STATEMENTS, start=1):
        sql = (
            stmt.format(dim=settings.embedding_dim)
            if "{dim}" in stmt
            else stmt
        )
        try:
            await conn.execute(text(sql))
        except Exception as exc:
            if _is_lock_conflict(exc):
                raise  # init_db retries; don't log it as a schema error
            preview = " ".join(sql.split())[:240]
            logger.exception("Schema bootstrap failed at statement %d: %s", index, preview)
            raise


async def check_db() -> None:
    """Fail fast when the database is unreachable without applying DDL."""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def applied_migrations() -> list[str]:
    """Return applied migration versions, or an empty list before migration."""
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(
                text("SELECT version FROM schema_migrations ORDER BY version")
            )).scalars().all()
            return list(rows)
    except Exception:
        return []


async def dispose_db() -> None:
    await engine.dispose()


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Context-managed session with commit/rollback handling."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a session."""
    async with session_scope() as session:
        yield session
