"""Working out what a product IS, in plain cooking words.

A scanned product has the name on its packet ("Stonemill Pure Ground Black
Pepper"). Recipes ask for an ingredient ("black pepper"). So each product
also carries a plain label, and the grocery list is matched on that label:
the brand and the shop stop mattering.

The label is guessed here from the product name and can be corrected by hand
in the pantry; a correction is remembered with the barcode.

The guess is the longest ingredient that appears in the name as whole words,
from: the ingredients your recipes use, a list of common cupboard items, and
a few "same thing, different words" pairs.
"""

import json
import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
RECIPES_DIR = BASE_DIR / "recipes"
MAX_LABEL_LENGTH = 60

# Words on the packet -> what a recipe calls it. Checked before anything else.
SAME_THING = {
    "crushed red pepper": "red pepper flakes",
    "panko": "panko breadcrumbs",
    "bread crumbs": "breadcrumbs",
    "ground black pepper": "black pepper",
    "ground ginger": "ground ginger",
    "oregano leaves": "dried oregano",
    "thyme leaves": "dried thyme",
    "parsley": "dried parsley",
    "ground nutmeg": "nutmeg",
    "vanilla extract": "vanilla extract",
    "mac & cheese": "mac and cheese",
    "mashed potatoes": "instant mashed potatoes",
    "ready rice": "ready rice",
    "electrolyte drink mix": "electrolyte drink mix",
    "everything but the bagel": "everything bagel seasoning",
    "rub": "dry rub",
    "baked bar": "snack bars",
    "poppi": "soda",
    "garbanzo beans": "chickpeas",
    "corn starch": "cornstarch",
    "all purpose flour": "flour",
    "all-purpose flour": "flour",
    "granulated sugar": "sugar",
    "sea salt": "salt",
    "kosher salt": "salt",
}

# Words a recipe puts in front of an ingredient that do not make it a different
# food ("chopped walnuts"). Kept the same as LABEL_DESCRIBING_WORDS in index.html.
DESCRIBING_WORDS = frozenset("""
fresh dried ground chopped diced sliced minced shredded grated crushed whole raw frozen canned organic
large small medium unsalted salted cooked boneless skinless extra virgin light pure plain
""".split())

# Things commonly kept in a cupboard, fridge or freezer.
COMMON_INGREDIENTS = """
salt, black pepper, white pepper, garlic powder, onion powder, paprika, smoked paprika, chili powder, cumin,
cayenne pepper, cinnamon, nutmeg, ground ginger, turmeric, curry powder, italian seasoning, bay leaves,
dried oregano, dried thyme, dried basil, dried parsley, rosemary, red pepper flakes, taco seasoning,
blackened seasoning, greek seasoning, everything bagel seasoning, steak seasoning, cajun seasoning,
dry rub, vanilla extract, baking soda, baking powder, cornstarch, yeast, cocoa powder,
flour, sugar, brown sugar, powdered sugar, honey, maple syrup, molasses,
olive oil, vegetable oil, avocado oil, canola oil, coconut oil, sesame oil, cooking spray,
balsamic vinegar, apple cider vinegar, white vinegar, red wine vinegar, rice vinegar,
soy sauce, worcestershire sauce, hot sauce, fish sauce, oyster sauce, hoisin sauce, sriracha,
ketchup, mustard, dijon mustard, mayonnaise, barbecue sauce, salsa, ranch dressing,
tomato sauce, tomato paste, tomato soup, diced tomatoes, crushed tomatoes, canned tomatoes, pasta sauce, marinara sauce,
chicken broth, beef broth, vegetable broth, coconut milk, evaporated milk, condensed milk,
black beans, kidney beans, pinto beans, baked beans, refried beans, chickpeas, lentils, green beans, corn, peas,
rice, brown rice, jasmine rice, basmati rice, spanish rice, quinoa, couscous, oats, pasta, spaghetti, penne,
macaroni, egg noodles, ramen, mac and cheese, breadcrumbs, panko breadcrumbs, bread, tortillas, crackers, cereal,
peanut butter, almond butter, jam, jelly, nutella,
almonds, walnuts, pecans, cashews, peanuts, pistachios, sunflower seeds, chia seeds, sesame seeds,
raisins, dried mangoes, dried cranberries, dates,
tuna, canned chicken, canned salmon, sardines, spam,
milk, butter, eggs, cheese, cheddar cheese, mozzarella cheese, parmesan cheese, cream cheese, sour cream,
yogurt, greek yogurt, heavy cream, half and half,
chicken breast, chicken thighs, ground beef, ground turkey, bacon, sausage, ham, steak, salmon, shrimp,
broccoli, spinach, carrots, potatoes, sweet potatoes, onions, garlic, ginger, lemons, limes, bell peppers,
frozen vegetables, frozen fruit, frozen pizza, ice cream,
coffee, tea, protein powder, protein bar, granola, granola bar, snack bars, muffins, chips, popcorn, pretzels,
soda, sparkling water, juice, sports drink
"""


def singular(word: str) -> str:
    """A rough singular, so "pecan" and "pecans" count as the same word."""
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("oes") and len(word) > 4:
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def words_of(text: str) -> list:
    """The words of a name or ingredient, lower case, singular, punctuation dropped (& and - kept)."""
    return [singular(word) for word in re.split(r"[^a-z0-9&'-]+", str(text).lower()) if word]


def phrase_position(words: list, phrase: list) -> int:
    """Where `phrase` appears as consecutive whole words in `words`, or -1."""
    if not phrase or len(phrase) > len(words):
        return -1
    for start in range(len(words) - len(phrase) + 1):
        if words[start:start + len(phrase)] == phrase:
            return start
    return -1


def clean_label(raw) -> str:
    """A label as typed, tidied: lower case, single spaces, a sensible length."""
    return re.sub(r"\s+", " ", str(raw or "")).strip().lower()[:MAX_LABEL_LENGTH]


def label_covers(label: str, item: str) -> bool:
    """Does a product labelled `label` cover the recipe ingredient `item`?

    Yes when they are the same thing, give or take a plural and describing
    words in the recipe: "walnuts" covers "chopped walnuts", "olive oil"
    covers "extra virgin olive oil". No when the recipe names a different
    food: "paprika" does not cover "smoked paprika chicken", "rice" does not
    cover "rice vinegar", and "garlic" does not cover "garlic powder".
    """
    label_words, item_words = words_of(label), words_of(item)
    at = phrase_position(item_words, label_words)
    if at < 0:
        return False
    before, after = item_words[:at], item_words[at + len(label_words):]
    return not after and all(word in DESCRIBING_WORDS for word in before)


def recipe_ingredients(recipes_dir: Path = RECIPES_DIR) -> set:
    """Every ingredient name your saved recipes use."""
    found = set()
    for path in recipes_dir.glob("*.json"):
        try:
            recipe = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for ingredient in recipe.get("ingredients", []) if isinstance(recipe, dict) else []:
            name = clean_label(ingredient.get("item") if isinstance(ingredient, dict) else "")
            if name:
                found.add(name)
    return found


def vocabulary(recipes_dir: Path = RECIPES_DIR) -> set:
    """Every ingredient a product can be labelled as without typing."""
    common = {clean_label(entry) for entry in COMMON_INGREDIENTS.replace("\n", " ").split(",")}
    return {entry for entry in common | recipe_ingredients(recipes_dir) if entry}


def guess_label(product_name: str, known: set) -> str:
    """The plain ingredient this product most likely is, or "" when nothing fits."""
    name_words = words_of(product_name)
    same = [(words_of(packet), label) for packet, label in SAME_THING.items()]
    known_phrases = [(words_of(entry), entry) for entry in known]
    for candidates in (same, known_phrases):   # the "same thing" pairs win over the general list
        fits = [(len(phrase), label) for phrase, label in candidates if phrase_position(name_words, phrase) >= 0]
        if fits:
            # Longest wins: "garlic powder" over "garlic". Ties go to the shorter label, then alphabetical.
            return min(fits, key=lambda fit: (-fit[0], len(fit[1]), fit[1]))[1]
    return ""
