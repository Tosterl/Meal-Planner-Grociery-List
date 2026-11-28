"""Sending what was eaten to the Gym Log app, so its macro totals fill in by themselves.

The two apps are linked by a small file next to this app's data,
gym_log_link.json:

    {"url": "http://192.168.0.48:3005", "key": "<the key in Gym Log's link-key.txt>"}

Gym Log lets that key add food and nothing else. No file means not linked.
Both apps run on the same NAS, so this call does not leave the house.
"""

import json
import re
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
LINK_FILE = BASE_DIR / "gym_log_link.json"
TIMEOUT_SECONDS = 6
MAX_NAME_LENGTH = 80       # Gym Log's own limit
DAY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# field -> (smallest, largest) that Gym Log accepts
LIMITS = {"servings": (0.05, 50), "protein": (0, 2000), "carbs": (0, 2000), "fat": (0, 2000), "calories": (0, 20000)}


class GymLogError(Exception):
    """Why the food could not be sent, in words fit to show on the page."""


def load_link(path: Path = LINK_FILE) -> dict | None:
    """The Gym Log address and key, or None when the apps are not linked."""
    try:
        link = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(link, dict) or not str(link.get("url", "")).startswith(("http://", "https://")) or not link.get("key"):
        return None
    return {"url": str(link["url"]).rstrip("/"), "key": str(link["key"])}


def clean_entry(data) -> dict:
    """What was eaten, checked: day, name, servings, and the macros of ONE serving. Raises ValueError."""
    if not isinstance(data, dict):
        raise ValueError("Say what was eaten.")
    day = str(data.get("day") or "")
    if not DAY_PATTERN.match(day):
        raise ValueError("The day must look like 2026-11-15.")
    name = re.sub(r"\s+", " ", str(data.get("name") or "")).strip()[:MAX_NAME_LENGTH]
    if not name:
        raise ValueError("The food needs a name.")
    entry = {"day": day, "name": name}
    for field, (smallest, largest) in LIMITS.items():
        try:
            value = float(data.get(field, 1 if field == "servings" else None))
        except (TypeError, ValueError):
            raise ValueError(f"{field.capitalize()} must be a number.") from None
        if not smallest <= value <= largest:
            raise ValueError(f"{field.capitalize()} must be from {smallest} to {largest}.")
        entry[field] = round(value, 2)
    return entry


def _post(url: str, key: str, entry: dict) -> None:
    request = urllib.request.Request(
        url, data=json.dumps(entry).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "X-Link-Key": key})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        response.read()


def _get(url: str, key: str) -> dict:
    request = urllib.request.Request(url, headers={"X-Link-Key": key})
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def _numbers(found, fields=("calories", "protein", "carbs", "fat")) -> dict:
    """The four macro figures out of an answer, as numbers. Raises GymLogError when they are not there."""
    try:
        return {field: float(found[field]) for field in fields}
    except (KeyError, TypeError, ValueError):
        raise GymLogError("Gym Log sent back something unexpected.") from None


def fetch_day(day: str, link: dict | None, get=_get) -> dict:
    """The macro targets set in Gym Log and what has been eaten on `day`:
    {"day", "targets": {...}, "eaten": {...}}. Raises GymLogError with the reason."""
    if not DAY_PATTERN.match(str(day)):
        raise GymLogError("The day must look like 2026-11-15.")
    if link is None:
        raise GymLogError("Gym Log is not linked to the Meal Planner yet.")
    try:
        answer = get(f"{link['url']}/api/linked/day?day={day}", link["key"])
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise GymLogError("Gym Log did not accept the link key.") from None
        if error.code == 404:
            raise GymLogError("Gym Log needs updating before it can share your targets.") from None
        raise GymLogError(f"Gym Log refused (error {error.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise GymLogError("Gym Log could not be reached. Is it running?") from None
    if not isinstance(answer, dict):
        raise GymLogError("Gym Log sent back something unexpected.")
    return {"day": day, "targets": _numbers(answer.get("targets")), "eaten": _numbers(answer.get("totals"))}


def send_food(entry: dict, link: dict | None, post=_post) -> None:
    """Add one food to Gym Log's day. Raises GymLogError with the reason when it does not go through."""
    if link is None:
        raise GymLogError("Gym Log is not linked to the Meal Planner yet.")
    try:
        post(f"{link['url']}/api/food", link["key"], entry)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise GymLogError("Gym Log did not accept the link key.") from None
        raise GymLogError(f"Gym Log refused the food (error {error.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise GymLogError("Gym Log could not be reached. Is it running?") from None
