-- 008: Department icons for the picture Kitchen/KOT screen.
ALTER TABLE departments ADD COLUMN IF NOT EXISTS icon TEXT NOT NULL DEFAULT '';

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
    WHEN lower(name) ~ 'chicken|mutton|fish|prawn|meat|egg' THEN '🍗'
    WHEN lower(name) ~ 'breakfast' THEN '🍳'
    ELSE '🍽️'
END
WHERE icon IS NULL OR btrim(icon) = '';