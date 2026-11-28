"""Nutrition per serving (mealplanner.nutrition) and passing what was eaten to Gym Log (mealplanner.gymlog).
No test here touches the network."""
import json
import urllib.error

import pytest

from mealplanner import barcodes, gymlog
from mealplanner.nutrition import clean_nutrition, nutrition_from_open_food_facts

BEANS = {"calories": 160.0, "protein": 7.0, "carbs": 29.0, "fat": 1.0, "serving": "1/2 cup (130 g)"}


def _answer(nutriments, serving="1/2 cup (130 g)", name="Baked Beans"):
    return {"status": 1, "product": {"product_name": name, "brands": "Bush's", "quantity": "16 oz",
                                     "serving_size": serving, "nutriments": nutriments}}


PER_SERVING = {"energy-kcal_serving": 160, "proteins_serving": 7, "carbohydrates_serving": 29, "fat_serving": 1,
               "energy-kcal_100g": 123, "proteins_100g": 5.4, "carbohydrates_100g": 22.3, "fat_100g": 0.8}


def test_the_labels_own_serving_is_used_when_the_database_has_it():
    assert nutrition_from_open_food_facts(_answer(PER_SERVING)) == BEANS


def test_figures_per_100_g_are_the_fallback_and_say_so():
    only_100g = {key: value for key, value in PER_SERVING.items() if key.endswith("_100g")}
    assert nutrition_from_open_food_facts(_answer(only_100g)) == {
        "calories": 123.0, "protein": 5.4, "carbs": 22.3, "fat": 0.8, "serving": "100 g"}


@pytest.mark.parametrize("answer", [None, {"status": 0}, _answer({}), _answer({"energy-kcal_serving": 160}),
                                    _answer({**PER_SERVING, "proteins_serving": "lots", "proteins_100g": -3})])
def test_missing_or_nonsense_figures_mean_no_nutrition(answer):
    assert nutrition_from_open_food_facts(answer) is None


@pytest.mark.parametrize("bad", [None, [], {}, {"calories": 100, "protein": 5, "carbs": 5},
                                 {"calories": "x", "protein": 5, "carbs": 5, "fat": 1},
                                 {"calories": 999999, "protein": 5, "carbs": 5, "fat": 1},
                                 {"calories": float("nan"), "protein": 5, "carbs": 5, "fat": 1}])
def test_typed_nutrition_is_checked(bad):
    with pytest.raises(ValueError):
        clean_nutrition(bad)


def test_a_scan_keeps_the_nutrition_and_renaming_does_not_lose_it(tmp_path):
    path = tmp_path / "barcodes.json"
    assert barcodes.lookup("039400016113", path, lambda code: _answer(PER_SERVING))["nutrition"] == BEANS
    saved = barcodes.remember_details("039400016113", barcodes.clean_product("Beans, the good ones", "16 oz", "baked beans"), path)
    assert saved["nutrition"] == BEANS and saved["name"] == "Beans, the good ones"
    typed = {**barcodes.clean_product("Beans", "16 oz"), "nutrition": clean_nutrition({"calories": 150, "protein": 6, "carbs": 28, "fat": 1})}
    assert barcodes.remember_details("039400016113", typed, path)["nutrition"]["calories"] == 150.0


def test_a_product_remembered_before_nutrition_was_kept_is_looked_up_once_more(tmp_path):
    path = tmp_path / "barcodes.json"
    barcodes.remember("039400016113", {"name": "Bush's Best Original Baked Beans", "size": "468g", "ingredient": "baked beans"}, path)
    asked = []

    def fetch(code):
        asked.append(code)
        return _answer(PER_SERVING)

    first = barcodes.nutrition_for("039400016113", path, fetch)
    assert first == {"code": "039400016113", "name": "Bush's Best Original Baked Beans", "nutrition": BEANS}
    assert json.loads(path.read_text(encoding="utf-8"))["039400016113"]["ingredient"] == "baked beans", "the label is kept"
    assert barcodes.nutrition_for("039400016113", path, fetch)["nutrition"] == BEANS
    assert asked == ["039400016113"], "the second time did not go outside"


def test_no_nutrition_anywhere_is_none_not_an_error(tmp_path):
    path = tmp_path / "barcodes.json"
    barcodes.remember("011110010551", {"name": "Kroger Ground Nutmeg", "size": ""}, path)
    assert barcodes.nutrition_for("011110010551", path, lambda code: _answer({}))["nutrition"] is None
    assert barcodes.nutrition_for("096619632589", path, lambda code: None) == {"code": "096619632589", "name": "", "nutrition": None}


# ---- Passing it on to Gym Log ----------------------------------------------------

ATE = {"day": "2026-11-15", "name": "  Bush's   Baked Beans ", "servings": "1.5", "protein": 7, "carbs": 29, "fat": 1, "calories": 160}


def test_what_was_eaten_is_tidied():
    assert gymlog.clean_entry(ATE) == {"day": "2026-11-15", "name": "Bush's Baked Beans", "servings": 1.5,
                                       "protein": 7.0, "carbs": 29.0, "fat": 1.0, "calories": 160.0}
    assert gymlog.clean_entry({key: value for key, value in ATE.items() if key != "servings"})["servings"] == 1.0


@pytest.mark.parametrize("change", [{"day": "yesterday"}, {"name": "  "}, {"servings": 0}, {"servings": 500},
                                    {"protein": "lots"}, {"fat": -1}, {"calories": None}])
def test_nonsense_is_refused_before_anything_is_sent(change):
    with pytest.raises(ValueError):
        gymlog.clean_entry({**ATE, **change})
    with pytest.raises(ValueError):
        gymlog.clean_entry(None)


def test_the_link_file_is_read_and_a_missing_or_broken_one_means_not_linked(tmp_path):
    path = tmp_path / "gym_log_link.json"
    assert gymlog.load_link(path) is None
    for broken in ("{not json", "[]", '{"url": "ftp://x", "key": "k"}', '{"url": "http://nas:3005"}'):
        path.write_text(broken, encoding="utf-8")
        assert gymlog.load_link(path) is None
    path.write_text('{"url": "http://nas:3005/", "key": "abc"}', encoding="utf-8")
    assert gymlog.load_link(path) == {"url": "http://nas:3005", "key": "abc"}


def test_food_is_posted_to_gym_log_with_the_key():
    sent = []
    entry = gymlog.clean_entry(ATE)
    gymlog.send_food(entry, {"url": "http://nas:3005", "key": "abc"}, post=lambda url, key, body: sent.append((url, key, body)))
    assert sent == [("http://nas:3005/api/food", "abc", entry)]


def _raises(error):
    def post(url, key, body):
        raise error
    return post


@pytest.mark.parametrize("error, words", [
    (urllib.error.HTTPError("u", 401, "no", None, None), "did not accept the link key"),
    (urllib.error.HTTPError("u", 400, "bad", None, None), "refused the food"),
    (urllib.error.URLError("down"), "could not be reached"),
    (TimeoutError(), "could not be reached"),
])
def test_each_way_it_can_fail_is_explained(error, words):
    with pytest.raises(gymlog.GymLogError, match=words):
        gymlog.send_food(gymlog.clean_entry(ATE), {"url": "http://nas:3005", "key": "abc"}, post=_raises(error))
    with pytest.raises(gymlog.GymLogError, match="not linked"):
        gymlog.send_food(gymlog.clean_entry(ATE), None)


# ---- Reading the targets back from Gym Log ---------------------------------------

LINK = {"url": "http://nas:3005", "key": "abc"}
GYM_DAY = {"day": "2026-11-28", "targets": {"calories": 2300, "protein": 200, "carbs": 210, "fat": 70},
           "totals": {"calories": 850, "protein": 62.5, "carbs": 80, "fat": 30}}


def test_targets_and_what_was_eaten_come_back_from_gym_log():
    asked = []
    found = gymlog.fetch_day("2026-11-28", LINK, get=lambda url, key: asked.append((url, key)) or GYM_DAY)
    assert asked == [("http://nas:3005/api/linked/day?day=2026-11-28", "abc")]
    assert found == {"day": "2026-11-28", "targets": {"calories": 2300.0, "protein": 200.0, "carbs": 210.0, "fat": 70.0},
                     "eaten": {"calories": 850.0, "protein": 62.5, "carbs": 80.0, "fat": 30.0}}


def _get_raises(error):
    def get(url, key):
        raise error
    return get


@pytest.mark.parametrize("error, words", [
    (urllib.error.HTTPError("u", 401, "no", None, None), "did not accept the link key"),
    (urllib.error.HTTPError("u", 404, "no", None, None), "needs updating"),
    (urllib.error.URLError("down"), "could not be reached"),
])
def test_each_way_reading_can_fail_is_explained(error, words):
    with pytest.raises(gymlog.GymLogError, match=words):
        gymlog.fetch_day("2026-11-28", LINK, get=_get_raises(error))


def test_reading_refuses_a_bad_day_no_link_and_a_nonsense_answer():
    with pytest.raises(gymlog.GymLogError, match="day must look like"):
        gymlog.fetch_day("today&x=1", LINK, get=lambda url, key: GYM_DAY)
    with pytest.raises(gymlog.GymLogError, match="not linked"):
        gymlog.fetch_day("2026-11-28", None)
    for nonsense in ([], {"targets": {"calories": "lots"}}, {"targets": GYM_DAY["targets"]}):
        with pytest.raises(gymlog.GymLogError, match="unexpected"):
            gymlog.fetch_day("2026-11-28", LINK, get=lambda url, key: nonsense)
