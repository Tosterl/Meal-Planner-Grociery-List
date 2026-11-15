"""Barcode to product name (mealplanner.barcodes). No test here touches the network."""
import pytest

from mealplanner import barcodes


def _found(name="Rolled Oats", brands="Quaker", quantity="42 oz"):
    return {"status": 1, "product": {"product_name": name, "brands": brands, "quantity": quantity}}


@pytest.mark.parametrize("raw, cleaned", [
    ("030000010204", "030000010204"), (" 0 30000 01020 4 ", "030000010204"),
    ("0030000010204", "0030000010204"), ("96385074", "96385074"), ("030000-010204", "030000010204"),
])
def test_barcodes_are_tidied_to_digits(raw, cleaned):
    assert barcodes.clean_code(raw) == cleaned


@pytest.mark.parametrize("bad", ["", None, "12345", "abcdefghijkl", "03000001020", "123456789012345", "<script>", "0300000102o4"])
def test_things_that_are_not_barcodes_are_refused(bad):
    with pytest.raises(ValueError):
        barcodes.clean_code(bad)


def test_brand_is_put_in_front_of_the_name_once():
    assert barcodes.product_from_open_food_facts(_found()) == {"name": "Quaker Rolled Oats", "size": "42 oz"}
    already = barcodes.product_from_open_food_facts(_found(name="Quaker Rolled Oats"))
    assert already["name"] == "Quaker Rolled Oats"
    assert barcodes.product_from_open_food_facts(_found(brands="Quaker, PepsiCo"))["name"] == "Quaker Rolled Oats"


@pytest.mark.parametrize("answer", [None, {}, {"status": 0}, {"status": 1, "product": {}}, {"status": 1, "product": {"product_name": "  "}}, "oops"])
def test_an_answer_with_no_usable_product_is_none(answer):
    assert barcodes.product_from_open_food_facts(answer) is None


@pytest.mark.parametrize("raw, tidied", [
    ("IDAHOAN Buttery Homestyle Mashed Potatoes", "Idahoan Buttery Homestyle Mashed Potatoes"),
    ("4C PANKO PLAIN", "4C Panko Plain"),
    ("blueberry muffin", "Blueberry muffin"),
    ("Liquid I.V. Electrolyte drink mix", "Liquid I.V. Electrolyte drink mix"),
    ("Sweet Baby Ray's BBQ SAUCE", "Sweet Baby Ray's BBQ Sauce"),
])
def test_shouted_names_from_the_database_are_calmed_down(raw, tidied):
    assert barcodes.tidy_capitals(raw) == tidied
    assert barcodes.product_from_open_food_facts(_found(name=raw, brands=""))["name"] == tidied


def test_a_found_product_is_remembered_so_it_is_only_fetched_once(tmp_path):
    path = tmp_path / "barcodes.json"
    asked = []

    def fetch(code):
        asked.append(code)
        return _found()

    first = barcodes.lookup("030000010204", path, fetch)
    label = first.pop("ingredient")   # the guessed "what it is"; which oats depends on the saved recipes
    assert label.endswith("oats")
    assert first == {"code": "030000010204", "found": True, "source": "openfoodfacts", "name": "Quaker Rolled Oats", "size": "42 oz"}
    second = barcodes.lookup("030000010204", path, fetch)
    assert second["source"] == "remembered" and second["name"] == "Quaker Rolled Oats"
    assert asked == ["030000010204"], "the second scan did not go outside"


def test_twelve_and_thirteen_digit_forms_of_one_product_match(tmp_path):
    path = tmp_path / "barcodes.json"
    barcodes.remember("030000010204", {"name": "Oats", "size": ""}, path)
    assert barcodes.lookup("0030000010204", path, lambda code: None)["name"] == "Oats"

    asked = []

    def only_knows_13(code):
        asked.append(code)
        return _found() if len(code) == 13 else {"status": 0}

    assert barcodes.lookup("041000000010", tmp_path / "other.json", only_knows_13)["found"] is True
    assert asked == ["041000000010", "0041000000010"]


def test_unknown_and_offline_are_told_apart(tmp_path):
    path = tmp_path / "barcodes.json"
    assert barcodes.lookup("030000010204", path, lambda code: {"status": 0}) == {"code": "030000010204", "found": False, "reason": "unknown"}
    assert barcodes.lookup("030000010204", path, lambda code: None) == {"code": "030000010204", "found": False, "reason": "offline"}
    assert not path.exists(), "nothing is remembered for a product that was not found"


def test_a_name_typed_by_hand_is_tidied_and_wins_next_time(tmp_path):
    path = tmp_path / "barcodes.json"
    barcodes.remember("96385074", barcodes.clean_product("  Store   brand  beans ", " 15 oz "), path)
    assert barcodes.lookup("96385074", path, lambda code: _found()) == {
        "code": "96385074", "found": True, "source": "remembered", "name": "Store brand beans", "size": "15 oz", "ingredient": ""}
    with pytest.raises(ValueError):
        barcodes.clean_product("   ")


def test_a_damaged_memory_file_is_treated_as_empty(tmp_path):
    path = tmp_path / "barcodes.json"
    path.write_text("{broken", encoding="utf-8")
    assert barcodes.load_known(path) == {}
    assert barcodes.lookup("030000010204", path, lambda code: _found())["found"] is True
