"""Calories and macros for one serving of a packaged product.

Taken from the same public database as the product's name (Open Food Facts),
or typed in by hand when the database has nothing. Kept with the barcode so
it is only looked up once.
"""

import re

MAX_AMOUNT = 5000          # per serving; far above any real food
FIELDS = ("calories", "protein", "carbs", "fat")
# Our field -> the database's name for it.
_THEIR_NAMES = {"calories": "energy-kcal", "protein": "proteins", "carbs": "carbohydrates", "fat": "fat"}


def _amount(value) -> float:
    """A sensible non-negative number, to one decimal place. Raises ValueError otherwise."""
    number = float(value)
    if not 0 <= number <= MAX_AMOUNT:   # also false for NaN
        raise ValueError(f"expected a number from 0 to {MAX_AMOUNT}")
    return round(number, 1)


def clean_nutrition(raw) -> dict:
    """Checked nutrition for one serving: calories, protein, carbs and fat (grams), plus what a serving is.

    Raises ValueError when a number is missing or not sensible.
    """
    if not isinstance(raw, dict):
        raise ValueError("Nutrition must be calories, protein, carbs and fat.")
    try:
        cleaned = {field: _amount(raw[field]) for field in FIELDS}
    except (KeyError, TypeError, ValueError):
        raise ValueError("Nutrition needs four numbers: calories, protein, carbs and fat.") from None
    cleaned["serving"] = re.sub(r"\s+", " ", str(raw.get("serving") or "")).strip()[:40]
    return cleaned


def nutrition_from_open_food_facts(payload) -> dict | None:
    """One serving's nutrition from an Open Food Facts answer, or None when it has none.

    The label's own serving is used when the database has it; otherwise the
    figures per 100 g, with the serving shown as "100 g".
    """
    if not isinstance(payload, dict) or payload.get("status") != 1:
        return None
    product = payload.get("product") or {}
    figures = product.get("nutriments") or {}
    for suffix, serving in (("_serving", str(product.get("serving_size") or "1 serving")), ("_100g", "100 g")):
        try:
            return clean_nutrition({**{field: figures[name + suffix] for field, name in _THEIR_NAMES.items()}, "serving": serving})
        except (KeyError, ValueError):
            continue
    return None
