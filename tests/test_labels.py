"""What a product is in plain cooking words (mealplanner.labels), and matching the grocery list on it."""
import json

import pytest

from mealplanner import barcodes, labels, pantry

KNOWN = labels.vocabulary()


@pytest.mark.parametrize("product, label", [
    ("Stonemill Pure Ground Black Pepper", "black pepper"),
    ("Simply Organic Garlic Powder", "garlic powder"),          # the longer phrase beats plain "garlic"
    ("McCormick Crushed Red Pepper", "red pepper flakes"),      # same thing, different words
    ("4C Panko Plain", "panko breadcrumbs"),
    ("Kroger Pecan", "pecans"),                                 # singular on the packet
    ("Simple truth Walnuts Pieces", "walnuts"),
    ("Kirkland Signature Vegetable Oil", "vegetable oil"),
    ("Trader Joe's Everything but the Bagel Sesame Seasoning Blend", "everything bagel seasoning"),
    ("Campbell's Tomato Soup", "tomato soup"),                  # not "tomato sauce" or plain tomatoes
    ("Zzyzx Mystery Thing", ""),
])
def test_the_label_is_guessed_from_the_product_name(product, label):
    assert labels.guess_label(product, KNOWN) == label


def test_ingredients_from_saved_recipes_can_be_guessed(tmp_path):
    (tmp_path / "soup.json").write_text(json.dumps({"ingredients": [{"qty": 1, "unit": "", "item": "Gochujang Paste"}]}), encoding="utf-8")
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    assert labels.guess_label("Mother-in-Law's Gochujang Paste", labels.vocabulary(tmp_path)) == "gochujang paste"


@pytest.mark.parametrize("label, item, covered", [
    ("garlic powder", "garlic powder", True),
    ("pecans", "pecan", True),
    ("walnuts", "chopped walnuts", True),
    ("olive oil", "extra virgin olive oil", True),
    ("black pepper", "fresh ground black pepper", True),
    ("garlic", "garlic powder", False),          # a different thing
    ("rice", "rice vinegar", False),
    ("paprika", "smoked paprika", False),        # "smoked" is not just a describing word
    ("dry rub", "taco seasoning", False),
    ("oil", "aluminum foil", False),             # whole words only
])
def test_a_label_covers_the_same_ingredient_but_not_a_different_food(label, item, covered):
    assert labels.label_covers(label, item) is covered


def test_a_labelled_product_is_matched_on_its_label_whatever_the_brand():
    snapshot = {"manual": {}, "updated": "x", "kroger": [
        {"name": "McCormick Crushed Red Pepper", "ingredient": "red pepper flakes", "qty": 1, "size": ""},
        {"name": "Stonemill Paprika", "ingredient": "paprika", "qty": 1, "size": ""},
    ]}
    grocery = {"red pepper flakes": {"": 1}, "paprika": {"": 1}, "crushed red pepper sauce": {"": 1}}
    needed, covered = pantry.subtract_pantry(grocery, snapshot)
    assert covered == ["red pepper flakes", "paprika"]
    assert list(needed) == ["crushed red pepper sauce"]


def test_a_lookup_comes_with_a_label_and_a_typed_one_wins(tmp_path):
    known_file = tmp_path / "barcodes.json"
    found = {"status": 1, "product": {"product_name": "Garlic Powder", "brands": "Stonemill", "quantity": "3.12 oz"}}
    assert barcodes.lookup("4099100035629", known_file, fetch=lambda code: found)["ingredient"] == "garlic powder"
    barcodes.remember("4099100035629", barcodes.clean_product("Stonemill Garlic Powder", "3.12 oz", "  Granulated  GARLIC "), known_file)
    assert barcodes.lookup("4099100035629", known_file, fetch=None)["ingredient"] == "granulated garlic"
    # A product saved without a label keeps none on file, so its guess improves as recipes are added.
    assert "ingredient" not in barcodes.clean_product("Thing", "", "")
