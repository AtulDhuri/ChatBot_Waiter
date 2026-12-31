-- Per-tenant module switches. Prices are catalog data, not entitlement rows.
CREATE TABLE IF NOT EXISTS module_catalog (
    code        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_core     BOOLEAN NOT NULL DEFAULT false,
    active      BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO module_catalog (code, name, description, is_core) VALUES
    ('kitchen', 'Kitchen', 'Kitchen display, KOT and item preparation', true),
    ('waiter', 'Waiter', 'Table service, order taking and billing', false),
    ('manager', 'Manager', 'Orders, menu, reports, staff and settings', false),
    ('customer', 'Customer QR ordering', 'Guest menu, cart and payment via QR', false),
    ('rooms', 'Rooms', 'Room-service ordering and separate food bills', false)
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS tenant_modules (
    tenant_id   INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    module_code TEXT NOT NULL REFERENCES module_catalog(code) ON DELETE RESTRICT,
    enabled     BOOLEAN NOT NULL DEFAULT true,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, module_code)
);

CREATE INDEX IF NOT EXISTS tenant_modules_tenant_idx
    ON tenant_modules (tenant_id, enabled);

-- Existing installations keep their current behavior: the four existing
-- modules stay enabled. Rooms is a future add-on and starts disabled.
INSERT INTO tenant_modules (tenant_id, module_code, enabled)
SELECT t.id, m.code, (m.code <> 'rooms')
FROM tenants t
CROSS JOIN module_catalog m
ON CONFLICT (tenant_id, module_code) DO NOTHING;
