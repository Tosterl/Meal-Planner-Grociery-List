"""Turning a scanned barcode into a product name.

A barcode is only a number. To put a real name in the pantry it is looked up:

  1. in the names remembered on this server (barcodes.json): anything you
     named yourself, and every earlier successful lookup, so a product is
     only ever fetched from outside once;
  2. in Open Food Facts (https://world.openfoodfacts.org), a free public
     database of packaged food. Only the barcode number is sent.

A code nobody knows comes back as "not found"; the page then asks for the
name once and it is remembered from then on.
"""

import json
import re
import urllib.error
import urllib.request
from pathlib import Path

from .files import WRITE_LOCK, write_json_atomic
from . import labels
from .nutrition import nutrition_from_open_food_facts

BASE_DIR = Path(__file__).resolve().parent.parent
KNOWN_FILE = BASE_DIR / "barcodes.json"

OPEN_FOOD_FACTS_URL = ("https://world.openfoodfacts.org/api/v2/product/{code}.json"
                       "?fields=product_name,brands,quantity,serving_size,nutriments")
USER_AGENT = "MealPlannerPantry/1.0"
LOOKUP_TIMEOUT_SECONDS = 6
MAX_NAME_LENGTH = 120
# What a saved product keeps when it is saved again without these.
KEPT_UNLESS_GIVEN = ("nutrition", "ingredient", "size")
# All-capital words up to this long are taken to be real abbreviations (BBQ, 4C).
MAX_ACRONYM_LENGTH = 3

# Retail barcodes: EAN-8, UPC-A (12), EAN-13 and GTIN-14.
CODE_PATTERN = re.compile(r"^\d{8}$|^\d{12,14}$")


def clean_code(raw) -> str:
    """The barcode as digits only. Raises ValueError when it is not a retail barcode."""
    code = re.sub(r"[\s-]", "", str(raw or ""))
    if not CODE_PATTERN.match(code):
        raise ValueError("That is not a product barcode (expected 8, 12, 13 or 14 digits).")
    return code


def same_product_codes(code: str) -> list:
    """The spellings one product's barcode can have: a 12-digit UPC is the same
    product as its 13-digit form with a leading zero, and scanners report either."""
    codes = [code]
    if len(code) == 12:
        codes.append("0" + code)
    elif len(code) == 13 and code.startswith("0"):
        codes.append(code[1:])
    return codes


def clean_product(name, size="", ingredient="") -> dict:
    """A product record with tidy text. Raises ValueError when there is no name.

    `ingredient` is the plain "what it is" label (see labels.py); it is only
    kept when one is given, so an unlabelled product is guessed when looked up.
    """
    name = re.sub(r"\s+", " ", str(name or "")).strip()[:MAX_NAME_LENGTH]
    if not name:
        raise ValueError("The product needs a name.")
    product = {"name": name, "size": re.sub(r"\s+", " ", str(size or "")).strip()[:40]}
    if labels.clean_label(ingredient):
        product["ingredient"] = labels.clean_label(ingredient)
    return product


def with_label(product: dict) -> dict:
    """The product with its "what it is" label: the one saved with it, else a guess from its name."""
    return {**product, "ingredient": product.get("ingredient") or labels.guess_label(product["name"], labels.vocabulary())}


def tidy_capitals(name: str) -> str:
    """Calm down the SHOUTED words product databases are full of, and start
    with a capital: "IDAHOAN mashed potatoes" -> "Idahoan mashed potatoes".
    Short all-capital words (4C, BBQ, I.V.) are left as they are."""
    def is_shouted(word):
        return word.isupper() and sum(ch.isalnum() for ch in word) > MAX_ACRONYM_LENGTH

    tidied = " ".join(word.capitalize() if is_shouted(word) else word for word in name.split(" "))
    return tidied[:1].upper() + tidied[1:]


def product_from_open_food_facts(payload) -> dict | None:
    """Pick the name and size out of an Open Food Facts answer. None when it has no usable product."""
    if not isinstance(payload, dict) or payload.get("status") != 1:
        return None
    product = payload.get("product") or {}
    name = str(product.get("product_name") or "").strip()
    if not name:
        return None
    # Brands arrive as "Brand A, Brand B"; the first is the one on the label.
    brand = str(product.get("brands") or "").split(",")[0].strip()
    if brand and brand.lower() not in name.lower():
        name = f"{brand} {name}"
    found = clean_product(tidy_capitals(name), product.get("quantity"))
    facts = nutrition_from_open_food_facts(payload)
    if facts:
        found["nutrition"] = facts
    return found


def fetch_open_food_facts(code: str):
    """Ask Open Food Facts about one barcode. Returns its JSON answer, or None when it cannot be reached."""
    request = urllib.request.Request(OPEN_FOOD_FACTS_URL.format(code=code), headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=LOOKUP_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        # 404 is their answer for "no such product", which is not a failure to reach them.
        return {"status": 0} if error.code == 404 else None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def load_known(path: Path = KNOWN_FILE) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def remember(code: str, product: dict, path: Path = KNOWN_FILE) -> None:
    with WRITE_LOCK:   # read and write as one step, so two scans at once cannot drop each other's product
        known = load_known(path)
        known[code] = product
        write_json_atomic(path, known, sort_keys=True)


def remember_details(code: str, product: dict, path: Path = KNOWN_FILE, cleared=()) -> dict:
    """Save a product as typed, keeping what is already on file for anything
    not given this time: its nutrition, its "what it is" label and its size.
    (Logging a snack by barcode sends only the name and nutrition; renaming
    sends no nutrition. Neither should wipe the rest.) Fields named in
    `cleared` were emptied on purpose and are not kept. Returns what was saved."""
    earlier = load_known(path).get(code, {})
    kept = {field: earlier[field] for field in KEPT_UNLESS_GIVEN
            if field not in cleared and earlier.get(field) and not product.get(field)}
    product = {**product, **kept}
    remember(code, product, path)
    return product


def nutrition_for(raw_code, path: Path = KNOWN_FILE, fetch=fetch_open_food_facts) -> dict:
    """One serving's nutrition for a barcode: {"code", "name", "nutrition"}.

    "nutrition" is None when nobody has it. A product remembered before
    nutrition was kept is looked up once more and the answer saved.
    """
    found = lookup(raw_code, path, fetch)
    if not found["found"]:
        return {"code": found["code"], "name": "", "nutrition": None}
    facts = found.get("nutrition")
    if not facts:
        for spelling in same_product_codes(found["code"]):
            facts = nutrition_from_open_food_facts(fetch(spelling))
            if facts:
                saved = next(known for known in (load_known(path).get(s) for s in same_product_codes(found["code"])) if known)
                remember(found["code"], {**saved, "nutrition": facts}, path)
                break
    return {"code": found["code"], "name": found["name"], "nutrition": facts or None}


def lookup(raw_code, path: Path = KNOWN_FILE, fetch=fetch_open_food_facts) -> dict:
    """Find a product by barcode.

    Returns {"code", "found": True, "name", "size", "source"} or
    {"code", "found": False, "reason": "unknown" | "offline"}.
    """
    code = clean_code(raw_code)
    known = load_known(path)
    for spelling in same_product_codes(code):
        if spelling in known:
            return {"code": code, "found": True, "source": "remembered", **with_label(known[spelling])}

    reached_them = False
    for spelling in same_product_codes(code):
        answer = fetch(spelling)
        if answer is None:
            continue
        reached_them = True
        product = product_from_open_food_facts(answer)
        if product:
            remember(code, product, path)
            return {"code": code, "found": True, "source": "openfoodfacts", **with_label(product)}
    return {"code": code, "found": False, "reason": "unknown" if reached_them else "offline"}
