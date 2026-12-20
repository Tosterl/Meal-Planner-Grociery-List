#!/usr/bin/env python3
"""
Local API Server — bridges the web UI to Kroger API.

Run this, then open index-pro.html. The Pantry tab can search Kroger
products directly in the browser.

Usage:
  python api_server.py                  # Start on port 8099
  python api_server.py --port 9000      # Custom port
  python api_server.py --zip 45202      # Set default store zip
"""

import sys
import io
import json
import os
import argparse
import secrets
import subprocess
import time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from pathlib import Path
from datetime import datetime, timedelta

# Set UTF-8 encoding for Windows console (reconfigure is idempotent-safe)
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError):
            pass

BASE_DIR = Path(__file__).parent
sys.path.insert(0, str(BASE_DIR))

import html
import requests

from mealplanner.pantry import clean_snapshot, load_snapshot, save_if_current, StalePantry
from mealplanner import barcodes, github_publish, gymlog, planstate, storage, webfetch
from mealplanner.files import write_json_atomic
from mealplanner.nutrition import clean_nutrition
from kroger_api import (
    search_product, search_alternatives, clean_ingredient_query,
    compute_packages_needed,
    find_nearest_store, load_pantry, save_pantry,
    get_access_token, build_authorize_url, exchange_code_for_token,
    load_user_token, get_user_access_token, disconnect_user, add_to_cart,
    load_match_overrides, save_match_override, delete_match_override,
    get_match_override,
)

# Default store location (set via --zip)
DEFAULT_ZIP = None
CACHED_LOCATION_ID = None
CACHED_STORE_NAME = None

# Filled in by main() once the port is known; used for CORS checks
SERVER_PORT = 8099

# Pending OAuth state values → issued-at timestamp (login CSRF protection)
OAUTH_STATES = {}
OAUTH_STATE_TTL = 600  # seconds

TOKEN_FILE = BASE_DIR / ".api_token"

# The most the page may send in one request, and the most one cart request may order.
MAX_BODY_BYTES = 5_000_000
MAX_CART_ITEMS = 150
MAX_CART_QUANTITY = 24


class BadRequest(ValueError):
    """Something the page sent cannot be used; the message is shown to the user."""


def cart_quantity(entry: dict) -> int:
    """How many of one product to order: a whole number from 1 to MAX_CART_QUANTITY.

    The page has its own sanity check, but the cart costs real money, so the
    server refuses a wild number whoever sends it.
    """
    raw = next((entry[key] for key in ("quantity", "qty") if entry.get(key) is not None), 1)
    try:
        quantity = int(raw)
    except (TypeError, ValueError):
        raise BadRequest(f"Not a quantity: {str(raw)[:20]}")
    if not 1 <= quantity <= MAX_CART_QUANTITY:
        raise BadRequest(f"A quantity of {quantity} is outside 1 to {MAX_CART_QUANTITY}; nothing was sent")
    return quantity


def allowed_hosts():
    """Host names this server answers to. A page on some other site that
    points its own name at this machine (DNS rebinding) is turned away."""
    hosts = {"localhost", "127.0.0.1", "[::1]"}
    for name in os.environ.get("ALLOWED_HOSTS", "").split(","):
        if name.strip():
            hosts.add(name.strip().lower())
    return hosts


def host_allowed(header: str) -> bool:
    """True for localhost, any plain IP address (the NAS on the home network,
    Tailscale) and names listed in ALLOWED_HOSTS."""
    host = (header or "").strip().lower()
    if host.startswith("["):                       # [ipv6]:port
        return True
    name = host.rsplit(":", 1)[0] if ":" in host else host
    if name in allowed_hosts():
        return True
    parts = name.split(".")
    if len(parts) == 4 and all(part.isdigit() and int(part) < 256 for part in parts):
        return True
    return name.endswith(".local") or name.endswith(".ts.net") or "." not in name

# Static files the server is allowed to serve (no path traversal possible —
# anything not in this map is a 404)
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    # Legacy path from before the v1 app was retired
    "/index-pro.html": ("index.html", "text/html; charset=utf-8"),
    "/vote.html": ("vote.html", "text/html; charset=utf-8"),
    "/meal-planner.ico": ("meal-planner.ico", "image/x-icon"),
    "/favicon.ico": ("meal-planner.ico", "image/x-icon"),
    "/meal-plan.ics": ("meal-plan.ics", "text/calendar; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    # Barcode reader for browsers without one built in (ZXing, see vendor/zxing-LICENSE.txt)
    "/vendor/zxing.min.js": ("vendor/zxing.min.js", "text/javascript; charset=utf-8"),
    # Typefaces kept with the app, so the page calls no outside site for them
    "/vendor/fonts/fraunces-latin.woff2": ("vendor/fonts/fraunces-latin.woff2", "font/woff2"),
    "/vendor/fonts/outfit-latin.woff2": ("vendor/fonts/outfit-latin.woff2", "font/woff2"),
    "/vendor/fonts/jetbrains-mono-latin.woff2": ("vendor/fonts/jetbrains-mono-latin.woff2", "font/woff2"),
}


def load_or_create_api_token():
    """Persistent random token gating all state-changing endpoints.

    The token is injected into the HTML the server serves, so pages loaded
    from http://localhost:<port>/ authenticate automatically. Random web
    pages can't read it (CORS) and so can't POST to the API.
    """
    try:
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_hex(16)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token


API_TOKEN = load_or_create_api_token()


def allowed_origins():
    origins = {
        f"http://localhost:{SERVER_PORT}",
        f"http://127.0.0.1:{SERVER_PORT}",
        # file:// pages send "Origin: null"; kept so the old workflow still
        # reads data. Mutations still require the token either way.
        "null",
    }
    extra = os.environ.get("ALLOWED_ORIGIN")
    if extra:
        origins.add(extra.rstrip("/"))
    return origins


def get_location_id(zip_code=None):
    """Get and cache the store location ID."""
    global CACHED_LOCATION_ID, CACHED_STORE_NAME
    zc = zip_code or DEFAULT_ZIP
    if CACHED_LOCATION_ID and not zip_code:
        return CACHED_LOCATION_ID
    if zc:
        store = find_nearest_store(zc)
        if store:
            CACHED_LOCATION_ID = store.get("locationId")
            CACHED_STORE_NAME = store.get("name", "Unknown")
            return CACHED_LOCATION_ID
    return None


class KrogerAPIHandler(BaseHTTPRequestHandler):
    """Handle API requests from the web UI."""

    def _cors_headers(self):
        # Echo the origin only if it's on the allowlist; unknown origins get
        # no CORS headers, so their browsers block both reads and writes.
        origin = self.headers.get("Origin")
        if origin and origin in allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, X-MP-Token")

    def _check_auth(self):
        """True if the request carries the local API token."""
        return secrets.compare_digest(
            self.headers.get("X-MP-Token", ""), API_TOKEN
        )

    def _json_response(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

    def _error(self, msg, status=400):
        self._json_response({"error": msg}, status)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors_headers()
        self.end_headers()

    def _dispatch(self, handler, *args):
        """Run a route handler; convert uncaught errors to a JSON 500."""
        try:
            if not host_allowed(self.headers.get("Host", "")):
                self._error("This server does not answer to that address", 403)
                return
            handler(*args)
        except BadRequest as problem:
            self._error(str(problem))
        except requests.RequestException as problem:
            # Kroger (or the network) did not answer. Say so plainly instead of a stack name.
            print(f"⚠️  No answer from an outside service on {self.path}: {type(problem).__name__}")
            self._error("Kroger did not answer. Nothing was changed. Try again in a minute.", 502)
        except Exception as e:
            print(f"❌ Unhandled error on {self.path}: {type(e).__name__}: {e}")
            try:
                self._error(f"Server error: {type(e).__name__}: {e}", 500)
            except Exception:
                pass  # client already gone / headers already sent

    def do_GET(self):
        self._dispatch(self._route_get)

    def _serve_static(self, path):
        filename, content_type = STATIC_FILES[path]
        file_path = BASE_DIR / filename
        if not file_path.exists() and filename.endswith(".ico"):
            file_path, content_type = BASE_DIR / "icon.svg", "image/svg+xml"   # the .ico is not shipped to the NAS
        if not file_path.exists():
            self._error("Not found", 404)
            return
        data = file_path.read_bytes()
        if content_type.startswith("text/html"):
            # Inject the API token so same-origin pages authenticate
            # automatically; file:// opens skip this and stay read-only.
            data = data.replace(
                b"<meta charset=\"UTF-8\">",
                b"<meta charset=\"UTF-8\">\n"
                + f'<meta name="mp-token" content="{API_TOKEN}">'.encode("utf-8"),
                1,
            )
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        # Typefaces never change; everything else is always fetched fresh.
        self.send_header("Cache-Control", "public, max-age=31536000, immutable" if content_type == "font/woff2" else "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _route_get(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path in STATIC_FILES:
            self._serve_static(path)
        elif path == "/api/search":
            self._handle_search(params)
        elif path == "/api/pantry":
            self._handle_pantry_get()
        elif path == "/api/pantry/snapshot":
            self._json_response(load_snapshot())
        elif path == "/api/barcode":
            self._handle_barcode_lookup(params)
        elif path == "/api/barcode/nutrition":
            self._handle_barcode_nutrition(params)
        elif path == "/api/gym-log":
            self._json_response({"linked": gymlog.load_link() is not None})
        elif path == "/api/gym-log/day":
            self._handle_gym_log_day(params)
        elif path == "/api/plan":
            self._handle_plan_get()
        elif path == "/api/plan/state":
            self._json_response(planstate.load_state(BASE_DIR / "plan_state.json"))
        elif path == "/api/recipes":
            self._handle_recipes_get()
        elif path == "/api/store":
            self._handle_store(params)
        elif path == "/api/health":
            self._handle_health()
        elif path == "/api/grocery-list":
            self._handle_grocery_list()
        elif path == "/api/kroger/login":
            self._handle_kroger_login()
        elif path == "/api/kroger/callback":
            self._handle_kroger_callback(params)
        elif path == "/api/kroger/status":
            self._handle_kroger_status()
        elif path == "/api/audit":
            self._handle_audit(params)
        elif path == "/api/match-overrides":
            self._handle_match_overrides_get()
        else:
            self._error("Not found", 404)

    def do_POST(self):
        self._dispatch(self._route_post)

    def _route_post(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if not self._check_auth():
            self._error("Unauthorized — missing or invalid X-MP-Token", 401)
            return

        try:
            content_length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            content_length = -1
        if not 0 <= content_length <= MAX_BODY_BYTES:
            self._error("That request is too large", 413)
            return
        body = self.rfile.read(content_length) if content_length else b""

        if path == "/api/pantry":
            self._handle_pantry_add(body)
        elif path == "/api/pantry/snapshot":
            self._handle_pantry_snapshot_save(body)
        elif path == "/api/barcode":
            self._handle_barcode_remember(body)
        elif path == "/api/ate":
            self._handle_ate(body)
        elif path == "/api/store":
            self._handle_store_set(body)
        elif path == "/api/publish":
            self._handle_publish(body)
        elif path == "/api/plan/state":
            self._handle_plan_state_save(body)
        elif path == "/api/recipes":
            self._handle_recipe_save(body)
        elif path == "/api/fetch-page":
            self._handle_fetch_page(body)
        elif path == "/api/kroger/cart":
            self._handle_kroger_cart_add(body)
        elif path == "/api/kroger/cart/preview":
            self._handle_kroger_cart_preview(body)
        elif path == "/api/kroger/disconnect":
            self._handle_kroger_disconnect()
        elif path == "/api/match-overrides":
            self._handle_match_overrides_save(body)
        else:
            self._error("Not found", 404)

    def do_DELETE(self):
        self._dispatch(self._route_delete)

    def _route_delete(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if not self._check_auth():
            self._error("Unauthorized — missing or invalid X-MP-Token", 401)
            return

        if path == "/api/pantry":
            self._handle_pantry_remove(params)
        elif path == "/api/recipes":
            self._handle_recipe_delete(params)
        elif path == "/api/match-overrides":
            self._handle_match_overrides_delete(params)
        else:
            self._error("Not found", 404)

    def _handle_search(self, params):
        """Search Kroger products."""
        query = params.get("q", [""])[0]
        if not query:
            self._error("Missing query parameter 'q'")
            return

        zip_code = params.get("zip", [None])[0]
        location_id = get_location_id(zip_code)

        results = search_product(query, location_id)
        if results is None:
            self._error("Kroger API error — check your credentials", 502)
            return

        # Add image URLs from Kroger product data if available
        self._json_response({
            "results": results,
            "store": CACHED_STORE_NAME,
            "query": query
        })

    def _handle_pantry_get(self):
        """The Kroger products in the pantry, in the shape older callers expect.

        There used to be a second pantry file kept by adding to it on every
        confirm, so its counts drifted upwards. The pantry the page sends
        (pantry_snapshot.json) is now the only one; this reads from it.
        """
        snapshot = load_snapshot()
        self._json_response({"items": snapshot["kroger"], "updated": snapshot["updated"]})

    def _handle_pantry_add(self, body):
        """Kept so older pages do not see an error. Nothing is stored here any
        more: the page's pantry snapshot already carries every product."""
        self._json_response({"ok": True, "count": len(load_snapshot()["kroger"])})

    def _handle_pantry_snapshot_save(self, body):
        """Keep the pantry the page just sent (hand-entered items and Kroger
        products), so other devices and the shared grocery list can use it.

        The page says which copy it started from ("based_on"). If another
        device saved since, nothing is written and the current pantry is sent
        back (409) for the page to take up, so no device wipes another's work.
        """
        try:
            data = json.loads(body) if body else None
            snapshot = clean_snapshot(data)
        except (json.JSONDecodeError, ValueError) as problem:
            self._error(f"Pantry not saved: {problem}")
            return
        try:
            save_if_current(snapshot, data.get("based_on"))
        except StalePantry as stale:
            self._json_response({"ok": False, "stale": True, "current": stale.current}, 409)
            return
        self._json_response({"ok": True, "updated": snapshot["updated"]})

    def _handle_barcode_lookup(self, params):
        """Name the product behind a scanned barcode (remembered names first, then Open Food Facts)."""
        try:
            self._json_response(barcodes.lookup(params.get("code", [""])[0]))
        except ValueError as problem:
            self._error(str(problem))

    def _handle_barcode_remember(self, body):
        """Remember the name typed for a barcode nobody recognised."""
        try:
            data = json.loads(body) if body else {}
            code = barcodes.clean_code(data.get("code"))
            product = barcodes.clean_product(data.get("name"), data.get("size"), data.get("ingredient"))
            if data.get("nutrition") is not None:   # typed in because the database had none
                product["nutrition"] = clean_nutrition(data["nutrition"])
        except (json.JSONDecodeError, ValueError, AttributeError) as problem:
            self._error(f"Not saved: {problem}")
            return
        # A field sent empty was cleared on purpose (a label removed in the pantry); one not sent at all is kept.
        cleared = [field for field in ("ingredient", "size") if field in data and not str(data[field] or "").strip()]
        product = barcodes.remember_details(code, product, cleared=cleared)
        self._json_response({"code": code, "found": True, "source": "remembered", **barcodes.with_label(product)})

    def _handle_barcode_nutrition(self, params):
        """One serving's calories and macros for a barcode (kept on file, else Open Food Facts)."""
        try:
            self._json_response(barcodes.nutrition_for(params.get("code", [""])[0]))
        except ValueError as problem:
            self._error(str(problem))

    def _handle_gym_log_day(self, params):
        """The macro targets kept in Gym Log and what has been eaten on a day, for planning meals against them."""
        try:
            self._json_response({"linked": True, **gymlog.fetch_day(params.get("day", [""])[0], gymlog.load_link())})
        except gymlog.GymLogError as problem:
            # Not an error for the page: it falls back to the goals typed into the Meal Planner.
            self._json_response({"linked": False, "reason": str(problem)})

    def _handle_ate(self, body):
        """Pass something that was eaten on to Gym Log, so its macro totals fill in."""
        try:
            entry = gymlog.clean_entry(json.loads(body) if body else None)
        except (json.JSONDecodeError, ValueError) as problem:
            self._error(f"Not logged: {problem}")
            return
        try:
            gymlog.send_food(entry, gymlog.load_link())
        except gymlog.GymLogError as problem:
            self._error(f"Not logged: {problem}", 502)
            return
        self._json_response({"ok": True, "logged": entry})

    def _handle_pantry_remove(self, params):
        """Kept so older pages do not see an error; removals arrive in the pantry snapshot."""
        self._json_response({"ok": True})

    def _handle_store(self, params):
        """Get current store info."""
        self._json_response({
            "store": CACHED_STORE_NAME,
            "location_id": CACHED_LOCATION_ID,
            "zip": DEFAULT_ZIP
        })

    def _handle_store_set(self, body):
        """Set the store zip code."""
        global DEFAULT_ZIP, CACHED_LOCATION_ID, CACHED_STORE_NAME
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            self._error("Invalid JSON")
            return

        zip_code = data.get("zip")
        if not zip_code:
            self._error("Missing zip code")
            return

        DEFAULT_ZIP = zip_code
        CACHED_LOCATION_ID = None
        CACHED_STORE_NAME = None
        location_id = get_location_id(zip_code)

        if location_id:
            self._json_response({"ok": True, "store": CACHED_STORE_NAME})
        else:
            self._error(f"No Kroger store found near {zip_code}")

    def _latest_plan(self):
        """(file name, plan) of the newest published plan, or (None, None)."""
        plans_dir = BASE_DIR / "plans"
        plans = sorted(plans_dir.glob("plan_*.json"), reverse=True) if plans_dir.exists() else []
        for plan_file in plans:
            try:
                with open(plan_file, encoding="utf-8") as f:
                    plan = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue          # an unreadable file must not hide the plans before it
            if isinstance(plan, dict):
                return plan_file.name, plan
        return None, None

    def _handle_plan_get(self):
        """The latest published plan in the page's format, with its real dates."""
        name, plan = self._latest_plan()
        if plan is None:
            self._json_response({"plan": {}, "source": None, "message": "No plans found"})
            return
        ui_plan = {}
        for when, day in planstate.dated_days(plan):
            for meal, recipe_data in day.get("meals", {}).items():
                ui_plan[f"{when.isoformat()}-{meal}"] = recipe_data["name"] if isinstance(recipe_data, dict) else recipe_data
        self._json_response({"plan": ui_plan, "source": name, "created": plan.get("created", "")})

    def _handle_plan_state_save(self, body):
        """Apply the slots the page changed to the household's working plan."""
        try:
            data = json.loads(body) if body else {}
            changes = planstate.clean_changes(data.get("changes") if isinstance(data, dict) else None)
        except (json.JSONDecodeError, ValueError) as problem:
            self._error(f"Plan not saved: {problem}")
            return
        self._json_response({"ok": True, **planstate.apply_changes(changes, BASE_DIR / "plan_state.json")})

    def _handle_recipes_get(self):
        """Every saved recipe, keyed as the page keys them, and the names deleted on any device."""
        recipes = storage.recipes_for_page(BASE_DIR / "recipes")
        self._json_response({"recipes": recipes, "count": len(recipes),
                             "deleted": storage.deleted_recipe_names(BASE_DIR / "deleted_recipes.json"), "can_save": True})

    def _handle_recipe_save(self, body):
        """Keep a recipe the page added, imported or edited."""
        try:
            data = json.loads(body) if body else {}
            saved = storage.keep_recipe(data.get("recipe") if isinstance(data, dict) else None,
                                        BASE_DIR / "recipes", BASE_DIR / "deleted_recipes.json")
        except (json.JSONDecodeError, ValueError) as problem:
            self._error(f"Recipe not saved: {problem}")
            return
        self._json_response({"ok": True, "file": saved.name})

    def _handle_fetch_page(self, body):
        """Fetch a public recipe page for "Import from URL" (the page reads the recipe out of it)."""
        try:
            data = json.loads(body) if body else {}
            page = webfetch.fetch_page(data.get("url", "") if isinstance(data, dict) else "")
        except json.JSONDecodeError:
            self._error("Invalid JSON")
            return
        except webfetch.FetchRefused as problem:
            self._error(str(problem))
            return
        self._json_response({"html": page})

    def _handle_recipe_delete(self, params):
        """Delete a recipe for every device."""
        try:
            removed = storage.remove_recipe(params.get("name", [""])[0], BASE_DIR / "recipes", BASE_DIR / "deleted_recipes.json")
        except ValueError as problem:
            self._error(str(problem))
            return
        self._json_response({"ok": True, "removed": removed})

    def _handle_publish(self, body):
        """Save the plan the page shows as a dated plan file, rewrite the calendar file, and try to send both to GitHub.

        The reply says honestly whether the calendar reached GitHub ("pushed").
        Skylight reads the calendar from GitHub, so a plan that was only saved
        here has not changed what Skylight shows.
        """
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._error("Invalid JSON")
            return
        ui_plan = data.get("plan") if isinstance(data, dict) else None
        if not isinstance(ui_plan, dict) or not ui_plan:
            self._error("No plan data provided")
            return

        # The week on screen when Publish was pressed is the week being shopped for.
        # Earlier weeks are left out of the file; later ones stay, so the calendar shows them.
        week_start = data.get("week_start")
        if week_start is not None:
            try:
                week_start = planstate.monday_on_or_before(datetime.strptime(str(week_start), "%Y-%m-%d").date()).isoformat()
            except ValueError:
                self._error("'week_start' must be a date like 2026-12-14")
                return
        days = planstate.days_from_slots(ui_plan, first_day=week_start)
        if not days:
            self._error("No meals found from this week on. Add meals to the week first.")
            return

        plan = {"created": datetime.now().isoformat(), "week_start": week_start or days[0]["date"], "days": days}
        plans_dir = BASE_DIR / "plans"
        plans_dir.mkdir(exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        plan_path = plans_dir / f"plan_{timestamp}.json"
        write_json_atomic(plan_path, plan)
        print(f"  📋 Plan saved: {plan_path.name}")

        try:
            from planner import export_calendar_ics
            export_calendar_ics(plan, BASE_DIR / "meal-plan.ics")
        except Exception as e:
            self._error(f"The plan was saved but the calendar file could not be written: {e}", 500)
            return

        pushed, why_not = self._push_to_github(plan_path, timestamp)
        message = ("Published. Skylight will update within a few hours." if pushed else
                   f"Saved here, but not sent to GitHub, so Skylight will not change. {why_not}")
        self._json_response({"ok": True, "pushed": pushed, "message": message,
                             "plan_file": plan_path.name, "ics_file": "meal-plan.ics",
                             "meals": sum(len(day["meals"]) for day in days)})

    def _push_to_github(self, plan_path, timestamp):
        """(True, None) when the calendar and plan reached GitHub, else (False, the reason in plain words)."""
        def git(*args):
            return subprocess.run(["git", *args], cwd=str(BASE_DIR), capture_output=True, text=True, timeout=60)
        # With an access token in .env (the NAS), the files go through GitHub's web API: no git needed.
        env_file = BASE_DIR / ".env"
        if github_publish.configured(env_file):
            try:
                github_publish.push_files(
                    {"meal-plan.ics": (BASE_DIR / "meal-plan.ics").read_bytes(),
                     f"plans/{plan_path.name}": plan_path.read_bytes()},
                    f"chore: Update meal plan calendar ({timestamp})", env_file)
            except github_publish.PublishFailed as problem:
                print(f"  ⚠️  Not sent to GitHub: {problem}")
                return False, str(problem)
            print("  🚀 Sent to GitHub")
            return True, None
        try:
            if git("rev-parse", "--is-inside-work-tree").returncode != 0:
                return False, "This copy of the app has no GitHub access set up."
            git("add", "meal-plan.ics", str(plan_path))
            committed = git("commit", "-m", f"chore: Update meal plan calendar ({timestamp})")
            if committed.returncode != 0 and "nothing to commit" not in (committed.stdout + committed.stderr):
                return False, "Git could not record the change."
            pushed = git("push")
            if pushed.returncode != 0:
                print(f"  ⚠️  Push failed: {pushed.stderr.strip()[:300]}")
                return False, "GitHub refused or could not be reached."
            print("  🚀 Pushed to GitHub!")
            return True, None
        except FileNotFoundError:
            return False, "This copy of the app has no GitHub access set up."
        except subprocess.TimeoutExpired:
            return False, "GitHub did not answer in time."

    # ─── Kroger OAuth (user-level cart access) ──────────────────────────────
    def _handle_kroger_login(self):
        """Return the Kroger authorize URL so the UI can redirect the user."""
        state = secrets.token_urlsafe(16)
        now = time.time()
        # Drop expired states, then register this one
        for s, ts in list(OAUTH_STATES.items()):
            if now - ts > OAUTH_STATE_TTL:
                del OAUTH_STATES[s]
        OAUTH_STATES[state] = now
        url = build_authorize_url(state=state)
        if not url:
            self._error("Kroger credentials not configured")
            return
        self._json_response({"authorize_url": url})

    def _handle_kroger_callback(self, params):
        """OAuth redirect target — exchange the code for a user token."""
        code = params.get("code", [None])[0]
        error = params.get("error", [None])[0]
        state = params.get("state", [None])[0]

        # Reject callbacks we didn't initiate (login CSRF)
        issued_at = OAUTH_STATES.pop(state, None) if state else None
        if issued_at is None or time.time() - issued_at > OAUTH_STATE_TTL:
            self._html_response(self._oauth_result_html(
                ok=False,
                message="Login session expired or invalid — please try connecting again.",
            ))
            return

        if error:
            self._html_response(self._oauth_result_html(
                ok=False, message=f"Kroger denied access: {html.escape(str(error)[:200])}"
            ))
            return
        if not code:
            self._html_response(self._oauth_result_html(
                ok=False, message="No authorization code received"
            ))
            return

        token = exchange_code_for_token(code)
        if not token:
            self._html_response(self._oauth_result_html(
                ok=False, message="Token exchange failed — check server logs"
            ))
            return

        print("  ✅ Kroger account connected")
        self._html_response(self._oauth_result_html(
            ok=True, message="Connected! You can close this tab and return to the meal planner."
        ))

    def _handle_kroger_status(self):
        """Report whether a user OAuth token is active."""
        saved = load_user_token()
        if not saved:
            self._json_response({"connected": False})
            return
        try:
            expires = datetime.fromisoformat(saved.get("expires_at", "2000-01-01"))
        except ValueError:
            expires = datetime.min
        self._json_response({
            "connected": True,
            "expires_at": saved.get("expires_at"),
            "expired": datetime.now() >= expires,
            "scope": saved.get("scope"),
        })

    def _handle_kroger_disconnect(self):
        """Clear the saved user OAuth token."""
        removed = disconnect_user()
        self._json_response({"ok": True, "removed": removed})

    def _handle_kroger_cart_add(self, body):
        """Resolve grocery items to UPCs and push them to the user's Kroger cart."""
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._error("Invalid JSON")
            return

        if not get_user_access_token():
            self._error("Not connected to a Kroger account", 401)
            return

        items_in = data.get("items", [])
        modality = data.get("modality", "PICKUP")
        zip_code = data.get("zip") or DEFAULT_ZIP
        if not isinstance(items_in, list) or not items_in:
            self._error("No items provided")
            return
        if modality not in ("PICKUP", "DELIVERY"):
            self._error("'modality' must be PICKUP or DELIVERY")
            return
        if len(items_in) > MAX_CART_ITEMS or not all(isinstance(entry, dict) for entry in items_in):
            self._error(f"A cart request can hold at most {MAX_CART_ITEMS} items; nothing was sent")
            return
        # Every quantity is checked before anything is sent, so a bad one stops the whole request.
        quantities = [cart_quantity(entry) for entry in items_in]

        location_id = get_location_id(zip_code) if zip_code else None
        cart_items = []
        not_found = []

        for entry, qty in zip(items_in, quantities):
            # Allow either a pre-resolved UPC or a free-text query
            upc = entry.get("upc")
            if upc:
                cart_items.append({"upc": upc, "quantity": qty, "modality": modality})
                continue

            query = entry.get("name") or entry.get("item") or entry.get("query")
            if not query:
                continue

            # search_product returns a list of matches — take the top result
            results = search_product(query, location_id) or []
            product = results[0] if results else None
            if product and product.get("upc"):
                cart_items.append({
                    "upc": product["upc"],
                    "quantity": qty,
                    "modality": modality,
                })
            else:
                not_found.append(query)

        if not cart_items:
            self._json_response({
                "ok": False,
                "added": 0,
                "not_found": not_found,
                "error": "No items could be matched to Kroger products",
            })
            return

        # Kroger limits cart payload size — chunk if needed
        success_count = 0
        errors = []
        chunk_size = 50
        added_upcs = []
        unsure = False
        for i in range(0, len(cart_items), chunk_size):
            chunk = cart_items[i:i + chunk_size]
            try:
                ok, err = add_to_cart(chunk)
            except requests.RequestException as problem:
                # Kroger may or may not have taken these. Sending again could double them, so stop and say so.
                print(f"⚠️  Kroger went quiet while adding to the cart: {type(problem).__name__}")
                unsure = True
                errors.append("Kroger did not confirm. Check your Kroger cart before sending again, so nothing is doubled.")
                break
            if ok:
                success_count += len(chunk)
                added_upcs.extend(item["upc"] for item in chunk)
            else:
                errors.append(err)

        self._json_response({
            "ok": success_count > 0 and not unsure,
            "added": success_count,
            "added_upcs": added_upcs,     # exactly which products went in, when only part of the list did
            "unsure": unsure,
            "not_found": not_found,
            "errors": errors,
            "modality": modality,
        })

    def _handle_kroger_cart_preview(self, body):
        """
        Resolve grocery items into product matches WITHOUT adding to cart.
        Returns each item with its top suggestion + alternatives so the user
        can review and substitute before sending to Kroger.
        """
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._error("Invalid JSON")
            return

        items_in = data.get("items", [])
        zip_code = data.get("zip") or DEFAULT_ZIP
        if not items_in:
            self._error("No items provided")
            return

        location_id = get_location_id(zip_code) if zip_code else None

        previews = []
        for entry in items_in:
            raw_name = entry.get("name") or entry.get("item") or entry.get("query") or ""
            qty = cart_quantity(entry)
            cleaned = clean_ingredient_query(raw_name)
            needed = entry.get("needed", "")

            # If user already pinned a UPC for this, skip the search
            if entry.get("upc"):
                previews.append({
                    "raw": raw_name,
                    "cleaned": cleaned,
                    "needed": needed,
                    "quantity": qty,
                    "alternatives": [],
                    "selected_upc": entry["upc"],
                    "pinned": True,
                    "pinned_name": entry.get("pinned_name", raw_name),
                    "pinned_image": entry.get("pinned_image"),
                    "pinned_price": entry.get("pinned_price"),
                })
                continue

            # Check for a previously-learned match for this ingredient.
            # If found, surface it as the top alternative and auto-select.
            learned = get_match_override(cleaned)

            alts = search_alternatives(cleaned or raw_name, location_id, limit=6) or []

            if learned and learned.get("upc"):
                learned_alt = {
                    "name": learned.get("name", ""),
                    "brand": learned.get("brand", ""),
                    "size": learned.get("size", ""),
                    "upc": learned["upc"],
                    "price": learned.get("price"),
                    "image_url": learned.get("image_url"),
                    "stock_level": "HIGH",
                    "fulfillment": {},
                    "learned": True,
                }
                # Prepend learned, drop any duplicate of the same UPC from search
                alts = [learned_alt] + [a for a in alts if a.get("upc") != learned_alt["upc"]]

            # Smart default qty: convert recipe needed amount vs package size,
            # using the raw ingredient name as a hint for cross-family conversions
            # (e.g. "8 slice" bacon -> "12 oz" package)
            smart_qty = qty
            if alts and alts[0] and alts[0].get("size"):
                smart_qty = compute_packages_needed(
                    needed,
                    alts[0]["size"],
                    ingredient=raw_name,
                    fallback=qty,
                )

            # Default-select the first in-stock alternative; fall back to alts[0]
            # if nothing is in stock. Out-of-stock items still appear in the
            # alternatives list for manual swap.
            in_stock_alt = next(
                (a for a in alts if a.get("stock_level") in ("HIGH", "LOW") and a.get("upc")),
                None,
            )
            default_alt = in_stock_alt or (alts[0] if alts else None)
            selected_upc = default_alt.get("upc") if default_alt else None

            # Re-run smart qty against the actually-selected alternative
            if default_alt and default_alt.get("size"):
                smart_qty = compute_packages_needed(
                    needed,
                    default_alt["size"],
                    ingredient=raw_name,
                    fallback=qty,
                )

            previews.append({
                "raw": raw_name,
                "cleaned": cleaned,
                "needed": needed,
                "quantity": smart_qty,
                "alternatives": alts,
                "selected_upc": selected_upc,
                "all_out_of_stock": (default_alt is not None and default_alt.get("stock_level") == "TEMPORARILY_OUT_OF_STOCK"),
                "learned": bool(learned),
                "pinned": False,
            })

        self._json_response({"items": previews, "modality": data.get("modality", "PICKUP")})

    def _handle_health(self):
        """Server status + freshness of the latest plan (for the header pill)."""
        last_plan_file, plan = self._latest_plan()
        last_plan_iso = plan.get("created") if plan else None
        if plan and not last_plan_iso:
            last_plan_iso = datetime.fromtimestamp((BASE_DIR / "plans" / last_plan_file).stat().st_mtime).isoformat()
        self._json_response({
            "status": "ok",
            "store": CACHED_STORE_NAME,
            "last_plan_at": last_plan_iso,
            "last_plan_file": last_plan_file,
        })

    def _handle_grocery_list(self):
        """The latest plan's grocery list as plain data, for other programs.

        Home Assistant reads this to fill its shopping list. "items" is the
        flat list it adds ("Bacon (48 slice)"); "sections" is the same list
        grouped by store section. Items already in the pantry are left out
        and named in "in_pantry". Read-only, so it needs no access token.
        """
        name, plan = self._latest_plan()
        if plan is None:
            self._json_response({"plan_file": None, "created": None, "count": 0,
                                 "items": [], "sections": [], "in_pantry": [], "missing_recipes": []})
            return
        from planner import shopping_list
        first, last = planstate.week_of(plan)
        shopping = shopping_list(planstate.week_plan(plan), load_snapshot())
        sections = shopping["sections"]
        items = [f"{item['name']} ({item['amount']})" if item["amount"] else item["name"]
                 for section in sections for item in section["items"]]
        self._json_response({
            "plan_file": name,
            "created": plan.get("created"),
            "week": [first.isoformat(), last.isoformat()],
            "count": len(items),
            "items": items,
            "sections": sections,
            "in_pantry": shopping["in_pantry"],
            # Meals whose recipe is not saved on the server add nothing above; name them so it is not silent.
            "missing_recipes": shopping["missing"],
        })

    def _handle_match_overrides_get(self):
        """Return all saved ingredient -> product mappings."""
        self._json_response({"overrides": load_match_overrides()})

    def _handle_match_overrides_save(self, body):
        """Save (or update) a learned ingredient -> product match."""
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            self._error("Invalid JSON")
            return
        ingredient = data.get("ingredient")
        product = data.get("product")
        if not ingredient or not product or not product.get("upc"):
            self._error("Need 'ingredient' and 'product' (with upc)")
            return
        saved = save_match_override(ingredient, product)
        self._json_response({"ok": True, "saved": saved})

    def _handle_match_overrides_delete(self, params):
        """Forget a learned match for one ingredient."""
        ingredient = params.get("ingredient", [None])[0]
        if not ingredient:
            self._error("Missing 'ingredient' parameter")
            return
        removed = delete_match_override(ingredient)
        self._json_response({"ok": True, "removed": removed})

    def _handle_audit(self, params):
        """Compute and return the cart audit (what cart SHOULD look like for current plan)."""
        try:
            from audit_cart import build_audit
        except ImportError as e:
            self._error(f"Audit module unavailable: {e}", 500)
            return

        try:
            days = int(params.get("days", ["7"])[0])
        except ValueError:
            days = 7
        live = params.get("kroger", ["false"])[0].lower() in ("true", "1", "yes")
        zip_code = params.get("zip", [DEFAULT_ZIP])[0] if params.get("zip") else DEFAULT_ZIP

        audit = build_audit(days, live, zip_code)
        self._json_response(audit)

    def _html_response(self, html, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self._cors_headers()
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    @staticmethod
    def _oauth_result_html(ok: bool, message: str):
        color = "#16a34a" if ok else "#dc2626"
        icon = "✅" if ok else "❌"
        title = "Kroger Connected" if ok else "Connection Failed"
        return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>{title}</title>
<style>
body {{ font-family: -apple-system, system-ui, sans-serif; padding: 3rem 1.5rem;
       text-align: center; background: #fafafa; color: #111; }}
.card {{ max-width: 440px; margin: 0 auto; background: white; padding: 2.5rem 2rem;
        border-radius: 12px; box-shadow: 0 4px 24px rgba(0,0,0,.08); }}
.icon {{ font-size: 3rem; margin-bottom: 0.5rem; }}
h1 {{ color: {color}; margin: 0.5rem 0 1rem; font-size: 1.4rem; }}
p {{ color: #555; line-height: 1.5; margin: 0; }}
button {{ margin-top: 1.5rem; padding: 0.6rem 1.4rem; border: none; border-radius: 8px;
         background: #2563eb; color: white; font-weight: 600; cursor: pointer; }}
</style></head>
<body>
  <div class="card">
    <div class="icon">{icon}</div>
    <h1>{title}</h1>
    <p>{message}</p>
    <button onclick="window.close()">Close</button>
  </div>
  <script>
    if (window.opener) {{
      try {{ window.opener.postMessage({{ kroger_oauth: true, ok: {str(ok).lower()} }}, "*"); }} catch (e) {{}}
    }}
  </script>
</body></html>"""

    def log_message(self, format, *args):
        """Quieter logging."""
        msg = format % args
        if "OPTIONS" not in msg:  # Skip CORS preflight noise
            sys.stderr.write(f"  {msg}\n")


def main():
    # Cloud hosts (Render, Railway, Fly, Heroku) inject PORT and require 0.0.0.0
    env_port = os.environ.get("PORT")
    is_cloud = bool(env_port)

    parser = argparse.ArgumentParser(description="Local Kroger API bridge for Meal Planner")
    parser.add_argument("--port", type=int, default=int(env_port) if env_port else 8099,
                        help="Port to run on (default: 8099, or $PORT if set)")
    parser.add_argument("--host", default=os.environ.get("HOST") or ("0.0.0.0" if is_cloud else "127.0.0.1"),
                        help="Host to bind to (default: 127.0.0.1 local, 0.0.0.0 cloud)")
    parser.add_argument("--zip", help="Default zip code for Kroger store")
    args = parser.parse_args()

    global DEFAULT_ZIP, SERVER_PORT
    DEFAULT_ZIP = args.zip or os.environ.get("DEFAULT_ZIP")
    SERVER_PORT = args.port

    # Pre-check Kroger credentials (optional — server works without them for sync/publish)
    token = get_access_token()
    if not token:
        print("\n⚠️  Kroger API credentials not found — Kroger search disabled.")
        print("   To enable: create .env with KROGER_CLIENT_ID and KROGER_CLIENT_SECRET")
        print("   Plan sync, publishing, and recipes still work!\n")

    # Pre-load store if zip provided
    if DEFAULT_ZIP and token:
        lid = get_location_id(DEFAULT_ZIP)
        if lid:
            print(f"  📍 Store: {CACHED_STORE_NAME}")
        else:
            print(f"  ⚠️  No store found for zip {DEFAULT_ZIP}")

    server = ThreadingHTTPServer((args.host, args.port), KrogerAPIHandler)
    print(f"\n🛒 Meal Planner server running on {args.host}:{args.port}")
    if not is_cloud:
        print(f"   Open http://localhost:{args.port}/ in your browser.")
        print(f"   (Opening index-pro.html directly still works read-only; to enable")
        print(f"   editing from file://, run this once in the browser console:")
        print(f"   localStorage.setItem('mp2_api_token', '{API_TOKEN}') )")
    print(f"   Press Ctrl+C to stop.\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Server stopped.")
        server.server_close()


if __name__ == "__main__":
    main()
