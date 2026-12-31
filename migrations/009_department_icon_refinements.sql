-- 009: Refine icons for common department names without changing 008.
UPDATE departments
SET icon = CASE
    WHEN lower(name) ~ 'starter|appetizer|snack' THEN '🍢'
    WHEN lower(name) ~ 'main course|main|thali' THEN '🍛'
    ELSE icon
END
WHERE (icon IS NULL OR btrim(icon) = '' OR icon = '🍽️')
  AND lower(name) ~ 'starter|appetizer|snack|main course|main|thali';