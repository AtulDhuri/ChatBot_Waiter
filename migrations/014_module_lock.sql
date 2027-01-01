-- A locked module switch is controlled by the provider in the database. The
-- restaurant admin can see it but cannot change it.
ALTER TABLE tenant_modules ADD COLUMN IF NOT EXISTS locked BOOLEAN NOT NULL DEFAULT false;
