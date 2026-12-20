"""What the whole household shares and must not lose: the plan, the recipes, the pantry
(mealplanner.planstate, mealplanner.storage, mealplanner.pantry, mealplanner.files)."""
import json
from datetime import date

import pytest

from mealplanner import files, pantry, planstate, storage


# ─── Safe writes ──────────────────────────────────────────────────────────────

def test_a_write_replaces_the_file_whole_and_leaves_no_partial_behind(tmp_path):
    target = tmp_path / "data.json"
    files.write_json_atomic(target, {"a": 1})
    files.write_json_atomic(target, {"a": 2})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}
    assert [entry.name for entry in tmp_path.iterdir()] == ["data.json"]


def test_an_unreadable_file_reads_as_the_default_instead_of_raising(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{ not json", encoding="utf-8")
    assert files.read_json(broken, {"safe": True}) == {"safe": True}
    assert files.read_json(tmp_path / "missing.json", []) == []


# ─── The working plan ─────────────────────────────────────────────────────────

def test_changes_are_applied_and_survive_a_reload(tmp_path):
    path = tmp_path / "plan_state.json"
    planstate.apply_changes({"2026-12-14-dinner": "Chili", "2026-12-15-lunch": "Soup"}, path, date(2026, 12, 14))
    state = planstate.apply_changes({"2026-12-15-lunch": None}, path, date(2026, 12, 14))
    assert state["plan"] == {"2026-12-14-dinner": "Chili"}
    assert planstate.load_state(path)["plan"] == {"2026-12-14-dinner": "Chili"}
    assert state["updated"]


def test_a_plan_that_was_never_saved_is_empty_and_says_so(tmp_path):
    assert planstate.load_state(tmp_path / "none.json") == {"plan": {}, "updated": None}


@pytest.mark.parametrize("bad", [
    {"dinner": "Chili"},                       # no date
    {"2026-13-40-dinner": "Chili"},            # not a real date
    {"2026-12-14-snack": "Chips"},             # not a meal slot
    {"2026-12-14-dinner": 5},                  # not a name
    {"2026-12-14-dinner": "x" * 201},          # absurd name
    ["2026-12-14-dinner"],                     # not an object
])
def test_changes_that_are_not_meal_slots_are_refused(bad):
    with pytest.raises(ValueError):
        planstate.clean_changes(bad)


def test_an_empty_name_clears_the_slot():
    assert planstate.clean_changes({"2026-12-14-dinner": ""}) == {"2026-12-14-dinner": None}


def test_very_old_slots_are_dropped_when_the_plan_is_saved(tmp_path):
    path = tmp_path / "plan_state.json"
    state = planstate.apply_changes({"2024-01-01-dinner": "Old", "2026-12-14-dinner": "New"}, path, date(2026, 12, 14))
    assert state["plan"] == {"2026-12-14-dinner": "New"}


# ─── Dates of a published plan ────────────────────────────────────────────────

def test_published_days_carry_their_real_dates_even_with_a_day_skipped():
    slots = {"2026-12-14-dinner": "Chili", "2026-12-16-lunch": "Soup (leftover)", "2026-12-07-dinner": "Last week"}
    days = planstate.days_from_slots(slots, first_day="2026-12-14")
    assert [(day["date"], day["day"]) for day in days] == [("2026-12-14", "Monday"), ("2026-12-16", "Wednesday")]
    assert days[0]["meals"]["dinner"] == {"name": "Chili", "servings": 4}
    assert days[1]["meals"]["lunch"] == {"name": "Soup (leftover)", "servings": 1, "is_leftover": True}


def test_dated_days_use_the_date_on_the_day_not_its_position():
    plan = {"created": "2026-12-16T10:00:00", "days": [
        {"day": "Monday", "date": "2026-12-14", "meals": {}},
        {"day": "Wednesday", "date": "2026-12-16", "meals": {}},
    ]}
    assert [when for when, _day in planstate.dated_days(plan)] == [date(2026, 12, 14), date(2026, 12, 16)]


def test_an_older_plan_without_dates_starts_on_the_monday_after_it_was_made():
    plan = {"created": "2026-11-08T16:55:52", "days": [{"day": "Monday", "meals": {}}, {"day": "Tuesday", "meals": {}}]}  # a Sunday
    assert [when for when, _day in planstate.dated_days(plan)] == [date(2026, 11, 9), date(2026, 11, 10)]
    made_on_a_monday = {"created": "2026-11-09T08:00:00", "days": [{"day": "Monday", "meals": {}}]}
    assert planstate.dated_days(made_on_a_monday)[0][0] == date(2026, 11, 9)


def test_shopping_covers_only_the_published_week_however_much_the_plan_holds():
    days = planstate.days_from_slots({
        "2026-12-14-dinner": "This week",
        "2026-12-20-dinner": "Still this week",
        "2026-12-21-dinner": "Next week",
        "2026-12-28-dinner": "The week after",
    })
    plan = {"created": "2026-12-16T10:00:00", "week_start": "2026-12-14", "days": days}
    assert planstate.week_of(plan) == (date(2026, 12, 14), date(2026, 12, 20))
    names = [meal["name"] for day in planstate.week_plan(plan)["days"] for meal in day["meals"].values()]
    assert names == ["This week", "Still this week"]


# ─── Recipes ──────────────────────────────────────────────────────────────────

RECIPE = {"name": "Mac & Cheese", "servings": 4, "ingredients": [{"item": "pasta", "qty": 1, "unit": "lb"}], "steps": ["Boil."]}


def test_a_recipe_from_the_page_is_saved_and_handed_back_under_the_pages_own_key(tmp_path):
    saved = storage.keep_recipe(dict(RECIPE), tmp_path, tmp_path / "deleted.json")
    assert saved.name == "mac-cheese.json"                       # a safe file name
    assert storage.recipes_for_page(tmp_path) == {"mac-&-cheese": RECIPE}   # the key index.html uses
    assert storage.load_recipe("Mac & Cheese", tmp_path) == RECIPE          # found by name for the grocery list


def test_a_recipe_name_cannot_reach_outside_the_recipes_folder(tmp_path):
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    saved = storage.keep_recipe({"name": "../../etc/passwd", "ingredients": [], "steps": []}, recipes, tmp_path / "deleted.json")
    assert saved.parent == recipes


@pytest.mark.parametrize("bad", [None, [], {}, {"name": ""}, {"name": "x" * 201}, {"name": "Soup", "ingredients": "water"},
                                 {"name": "Soup", "notes": "x" * 500_000}])
def test_things_that_are_not_recipes_are_refused(tmp_path, bad):
    with pytest.raises(ValueError):
        storage.keep_recipe(bad, tmp_path, tmp_path / "deleted.json")
    assert list(tmp_path.glob("*.json")) == []


def test_a_deleted_recipe_is_remembered_so_other_devices_drop_it_and_saving_it_again_brings_it_back(tmp_path):
    deleted = tmp_path / "deleted.json"
    recipes = tmp_path / "recipes"
    recipes.mkdir()
    storage.keep_recipe(dict(RECIPE), recipes, deleted)
    assert storage.remove_recipe("Mac & Cheese", recipes, deleted) is True
    assert storage.recipes_for_page(recipes) == {}
    assert storage.deleted_recipe_names(deleted) == ["Mac & Cheese"]
    storage.keep_recipe(dict(RECIPE), recipes, deleted)
    assert storage.deleted_recipe_names(deleted) == []
    assert "mac-&-cheese" in storage.recipes_for_page(recipes)


# ─── Pantry: one device must not wipe another's changes ───────────────────────

def test_a_pantry_built_on_the_current_copy_is_saved(tmp_path):
    path = tmp_path / "pantry_snapshot.json"
    first = pantry.clean_snapshot({"manual": {"rice": {"qty": 1, "unit": "cup"}}, "kroger": []})
    pantry.save_if_current(first, None, path)
    second = pantry.clean_snapshot({"manual": {}, "kroger": [{"name": "Beans", "qty": 2}]})
    second["updated"] = "2099-01-01T00:00:00"      # a later stamp than the first, whatever the clock says
    pantry.save_if_current(second, first["updated"], path)
    assert pantry.load_snapshot(path)["kroger"] == [{"name": "Beans", "qty": 2}]


def test_a_pantry_built_on_an_old_copy_is_refused_and_the_current_one_handed_back(tmp_path):
    path = tmp_path / "pantry_snapshot.json"
    desktop = {"manual": {"rice": {"qty": 1, "unit": "cup"}}, "kroger": [], "updated": "2026-12-19T10:00:00"}
    pantry.save_snapshot(desktop, path)
    from_an_old_phone = pantry.clean_snapshot({"manual": {}, "kroger": []})
    with pytest.raises(pantry.StalePantry) as refused:
        pantry.save_if_current(from_an_old_phone, "2026-12-01T08:00:00", path)
    assert refused.value.current["manual"] == desktop["manual"]
    assert pantry.load_snapshot(path)["manual"] == desktop["manual"]      # nothing was overwritten
