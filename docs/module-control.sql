-- Provider control of the Customer and Rooms modules for one outlet.
-- Start the app once first, so that migration 014 has run.
-- Change 'pari' to the outlet's slug. A change applies within 15 seconds.
-- The restaurant admin cannot change a locked module.

-- Switch OFF and lock. For ON, change both "false, true" to "true, true".
INSERT INTO tenant_modules (tenant_id, module_code, enabled, locked)
SELECT r.tenant_id, m.code, false, true
  FROM restaurants r CROSS JOIN (VALUES ('customer'), ('rooms')) AS m(code)
 WHERE r.slug = 'pari'
ON CONFLICT (tenant_id, module_code)
DO UPDATE SET enabled = EXCLUDED.enabled, locked = EXCLUDED.locked, updated_at = now();

-- Show the current state.
SELECT r.slug, m.module_code, m.enabled, m.locked
  FROM tenant_modules m JOIN restaurants r ON r.tenant_id = m.tenant_id
 WHERE r.slug = 'pari' ORDER BY m.module_code;

-- Give the admin control again:
-- UPDATE tenant_modules SET locked = false
--  WHERE tenant_id = (SELECT tenant_id FROM restaurants WHERE slug = 'pari');
