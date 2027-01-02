---
name: food-logging
description: Log food in Cronometer, resolve portions, and decide when to save a Custom Food, Meal, or Recipe.
---

Use only tools listed this session. Save, log, or do both as requested.

## Find a match first

- Reuse `get_my_foods` matches. For “my usual”, check `get_recent_foods` or
  `get_frequent_foods` and confirm the portion. Skip retired items.
- Before creating, try `search_foods` with brand and product variants. Check
  labels and preparation (raw vs. cooked). Ask if matches differ materially.

## Choose what to save

Log one-offs directly. If the user wants to save something, choose based on
what one diary entry represents:

- **Custom Food** (`add_custom_food`) -- One item with nutrition supplied by
  the user or a label. If a 40 g granola bar is missing from the database,
  enter its weight, calories, and macros per bar. Ask for missing values.
- **Custom Meal** (`add_custom_meal`) -- Several foods logged together. Save
  two eggs, one slice of toast, and a banana as “My usual breakfast” so one
  entry logs all three foods in those amounts. **Or** save your usual iced
  coffee as one drink: one coffee pod, 120 mL of almond milk, and five drops
  of vanilla stevia.
- **Custom Recipe** (`add_recipe`) -- A serving of a prepared dish. Enter the
  ingredients for the whole dish: 300 g of cooked chicken, 75 g of yogurt, and
  25 g of celery make 400 g of chicken salad. For four servings, set
  `serving_grams=100`. Logging 100 g counts a quarter of each ingredient.

For meals and recipes, reuse each ingredient's `food_id`, `grams`, and optional
`measure_id`. For Weight, Atomic, or Volume ingredients, convert named units
using `grams = units × measure.grams / measure.quantity`. Ask if unclear.
Prefer existing foods. Create a Custom Food when no suitable
match exists or the available nutrition is inaccurate or incomplete.
`import_recipe` auto-saves; review matches and omissions before logging.

Read ingredients before `update_custom_meal` or `update_recipe`: a supplied
list replaces all items. Use returned IDs; meal edits can change them.

## Resolve portions

- Reuse `food_id` and `reference_serving` (`measure_id`, `translation_id`,
  and `grams`) or check that food's `get_food_details`.
- For `add_food_entry`, pass exactly one of `grams` or `measure_unit_count`.
  Select the matching `measure_id` and count individual units: three cookies
  use `measure_unit_count=3` even when the label lists two cookies per serving.
- `add_recipe` creates weight-based recipes. For a 50 g Serving, use
  `measure_unit_count=1` or `grams=50`. Half a serving is `measure_unit_count=0.5`.
- For `Recipe` measures, `measure.grams` gives units per batch. To use
  `measure_unit_count`, choose a measure with `quantity=1`: `Serving` to count
  servings, `g` to count grams, or `full recipe` to count batches. Use
  `measure_unit_count=0.5` for half a saved meal's `full recipe`.

## Log once

- `add_food_entry`: log the meal once; skip its components. Use account-local
  `YYYY-MM-DD` (default today). `auto` groups by time, or pick an enabled
  `get_diary_groups` name. Correct entries via `update_food_entry` when supported.
- Before retrying or risking duplicates, check that day's `get_food_log` or
  `get_my_foods` for saves. Report completed actions and unresolved requests.
