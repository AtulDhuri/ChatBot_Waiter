-- 002: Department per menu item. Idempotent; safe to re-run.
ALTER TABLE menu_items ADD COLUMN IF NOT EXISTS department TEXT;
-- Backfill: department = category (lossless); 'General' only when category is empty.
UPDATE menu_items
   SET department = COALESCE(NULLIF(btrim(category), ''), 'General')
 WHERE department IS NULL OR btrim(department) = '';
