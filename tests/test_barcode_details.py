"""What a remembered barcode keeps when it is saved again with only part of its details (mealplanner.barcodes)."""
from mealplanner import barcodes
from mealplanner.nutrition import clean_nutrition

CODE = "052100038353"
FACTS = clean_nutrition({"calories": 5, "protein": 0, "carbs": 1, "fat": 0, "serving": "1/4 tsp"})


def _saved(tmp_path):
    path = tmp_path / "barcodes.json"
    barcodes.remember(CODE, {"name": "McCormick Crushed Red Pepper", "size": "1.5 oz", "ingredient": "red pepper flakes", "nutrition": FACTS}, path)
    return path


def test_logging_a_snack_by_barcode_keeps_its_label_and_size(tmp_path):
    path = _saved(tmp_path)
    # "Scan it, eat it" sends only the name and the nutrition typed from the label.
    typed = {**barcodes.clean_product("McCormick Crushed Red Pepper"), "nutrition": clean_nutrition({"calories": 6, "protein": 0, "carbs": 1, "fat": 0})}
    saved = barcodes.remember_details(CODE, typed, path)
    assert saved["ingredient"] == "red pepper flakes" and saved["size"] == "1.5 oz"
    assert saved["nutrition"]["calories"] == 6.0, "the new nutrition replaces the old"


def test_renaming_keeps_the_nutrition(tmp_path):
    path = _saved(tmp_path)
    saved = barcodes.remember_details(CODE, barcodes.clean_product("Red pepper flakes, McCormick", "1.5 oz", "red pepper flakes"), path)
    assert saved["name"] == "Red pepper flakes, McCormick" and saved["nutrition"] == FACTS


def test_a_label_emptied_on_purpose_is_removed_but_the_rest_stays(tmp_path):
    path = _saved(tmp_path)
    saved = barcodes.remember_details(CODE, barcodes.clean_product("McCormick Crushed Red Pepper", "1.5 oz", ""), path, cleared=["ingredient"])
    assert "ingredient" not in saved
    assert saved["size"] == "1.5 oz" and saved["nutrition"] == FACTS
    assert barcodes.lookup(CODE, path, fetch=None)["ingredient"] == "red pepper flakes", "with none on file the label is guessed from the name again"


def test_a_barcode_saved_for_the_first_time_is_just_saved(tmp_path):
    path = tmp_path / "barcodes.json"
    assert barcodes.remember_details("00000000", barcodes.clean_product("Mystery Jar"), path) == {"name": "Mystery Jar", "size": ""}
