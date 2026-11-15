"""Taking what is in the cabinet off the grocery list (mealplanner.pantry)."""
import pytest

from mealplanner import pantry


def _snapshot(manual=None, kroger=None):
    return {"manual": manual or {}, "kroger": kroger or [], "updated": "2026-11-15T12:00:00"}


def test_an_item_fully_at_home_is_left_off_the_list():
    grocery = {"olive oil": {"tbsp": 3}, "chicken breast": {"lb": 2}}
    needed, covered = pantry.subtract_pantry(grocery, _snapshot({"olive oil": {"qty": 10, "unit": "tbsp"}}))
    assert needed == {"chicken breast": {"lb": 2}}
    assert covered == ["olive oil"]


def test_a_partly_covered_item_is_reduced_not_removed():
    needed, covered = pantry.subtract_pantry({"rice": {"cup": 4}}, _snapshot({"rice": {"qty": 1.5, "unit": "cups"}}))
    assert needed == {"rice": {"cup": 2.5}}
    assert covered == []


def test_a_pantry_name_covers_a_longer_grocery_name_on_whole_words_only():
    snapshot = _snapshot({"olive oil": {"qty": 5, "unit": ""}})
    assert pantry.subtract_pantry({"extra virgin olive oil": {"": 1}}, snapshot)[1] == ["extra virgin olive oil"]
    # "oil" inside "foil" is not a whole word, so foil is still bought.
    assert pantry.subtract_pantry({"aluminum foil": {"": 1}}, _snapshot({"oil": {"qty": 5, "unit": ""}}))[1] == []


def test_a_kroger_product_covers_its_ingredient_but_not_a_different_food():
    products = [{"name": "Kroger Pure Honey, 12 oz", "qty": 1, "size": "12 oz"},
                {"name": "Honey Chicken Frozen Meal", "qty": 2, "size": "10 oz"}]
    assert pantry.product_matches(products[0]["name"], "honey")
    assert not pantry.product_matches(products[1]["name"], "honey")
    needed, covered = pantry.subtract_pantry({"honey": {"": 1}}, _snapshot(kroger=products))
    assert covered == ["honey"] and needed == {}


def test_an_item_needed_in_two_units_stays_on_the_list_for_the_unit_not_at_home():
    grocery = {"butter": {"tbsp": 4, "cup": 1}}
    needed, covered = pantry.subtract_pantry(grocery, _snapshot({"butter": {"qty": 8, "unit": "tbsp"}}))
    assert needed == {"butter": {"cup": 1}}
    assert covered == []


def test_an_empty_or_used_up_pantry_changes_nothing():
    grocery = {"milk": {"cup": 2}}
    assert pantry.subtract_pantry(grocery, _snapshot()) == (grocery, [])
    assert pantry.subtract_pantry(grocery, _snapshot({"milk": {"qty": 0, "unit": "cup"}})) == (grocery, [])


def test_the_original_list_is_not_changed():
    grocery = {"rice": {"cup": 4}}
    pantry.subtract_pantry(grocery, _snapshot({"rice": {"qty": 1, "unit": "cup"}}))
    assert grocery == {"rice": {"cup": 4}}


def test_snapshot_is_saved_and_read_back(tmp_path):
    path = tmp_path / "pantry_snapshot.json"
    assert pantry.load_snapshot(path) == pantry.empty_snapshot()
    saved = pantry.clean_snapshot({"manual": {"salt": {"qty": 1, "unit": ""}}, "kroger": [], "ignored": "x"})
    pantry.save_snapshot(saved, path)
    loaded = pantry.load_snapshot(path)
    assert loaded["manual"] == {"salt": {"qty": 1, "unit": ""}}
    assert "ignored" not in loaded and loaded["updated"]


def test_a_damaged_snapshot_file_reads_as_empty(tmp_path):
    path = tmp_path / "pantry_snapshot.json"
    path.write_text("{not json", encoding="utf-8")
    assert pantry.load_snapshot(path) == pantry.empty_snapshot()


@pytest.mark.parametrize("bad", [[], "pantry", {"manual": []}, {"manual": {}, "kroger": {}},
                                 {"manual": {"salt": 3}}, {"kroger": ["honey"]}])
def test_a_snapshot_of_the_wrong_shape_is_refused(bad):
    with pytest.raises(ValueError):
        pantry.clean_snapshot(bad)
