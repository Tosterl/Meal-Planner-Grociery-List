"""Sending the calendar to GitHub without git, for the copy that runs on the NAS.

Skylight reads the calendar from the repository's GitHub Pages site. The NAS
copy has no git and no clone of the repository, so it writes the files through
GitHub's web API instead, using an access token kept in the app's ".env":

    GITHUB_TOKEN=...      a fine-grained token for this one repository, "Contents: Read and write"
    GITHUB_REPO=Tosterl/Meal-Planner-Grociery-List     (optional, this is the default)
    GITHUB_BRANCH=main                                  (optional, this is the default)

The token is read when needed and is never printed or returned.
"""

import base64
import os
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "Tosterl/Meal-Planner-Grociery-List"
DEFAULT_BRANCH = "main"
API = "https://api.github.com"
TIMEOUT_SECONDS = 20


class PublishFailed(Exception):
    """The files did not reach GitHub; the message is plain words for the user."""


def setting(name: str, env_file: Path = None) -> str:
    """A setting from the environment, else from the app's .env file, else ""."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    try:
        with open(env_file or BASE_DIR / ".env", encoding="utf-8") as f:
            for line in f:
                key, _, rest = line.strip().partition("=")
                if key.strip() == name:
                    return rest.strip().strip("\"'")
    except OSError:
        pass
    return ""


def configured(env_file: Path = None) -> bool:
    return bool(setting("GITHUB_TOKEN", env_file))


def _explain(status: int) -> str:
    if status == 401:
        return "GitHub did not accept the access token. It may have expired or been typed wrongly."
    if status in (403, 404):
        return ("GitHub would not let the token change that repository. "
                "The token needs \"Contents: Read and write\" for it.")
    return f"GitHub answered with an error ({status})."


def push_files(files: dict, message: str, env_file: Path = None, request=requests.request) -> None:
    """Write {path in the repository: bytes} to GitHub, one commit per file.

    Raises PublishFailed with the reason when any file does not arrive.
    """
    token = setting("GITHUB_TOKEN", env_file)
    if not token:
        raise PublishFailed("No GitHub access is set up for this copy of the app.")
    repo = setting("GITHUB_REPO", env_file) or DEFAULT_REPO
    branch = setting("GITHUB_BRANCH", env_file) or DEFAULT_BRANCH
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "meal-planner"}

    def call(method, path, **kwargs):
        try:
            return request(method, f"{API}/repos/{repo}/contents/{path}", headers=headers,
                           timeout=TIMEOUT_SECONDS, **kwargs)
        except requests.RequestException:
            raise PublishFailed("GitHub could not be reached.")

    for path, content in files.items():
        for attempt in (1, 2):
            # A file that is already there can only be replaced by naming its current version.
            existing = call("GET", path, params={"ref": branch})
            if existing.status_code not in (200, 404):
                raise PublishFailed(_explain(existing.status_code))
            body = {"message": message, "branch": branch, "content": base64.b64encode(content).decode("ascii")}
            if existing.status_code == 200:
                body["sha"] = existing.json().get("sha")
            saved = call("PUT", path, json=body)
            if saved.status_code in (200, 201):
                break
            # 409: the weekly job or another publish changed the file in between; look again once.
            if saved.status_code != 409 or attempt == 2:
                raise PublishFailed(_explain(saved.status_code))
