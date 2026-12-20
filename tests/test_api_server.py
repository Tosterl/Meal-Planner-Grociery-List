"""The server's routes, run for real on a spare port against a temporary data folder.

Nothing here reaches Kroger, GitHub or Gym Log: the outside calls are replaced.
"""
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
import requests

import api_server
from mealplanner import pantry


@pytest.fixture
def app(tmp_path, monkeypatch):
    """A running server whose files all live in tmp_path. Yields a small client."""
    (tmp_path / "recipes").mkdir()
    snapshot_file = tmp_path / "pantry_snapshot.json"
    monkeypatch.setattr(api_server, "BASE_DIR", tmp_path)
    monkeypatch.setattr(api_server, "load_snapshot", lambda: pantry.load_snapshot(snapshot_file))
    monkeypatch.setattr(api_server, "save_if_current",
                        lambda snapshot, based_on: pantry.save_if_current(snapshot, based_on, snapshot_file))
    import planner
    from mealplanner import storage
    monkeypatch.setattr(planner, "load_recipe", lambda name: storage.load_recipe(name, tmp_path / "recipes"))

    server = ThreadingHTTPServer(("127.0.0.1", 0), api_server.KrogerAPIHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(method, route, body=None, token=api_server.API_TOKEN, host=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(base + route, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if token:
            request.add_header("X-MP-Token", token)
        if host:
            request.add_header("Host", host)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as problem:
            return problem.code, json.loads(problem.read() or b"{}")

    call.folder = tmp_path
    call.base = base
    yield call
    server.shutdown()
    server.server_close()


RECIPE = {"name": "Chili", "servings": 4, "steps": ["Simmer."],
          "ingredients": [{"item": "black beans", "qty": 2, "unit": "can"}, {"item": "ground beef", "qty": 1, "unit": "lb"}]}


# ─── Recipes and the plan are kept on the server ──────────────────────────────

def test_a_recipe_saved_from_the_page_comes_back_and_a_delete_reaches_every_device(app):
    assert app("POST", "/api/recipes", {"recipe": RECIPE}) == (200, {"ok": True, "file": "chili.json"})
    status, listed = app("GET", "/api/recipes")
    assert status == 200 and listed["recipes"] == {"chili": RECIPE} and listed["deleted"] == []
    assert app("DELETE", "/api/recipes?name=Chili")[1] == {"ok": True, "removed": True}
    assert app("GET", "/api/recipes")[1] == {"recipes": {}, "count": 0, "deleted": ["Chili"], "can_save": True}


def test_saving_needs_the_token_and_a_real_recipe(app):
    assert app("POST", "/api/recipes", {"recipe": RECIPE}, token=None)[0] == 401
    assert app("POST", "/api/recipes", {"recipe": {"name": ""}})[0] == 400
    assert app("DELETE", "/api/recipes?name=")[0] == 400
    assert list((app.folder / "recipes").iterdir()) == []


def test_plan_changes_are_kept_and_read_back(app):
    assert app("GET", "/api/plan/state")[1] == {"plan": {}, "updated": None}
    status, saved = app("POST", "/api/plan/state", {"changes": {"2026-12-14-dinner": "Chili", "2026-12-15-dinner": "Soup"}})
    assert status == 200 and saved["plan"] == {"2026-12-14-dinner": "Chili", "2026-12-15-dinner": "Soup"}
    app("POST", "/api/plan/state", {"changes": {"2026-12-15-dinner": None}})
    assert app("GET", "/api/plan/state")[1]["plan"] == {"2026-12-14-dinner": "Chili"}
    assert app("POST", "/api/plan/state", {"changes": {"next tuesday": "Chili"}})[0] == 400
    assert app("POST", "/api/plan/state", {"changes": {"2026-12-14-dinner": "x"}}, token="wrong")[0] == 401


# ─── Publishing ───────────────────────────────────────────────────────────────

def publish(app, monkeypatch, plan, week_start="2026-12-14", pushed=(False, "Git is not installed where the app runs (it is not on the NAS).")):
    monkeypatch.setattr(api_server.KrogerAPIHandler, "_push_to_github", lambda self, path, stamp: pushed)
    return app("POST", "/api/publish", {"plan": plan, "week_start": week_start})


def test_publish_says_plainly_when_nothing_reached_github(app, monkeypatch):
    status, reply = publish(app, monkeypatch, {"2026-12-14-dinner": "Chili"})
    assert status == 200 and reply["ok"] is True and reply["pushed"] is False
    assert "Skylight will not change" in reply["message"] and "not on the NAS" in reply["message"]
    status, reply = publish(app, monkeypatch, {"2026-12-14-dinner": "Chili"}, pushed=(True, None))
    assert reply["pushed"] is True and "Skylight will update" in reply["message"]


def test_a_published_plan_keeps_real_dates_and_the_calendar_uses_them(app, monkeypatch):
    plan = {"2026-12-07-dinner": "Last week", "2026-12-14-dinner": "Chili", "2026-12-17-lunch": "Soup, with; odd text"}
    publish(app, monkeypatch, plan)
    saved = json.loads(sorted((app.folder / "plans").glob("plan_*.json"))[-1].read_text(encoding="utf-8"))
    assert saved["week_start"] == "2026-12-14"
    assert [day["date"] for day in saved["days"]] == ["2026-12-14", "2026-12-17"]        # last week left out, the gap kept
    calendar = (app.folder / "meal-plan.ics").read_bytes().decode("utf-8")      # bytes, so line endings are seen as written
    unfolded = calendar.replace("\r\n ", "")
    assert "DTSTART;TZID=America/New_York:20261214T183000" in unfolded       # Monday dinner on Monday
    assert "DTSTART;TZID=America/New_York:20261217T120000" in unfolded       # Thursday lunch on Thursday, not Tuesday
    assert "Soup\\, with\\; odd text" in unfolded                              # commas and semicolons cannot cut the event
    assert all(len(line.encode("utf-8")) <= 75 for line in calendar.split("\r\n"))
    # The page reads the published plan back on the same dates.
    assert app("GET", "/api/plan")[1]["plan"] == {"2026-12-14-dinner": "Chili", "2026-12-17-lunch": "Soup, with; odd text"}


def test_the_grocery_list_for_other_programs_covers_one_week_and_names_missing_recipes(app, monkeypatch):
    app("POST", "/api/recipes", {"recipe": RECIPE})
    plan = {"2026-12-14-dinner": "Chili", "2026-12-15-dinner": "Chili (leftover)", "2026-12-16-dinner": "Mystery Stew",
            "2026-12-21-dinner": "Chili", "2026-12-28-dinner": "Chili"}            # two more weeks of chili
    publish(app, monkeypatch, plan)
    status, grocery = app("GET", "/api/grocery-list")
    assert status == 200 and grocery["week"] == ["2026-12-14", "2026-12-20"]
    assert sorted(grocery["items"]) == ["Black Beans (2 can)", "Ground Beef (1 lb)"]     # one week's worth, not three
    assert grocery["missing_recipes"] == ["Mystery Stew"]


def test_publish_refuses_a_week_with_no_meals(app, monkeypatch):
    assert publish(app, monkeypatch, {"2026-12-07-dinner": "Last week"})[0] == 400
    assert publish(app, monkeypatch, {"2026-12-14-dinner": "Chili"}, week_start="soon")[0] == 400


# ─── Pantry ───────────────────────────────────────────────────────────────────

def test_confirming_a_pickup_twice_no_longer_doubles_the_count(app):
    product = {"name": "Black Beans", "upc": "0001", "qty": 2}
    saved = app("POST", "/api/pantry/snapshot", {"manual": {}, "kroger": [product]})[1]
    for _ in range(3):                                   # "Got it", "Confirm all", a substitute: each used to add 2
        assert app("POST", "/api/pantry", product)[0] == 200
    assert app("GET", "/api/pantry")[1]["items"] == [product]
    assert app("GET", "/api/pantry/snapshot")[1]["updated"] == saved["updated"]


def test_a_phone_with_an_old_pantry_cannot_overwrite_the_desktops(app):
    first = app("POST", "/api/pantry/snapshot", {"manual": {"rice": {"qty": 1, "unit": "cup"}}, "kroger": []})[1]
    status, refused = app("POST", "/api/pantry/snapshot", {"manual": {}, "kroger": [], "based_on": "2026-01-01T00:00:00"})
    assert status == 409 and refused["stale"] is True and refused["current"]["manual"] == {"rice": {"qty": 1, "unit": "cup"}}
    status, accepted = app("POST", "/api/pantry/snapshot", {"manual": {"rice": {"qty": 2, "unit": "cup"}}, "kroger": [], "based_on": first["updated"]})
    assert status == 200 and accepted["ok"] is True


# ─── Kroger cart: limits and honest failures ──────────────────────────────────

def connect_kroger(monkeypatch, add_to_cart):
    monkeypatch.setattr(api_server, "get_user_access_token", lambda: "token")
    monkeypatch.setattr(api_server, "get_location_id", lambda zip_code=None: None)
    monkeypatch.setattr(api_server, "add_to_cart", add_to_cart)


@pytest.mark.parametrize("quantity", [0, -3, 25, 9999, "lots"])
def test_a_wild_quantity_stops_the_whole_cart_request(app, monkeypatch, quantity):
    sent = []
    connect_kroger(monkeypatch, lambda items: sent.append(items) or (True, None))
    status, reply = app("POST", "/api/kroger/cart", {"items": [{"upc": "0001", "quantity": 1}, {"upc": "0002", "quantity": quantity}]})
    assert status == 400 and ("nothing was sent" in reply["error"] or "Not a quantity" in reply["error"])
    assert sent == []


def test_a_normal_cart_goes_through_and_names_what_was_added(app, monkeypatch):
    sent = []
    connect_kroger(monkeypatch, lambda items: sent.append(items) or (True, None))
    status, reply = app("POST", "/api/kroger/cart", {"items": [{"upc": "0001", "quantity": 2}]})
    assert status == 200 and reply["ok"] is True and reply["added_upcs"] == ["0001"]
    assert sent == [[{"upc": "0001", "quantity": 2, "modality": "PICKUP"}]]


def test_too_many_items_are_refused(app, monkeypatch):
    connect_kroger(monkeypatch, lambda items: (True, None))
    items = [{"upc": str(n), "quantity": 1} for n in range(api_server.MAX_CART_ITEMS + 1)]
    assert app("POST", "/api/kroger/cart", {"items": items})[0] == 400


def test_when_kroger_goes_quiet_mid_send_the_reply_warns_about_doubling(app, monkeypatch):
    def quiet(items):
        raise requests.Timeout("no answer")
    connect_kroger(monkeypatch, quiet)
    status, reply = app("POST", "/api/kroger/cart", {"items": [{"upc": "0001", "quantity": 1}]})
    assert status == 200 and reply["ok"] is False and reply["unsure"] is True
    assert "Check your Kroger cart before sending again" in reply["errors"][0]


def test_a_kroger_outage_on_search_is_explained_in_plain_words(app, monkeypatch):
    def down(*args, **kwargs):
        raise requests.ConnectionError("dns failure")
    monkeypatch.setattr(api_server, "get_location_id", lambda zip_code=None: None)
    monkeypatch.setattr(api_server, "search_product", down)
    status, reply = app("GET", "/api/search?q=beans")
    assert status == 502 and reply["error"] == "Kroger did not answer. Nothing was changed. Try again in a minute."


# ─── Who may call ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("host, allowed", [
    ("192.168.0.48:8099", True), ("localhost:8099", True), ("ugreen:8099", True), ("nas.local", True),
    ("box.tail1234.ts.net", True), ("evil.example.com", False), ("192.168.0.48.evil.example.com:8099", False),
])
def test_only_home_addresses_are_answered(host, allowed):
    assert api_server.host_allowed(host) is allowed


def test_a_request_under_a_foreign_name_is_turned_away(app):
    assert app("GET", "/api/health", host="evil.example.com")[0] == 403
    assert app("GET", "/api/health")[0] == 200


def test_the_kroger_sign_in_page_does_not_echo_markup_from_the_address(app, monkeypatch):
    monkeypatch.setitem(api_server.OAUTH_STATES, "known", time.time())
    address = app.base + "/api/kroger/callback?state=known&error=" + urllib.parse.quote("<script>alert(1)</script>")
    with urllib.request.urlopen(address, timeout=10) as response:
        page = response.read().decode("utf-8")
    assert "Kroger denied access" in page
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page


# ─── Import from URL: the server fetches the page, but never the home network ─

class FakeResponse:
    def __init__(self, status=200, body=b"<html>recipe</html>", location=None):
        self.status_code, self.encoding = status, "utf-8"
        self.headers = {"Location": location} if location else {}
        self._body = body

    def iter_content(self, _size):
        yield self._body


PUBLIC = lambda host: ["93.184.216.34"]


@pytest.mark.parametrize("url, addresses", [
    ("http://192.168.0.48:3005/api/day", ["192.168.0.48"]),      # another app on the NAS
    ("http://localhost/", ["127.0.0.1"]),
    ("http://10.0.0.250/v1", ["10.0.0.250"]),                    # the AI box
    ("http://sneaky.example.com/", ["192.168.0.1"]),             # a public name pointed at the router
    ("http://[::1]/", ["::1"]),
    ("https://example.com:8443/", ["93.184.216.34"]),            # odd port
    ("https://user:pw@example.com/", ["93.184.216.34"]),
    ("file:///etc/passwd", []),
    ("ftp://example.com/", ["93.184.216.34"]),
    ("not an address", []),
])
def test_addresses_that_are_not_public_web_pages_are_refused(url, addresses):
    from mealplanner import webfetch
    with pytest.raises(webfetch.FetchRefused):
        webfetch.check_address(url, resolve=lambda host: addresses)


def test_a_public_page_is_fetched_and_a_redirect_into_the_home_network_is_not_followed():
    from mealplanner import webfetch
    assert webfetch.fetch_page("https://example.com/soup", get=lambda *a, **k: FakeResponse(), resolve=PUBLIC) == "<html>recipe</html>"
    hops = iter([FakeResponse(302, location="http://192.168.0.48:8099/api/pantry")])
    with pytest.raises(webfetch.FetchRefused):
        webfetch.fetch_page("https://example.com/soup", get=lambda *a, **k: next(hops),
                            resolve=lambda host: ["192.168.0.48"] if host.startswith("192.") else ["93.184.216.34"])
    with pytest.raises(webfetch.FetchRefused):
        webfetch.fetch_page("https://example.com/big", resolve=PUBLIC,
                            get=lambda *a, **k: FakeResponse(body=b"x" * (webfetch.MAX_PAGE_BYTES + 1)))


def test_the_fetch_route_needs_the_token_and_explains_a_refusal(app):
    assert app("POST", "/api/fetch-page", {"url": "https://example.com/"}, token=None)[0] == 401
    status, reply = app("POST", "/api/fetch-page", {"url": "http://127.0.0.1/"})
    assert status == 400 and "home network" in reply["error"]


# ─── Publishing from the NAS: through GitHub's web API, with a token from .env ─

class Reply:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data or {}

    def json(self):
        return self._data


def github(tmp_path, answers):
    """A stand-in for GitHub: records each call and answers from `answers(method, path)`."""
    from mealplanner import github_publish
    env = tmp_path / ".env"
    env.write_text("KROGER_CLIENT_ID=x\nGITHUB_TOKEN=secret-token\n", encoding="utf-8")
    calls = []

    def request(method, url, headers=None, timeout=None, **kwargs):
        calls.append((method, url.split("/contents/")[1], kwargs.get("json"), headers["Authorization"]))
        return answers(method, url.split("/contents/")[1])
    return github_publish, env, calls, request


def test_files_are_written_to_github_replacing_what_is_there(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    publisher, env, calls, request = github(tmp_path, lambda method, path: (
        Reply(200, {"sha": "abc"}) if method == "GET" and path == "meal-plan.ics" else
        Reply(404) if method == "GET" else Reply(201)))
    publisher.push_files({"meal-plan.ics": b"BEGIN:VCALENDAR", "plans/plan_x.json": b"{}"}, "update", env, request)
    puts = [call for call in calls if call[0] == "PUT"]
    assert [call[1] for call in puts] == ["meal-plan.ics", "plans/plan_x.json"]
    assert puts[0][2]["sha"] == "abc" and "sha" not in puts[1][2]            # replace the old one, create the new one
    assert puts[0][2]["branch"] == "main" and puts[0][2]["content"] == "QkVHSU46VkNBTEVOREFS"
    assert all(call[3] == "Bearer secret-token" for call in calls)


@pytest.mark.parametrize("status, words", [(401, "did not accept the access token"), (403, "Contents: Read and write"),
                                           (404, "Contents: Read and write"), (500, "error (500)")])
def test_a_refusal_from_github_is_explained_without_showing_the_token(tmp_path, monkeypatch, status, words):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    publisher, env, _calls, request = github(tmp_path, lambda method, path: Reply(404) if method == "GET" else Reply(status))
    with pytest.raises(publisher.PublishFailed) as failed:
        publisher.push_files({"meal-plan.ics": b"x"}, "update", env, request)
    assert words in str(failed.value) and "secret-token" not in str(failed.value)


def test_a_file_changed_in_between_is_looked_up_again_once(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    replies = iter([Reply(200, {"sha": "old"}), Reply(409), Reply(200, {"sha": "new"}), Reply(200)])
    publisher, env, calls, request = github(tmp_path, lambda method, path: next(replies))
    publisher.push_files({"meal-plan.ics": b"x"}, "update", env, request)
    assert [call[2]["sha"] for call in calls if call[0] == "PUT"] == ["old", "new"]


def test_github_out_of_reach_is_said_plainly(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    publisher, env, _calls, _request = github(tmp_path, None)

    def unreachable(*args, **kwargs):
        raise requests.ConnectionError("no route")
    with pytest.raises(publisher.PublishFailed, match="could not be reached"):
        publisher.push_files({"meal-plan.ics": b"x"}, "update", env, unreachable)


def test_without_a_token_nothing_is_sent(tmp_path, monkeypatch):
    from mealplanner import github_publish
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert github_publish.configured(tmp_path / ".env") is False
    with pytest.raises(github_publish.PublishFailed):
        github_publish.push_files({"a": b"x"}, "m", tmp_path / ".env", request=lambda *a, **k: pytest.fail("called GitHub"))


def test_publish_with_a_token_sends_both_files_and_reports_success(app, monkeypatch):
    sent = {}
    (app.folder / ".env").write_text("GITHUB_TOKEN=secret-token\n", encoding="utf-8")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(api_server.github_publish, "push_files",
                        lambda files, message, env_file: sent.update(files))
    status, reply = app("POST", "/api/publish", {"plan": {"2026-12-14-dinner": "Chili"}, "week_start": "2026-12-14"})
    assert status == 200 and reply["pushed"] is True and "Skylight will update" in reply["message"]
    assert sorted(sent) == ["meal-plan.ics", "plans/" + reply["plan_file"]]
    assert b"20261214T183000" in sent["meal-plan.ics"]
    assert "secret-token" not in json.dumps(reply)


def test_publish_passes_on_why_github_refused(app, monkeypatch):
    (app.folder / ".env").write_text("GITHUB_TOKEN=secret-token\n", encoding="utf-8")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def refuse(files, message, env_file):
        raise api_server.github_publish.PublishFailed("GitHub did not accept the access token.")
    monkeypatch.setattr(api_server.github_publish, "push_files", refuse)
    reply = app("POST", "/api/publish", {"plan": {"2026-12-14-dinner": "Chili"}, "week_start": "2026-12-14"})[1]
    assert reply["pushed"] is False and "did not accept the access token" in reply["message"]


# ─── The weekly job leaves a week the household published alone ───────────────

def test_the_weekly_job_keeps_a_week_published_from_the_app():
    from datetime import date
    from mealplanner import planstate
    sunday = date(2026, 12, 20)
    published = {"created": "2026-12-19T10:00:00", "week_start": "2026-12-21", "days": [{"date": "2026-12-21", "meals": {}}]}
    assert planstate.household_week_is_set(published, sunday) is True
    assert planstate.household_week_is_set({**published, "week_start": "2026-12-14"}, sunday) is False   # that week is over
    assert planstate.household_week_is_set({**published, "strategy": "smart"}, sunday) is False          # the job's own plan
    assert planstate.household_week_is_set(None, sunday) is False
