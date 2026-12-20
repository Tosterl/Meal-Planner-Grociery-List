"""The household's meal plan, kept on the server, and the dates of a published plan.

Two things live here:

1. The working plan the page edits: {"2026-12-14-dinner": "Chicken Stir Fry"}.
   It used to exist only in one browser's storage. The page now sends every
   change here, so the plan survives a cleared browser, is covered by the
   backups, and is the same on every device.

2. Dates for published plans. A published plan used to keep only weekday
   names, and each reader (calendar, grocery list, audit) guessed the week in
   its own way. Each day now carries its real date; the guessing remains only
   for plans written before that.
"""

import re
from datetime import date, datetime, timedelta
from pathlib import Path

from .files import WRITE_LOCK, read_json, write_json_atomic

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = BASE_DIR / "plan_state.json"

MEALS = ("breakfast", "lunch", "dinner")
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MAX_NAME = 200       # longest recipe name kept in a slot
MAX_CHANGES = 2000   # far more slots than a year of meals; guards against a runaway request
KEEP_PAST_DAYS = 400 # older slots are dropped when the plan is saved

_SLOT = re.compile(r"^(\d{4}-\d{2}-\d{2})-(%s)$" % "|".join(MEALS))


def slot_parts(key):
    """('2026-12-14', 'dinner') for a plan key, or None when it is not one."""
    match = _SLOT.match(key) if isinstance(key, str) else None
    if not match:
        return None
    try:
        date.fromisoformat(match.group(1))
    except ValueError:
        return None
    return match.group(1), match.group(2)


def empty_state() -> dict:
    return {"plan": {}, "updated": None}


def load_state(path: Path = STATE_FILE) -> dict:
    data = read_json(path, None)
    if not isinstance(data, dict) or not isinstance(data.get("plan"), dict):
        return empty_state()
    return {"plan": data["plan"], "updated": data.get("updated")}


def clean_changes(changes) -> dict:
    """Check the slots a page wants to change. A value of None or "" clears the slot.

    Raises ValueError when the request is not shaped like plan changes.
    """
    if not isinstance(changes, dict):
        raise ValueError("'changes' must be an object of slot: recipe name")
    if len(changes) > MAX_CHANGES:
        raise ValueError("Too many changes in one request")
    cleaned = {}
    for key, value in changes.items():
        if slot_parts(key) is None:
            raise ValueError(f"Not a meal slot: {str(key)[:40]}")
        if value is None or value == "":
            cleaned[key] = None
        elif isinstance(value, str) and len(value) <= MAX_NAME:
            cleaned[key] = value
        else:
            raise ValueError(f"The recipe name for {key} must be text of at most {MAX_NAME} characters")
    return cleaned


def apply_changes(changes: dict, path: Path = STATE_FILE, today: date = None) -> dict:
    """Apply checked changes to the saved plan and return the new state."""
    today = today or date.today()
    oldest = (today - timedelta(days=KEEP_PAST_DAYS)).isoformat()
    with WRITE_LOCK:
        state = load_state(path)
        plan = state["plan"]
        for key, value in changes.items():
            if value is None:
                plan.pop(key, None)
            else:
                plan[key] = value
        plan = {key: value for key, value in plan.items() if key[:10] >= oldest}
        state = {"plan": plan, "updated": datetime.now().isoformat(timespec="seconds")}
        write_json_atomic(path, state)
    return state


# ─── Dates of a published plan ────────────────────────────────────────────────

def days_from_slots(slots: dict, first_day: str = None) -> list:
    """Plan days (with their real dates) from the page's slots, oldest first.

    Slots before `first_day` (an ISO date) are left out. A leftover meal counts
    as one serving, anything else as four, as publishing has always done.
    """
    by_date = {}
    for key, name in slots.items():
        parts = slot_parts(key)
        if parts is None or not isinstance(name, str) or not name.strip():
            continue
        day, meal = parts
        if first_day and day < first_day:
            continue
        leftover = "(leftover)" in name
        entry = {"name": name, "servings": 1 if leftover else 4}
        if leftover:
            entry["is_leftover"] = True
        by_date.setdefault(day, {})[meal] = entry
    return [{"day": DAY_NAMES[date.fromisoformat(day).weekday()], "date": day, "meals": by_date[day]}
            for day in sorted(by_date)]


def _created_day(plan: dict, today: date) -> date:
    try:
        return date.fromisoformat(str(plan.get("created", "")).split("T")[0])
    except ValueError:
        return today


def monday_on_or_before(day: date) -> date:
    return day - timedelta(days=day.weekday())


def monday_on_or_after(day: date) -> date:
    return day + timedelta(days=(7 - day.weekday()) % 7)


def dated_days(plan: dict, today: date = None) -> list:
    """[(date, day), ...] for every day of a plan.

    A day that carries its date uses it. A plan from before dates were kept is
    laid out from the Monday on or after the day it was made, which is what the
    weekly job means by "next week's plan" (it runs on Sunday).
    """
    today = today or date.today()
    start = monday_on_or_after(_created_day(plan, today))
    result = []
    for index, day in enumerate(plan.get("days", [])):
        try:
            when = date.fromisoformat(day["date"])
        except (KeyError, TypeError, ValueError):
            when = start + timedelta(days=index)
        result.append((when, day))
    return result


def week_of(plan: dict, today: date = None) -> tuple:
    """(first, last) dates of the week a plan was published for.

    That is the week the page was showing when Publish was pressed, when the
    plan records it; otherwise the week of the plan's first day.
    """
    today = today or date.today()
    try:
        first = date.fromisoformat(plan["week_start"])
    except (KeyError, TypeError, ValueError):
        days = dated_days(plan, today)
        first = monday_on_or_before(days[0][0]) if days else monday_on_or_before(today)
    return first, first + timedelta(days=6)


def week_plan(plan: dict, today: date = None) -> dict:
    """The same plan holding only the days of its published week (for shopping)."""
    first, last = week_of(plan, today)
    return {**plan, "days": [day for when, day in dated_days(plan, today) if first <= when <= last]}


def household_week_is_set(plan: dict, today: date = None) -> bool:
    """True when the newest plan was published from the app for the coming week or later.

    The weekly job asks this before generating, so it never replaces a week
    the household chose. A generated plan records its "strategy"; one
    published from the app does not.
    """
    if not isinstance(plan, dict) or "strategy" in plan or not plan.get("week_start"):
        return False
    today = today or date.today()
    return week_of(plan, today)[0] >= monday_on_or_after(today)
