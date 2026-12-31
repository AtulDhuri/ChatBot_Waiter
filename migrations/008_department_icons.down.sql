-- Reverse 008: remove stored department icons.
ALTER TABLE departments DROP COLUMN IF EXISTS icon;