"""Recipe, plan, and usage-history storage.

All file I/O is UTF-8 explicitly (Windows defaults to cp1252 otherwise).
Directory arguments default to the project layout but are injectable for
tests.
"""

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

from .files import WRITE_LOCK, read_json, write_json_atomic
from .text import slugify

BASE_DIR = Path(__file__).resolve().parent.parent
RECIPES_DIR = BASE_DIR / "recipes"
PLANS_DIR = BASE_DIR / "plans"
HISTORY_FILE = BASE_DIR / "usage_history.json"
DELETED_RECIPES_FILE = BASE_DIR / "deleted_recipes.json"

MAX_RECIPE_CHARS = 400_000   # a recipe with long steps is a few thousand; guards against a runaway request

RECIPES_DIR.mkdir(exist_ok=True)
PLANS_DIR.mkdir(exist_ok=True)


def _recipe_path(name: str, recipes_dir: Path) -> Path:
    return recipes_dir / f"{slugify(name)}.json"


def load_recipe(name: str, recipes_dir: Path = RECIPES_DIR) -> dict | None:
    """Load a single recipe by name (or slug)."""
    filepath = _recipe_path(name, recipes_dir)
    if filepath.exists():
        with open(filepath, encoding="utf-8") as f:
            return json.load(f)
    return None


def save_recipe(recipe: dict, recipes_dir: Path = RECIPES_DIR) -> Path:
    """Save a recipe to disk; returns the file path."""
    filepath = _recipe_path(recipe["name"], recipes_dir)
    write_json_atomic(filepath, recipe)
    return filepath


def page_slug(name: str) -> str:
    """The key the page files a recipe under (its own slugify in index.html).

    It differs from the file name for names with punctuation ("Mac & Cheese"),
    so recipes handed to the page are keyed this way to match what it holds.
    """
    return re.sub(r"\s+", "-", str(name).lower().strip()).replace("'", "").replace('"', "")


def clean_recipe(recipe) -> dict:
    """Check a recipe sent by the page. Raises ValueError when it cannot be kept."""
    if not isinstance(recipe, dict):
        raise ValueError("A recipe must be an object")
    name = recipe.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A recipe needs a name")
    if len(name) > 200:
        raise ValueError("The recipe name is too long")
    if not isinstance(recipe.get("ingredients", []), list) or not isinstance(recipe.get("steps", []), list):
        raise ValueError("'ingredients' and 'steps' must be lists")
    if len(json.dumps(recipe, ensure_ascii=False)) > MAX_RECIPE_CHARS:
        raise ValueError("The recipe is too large to save")
    return recipe


def recipes_for_page(recipes_dir: Path = RECIPES_DIR) -> dict:
    """Every saved recipe, keyed the way the page keys them. Skips unreadable files."""
    recipes = {}
    for recipe in list_recipes(recipes_dir=recipes_dir):
        if isinstance(recipe, dict) and recipe.get("name"):
            recipes[page_slug(recipe["name"])] = recipe
    return recipes


def deleted_recipe_names(deleted_file: Path = DELETED_RECIPES_FILE) -> list:
    """Names of recipes deleted on some device, so the others drop them too."""
    names = read_json(deleted_file, [])
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def keep_recipe(recipe: dict, recipes_dir: Path = RECIPES_DIR,
                deleted_file: Path = DELETED_RECIPES_FILE) -> Path:
    """Save a recipe from the page; saving one again undoes an earlier delete."""
    with WRITE_LOCK:
        filepath = save_recipe(clean_recipe(recipe), recipes_dir)
        key = slugify(recipe["name"])
        remaining = [name for name in deleted_recipe_names(deleted_file) if slugify(name) != key]
        if deleted_file.exists() or remaining:
            write_json_atomic(deleted_file, remaining)
    return filepath


def remove_recipe(name: str, recipes_dir: Path = RECIPES_DIR,
                  deleted_file: Path = DELETED_RECIPES_FILE) -> bool:
    """Delete a recipe for the whole household; returns True if a file was removed."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Which recipe? A name is needed")
    with WRITE_LOCK:
        existed = delete_recipe(name, recipes_dir)
        key = slugify(name)
        names = [other for other in deleted_recipe_names(deleted_file) if slugify(other) != key]
        write_json_atomic(deleted_file, (names + [name.strip()])[-500:])
    return existed


def delete_recipe(name: str, recipes_dir: Path = RECIPES_DIR) -> bool:
    """Delete a recipe by name; returns True if it existed."""
    filepath = _recipe_path(name, recipes_dir)
    if filepath.exists():
        filepath.unlink()
        return True
    return False


def list_recipes(tag_filter: str = None, recipes_dir: Path = RECIPES_DIR) -> list[dict]:
    """List all recipes, optionally filtered by tag. Skips corrupt files."""
    recipes = []
    for f in sorted(recipes_dir.glob("*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                recipe = json.load(fh)
        except (json.JSONDecodeError, OSError):
            continue
        if tag_filter is None or tag_filter.lower() in [
            t.lower() for t in recipe.get("tags", [])
        ]:
            recipes.append(recipe)
    return recipes


def load_latest_plan(plans_dir: Path = PLANS_DIR) -> dict | None:
    """Load the most recent plan file."""
    plans = sorted(plans_dir.glob("plan_*.json"), reverse=True)
    if plans:
        with open(plans[0], encoding="utf-8") as f:
            return json.load(f)
    return None


def load_usage_history(history_file: Path = HISTORY_FILE) -> dict:
    if history_file.exists():
        try:
            with open(history_file, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_usage_history(history: dict, history_file: Path = HISTORY_FILE):
    write_json_atomic(history_file, history)


def record_usage(recipe_names: list[str], date: str = None,
                 history_file: Path = HISTORY_FILE):
    """Record that recipes were used on a date; prunes entries > 90 days old.

    (The old version kept the last 90 *entries* despite saying "days".)
    """
    history = load_usage_history(history_file)
    date = date or datetime.now().strftime("%Y-%m-%d")
    cutoff = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")

    for name in recipe_names:
        slug = slugify(name)
        dates = set(history.get(slug, []))
        dates.add(date)
        history[slug] = sorted(d for d in dates if d >= cutoff)

    save_usage_history(history, history_file)
