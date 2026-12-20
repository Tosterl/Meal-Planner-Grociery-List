"""What is already in the cabinet, and taking it off a grocery list.

The pantry is edited in the browser. The page sends the server a snapshot of
it (the hand-entered items and the Kroger products) whenever it changes, so
that every device shows the same pantry and so the grocery list handed to
other programs can leave out what is already at home.

The matching rules mirror the ones the page uses for its own grocery list
(pantryKeyMatchesItem, krogerPantryMatchesIngredient and labelCoversItem in
index.html). The
page can also convert between units (oz to lb); here amounts are only
compared when the units are the same, and otherwise by plain number, which
is the page's own fallback.
"""

import json
import re
from datetime import datetime
from pathlib import Path

from .files import WRITE_LOCK, write_json_atomic
from .labels import label_covers
from .units import normalize_unit

BASE_DIR = Path(__file__).resolve().parent.parent
SNAPSHOT_FILE = BASE_DIR / "pantry_snapshot.json"

MAX_ITEMS = 2000  # far above any real pantry; guards against a runaway request

# A product whose name continues with one of these is a different food:
# "honey" is not covered by "honey chicken".
_OTHER_FOOD_WORDS = frozenset("""
chicken beef pork fish salmon shrimp cake cookie cookies cereal pasta noodle
noodles chips crisps bar bars sauce salsa dressing paste stir-in soda drink
drinks water juice tea coffee conditioner shampoo lotion spray cream scrub
powder seed
""".split())


def empty_snapshot() -> dict:
    return {"manual": {}, "kroger": [], "updated": None}


def clean_snapshot(data) -> dict:
    """Check a snapshot sent by the page and keep only the fields that are used.

    Raises ValueError when it is not shaped like a pantry.
    """
    if not isinstance(data, dict):
        raise ValueError("The pantry must be an object")
    manual, kroger = data.get("manual", {}), data.get("kroger", [])
    if not isinstance(manual, dict) or not isinstance(kroger, list):
        raise ValueError("The pantry must have 'manual' (object) and 'kroger' (list)")
    if len(manual) > MAX_ITEMS or len(kroger) > MAX_ITEMS:
        raise ValueError("The pantry has too many items")
    if not all(isinstance(entry, dict) for entry in list(manual.values()) + kroger):
        raise ValueError("Every pantry item must be an object")
    return {"manual": manual, "kroger": kroger, "updated": datetime.now().isoformat(timespec="seconds")}


def load_snapshot(path: Path = SNAPSHOT_FILE) -> dict:
    """The last pantry the page sent, or an empty one."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return {**empty_snapshot(), **data} if isinstance(data, dict) else empty_snapshot()
    except (OSError, json.JSONDecodeError):
        return empty_snapshot()


def save_snapshot(snapshot: dict, path: Path = SNAPSHOT_FILE) -> None:
    write_json_atomic(path, snapshot)


class StalePantry(Exception):
    """The page sent a pantry based on a copy that another device has since replaced."""

    def __init__(self, current: dict):
        super().__init__("The pantry was changed on another device")
        self.current = current


def save_if_current(snapshot: dict, based_on, path: Path = SNAPSHOT_FILE) -> dict:
    """Save a checked snapshot unless it was built on an out-of-date copy.

    `based_on` is the "updated" stamp of the copy the page last received, or
    None from a page that does not say (older pages), which is accepted as
    before. Raises StalePantry holding the current pantry when a different
    device saved in between, so one device cannot wipe another's changes.
    """
    with WRITE_LOCK:
        current = load_snapshot(path)
        if based_on is not None and current["updated"] and based_on != current["updated"]:
            raise StalePantry(current)
        save_snapshot(snapshot, path)
    return snapshot


def _phrase_position(words: list, phrase: list) -> int:
    """Where `phrase` appears as consecutive whole words in `words`, or -1."""
    if not phrase or len(phrase) > len(words):
        return -1
    for start in range(len(words) - len(phrase) + 1):
        if words[start:start + len(phrase)] == phrase:
            return start
    return -1


def manual_key_matches(key: str, item: str) -> bool:
    """A hand-entered pantry name covers a grocery item when either contains
    the other as whole words: "olive oil" covers "extra virgin olive oil"."""
    key, item = key.lower().strip(), item.lower().strip()
    if key == item:
        return True
    key_words, item_words = key.split(), item.split()
    return _phrase_position(item_words, key_words) >= 0 or _phrase_position(key_words, item_words) >= 0


def product_matches(product_name: str, item: str) -> bool:
    """A Kroger product covers a grocery item when the item appears in its
    name as whole words and what follows is not a different food."""
    product_words = [word for word in re.split(r"[\s,()]+", product_name.lower()) if word]
    item_words = item.lower().split()
    position = _phrase_position(product_words, item_words)
    if position < 0:
        return False
    return not any(word in _OTHER_FOOD_WORDS for word in product_words[position + len(item_words):])


def product_covers(product: dict, item: str) -> bool:
    """A product with a plain "what it is" label is matched on that label
    alone, so its brand and packet wording do not matter. One without a label
    (older Kroger products) is matched on its name as before."""
    label = str(product.get("ingredient") or "").strip()
    if label:
        return label_covers(label, item)
    return product_matches(str(product.get("name", "")), item)


def _number(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _what_is_at_home(item: str, snapshot: dict):
    """(quantity, unit) of this item in the pantry, or None. Hand-entered items win."""
    manual = snapshot.get("manual", {})
    entry = manual.get(item) or next(
        (value for key, value in manual.items() if manual_key_matches(key, item)), None)
    if entry is not None:
        return _number(entry.get("qty")), normalize_unit(str(entry.get("unit") or ""))
    product = next((p for p in snapshot.get("kroger", []) if product_covers(p, item)), None)
    if product is not None:
        return _number(product.get("qty"), 1.0) or 1.0, normalize_unit(str(product.get("size") or ""))
    return None


def subtract_pantry(grocery: dict, snapshot: dict) -> tuple:
    """Take what is at home off a grocery list.

    grocery is {item: {unit: qty}}. Returns (still_needed, covered_items):
    still_needed has the same shape, without the items fully covered and with
    partly covered items reduced; covered_items lists the names left out.
    """
    still_needed, covered = {}, []
    for item, needed_by_unit in grocery.items():
        at_home = _what_is_at_home(item, snapshot)
        if at_home is None or at_home[0] <= 0:
            still_needed[item] = dict(needed_by_unit)
            continue
        have, have_unit = at_home
        # Compare against the matching unit when there is one, else the first unit.
        unit = have_unit if have_unit in needed_by_unit else next(iter(needed_by_unit), "")
        needed = needed_by_unit.get(unit, 0)
        if have >= needed and len(needed_by_unit) <= 1:
            covered.append(item)
            continue
        remaining = dict(needed_by_unit)
        if have >= needed:
            del remaining[unit]
        else:
            remaining[unit] = needed - have
        still_needed[item] = remaining
    return still_needed, covered
