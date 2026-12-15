-- Rollback for 002. Drops the department values (category is untouched).
ALTER TABLE menu_items DROP COLUMN IF EXISTS department;
