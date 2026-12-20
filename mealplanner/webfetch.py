"""Fetching a recipe page for "Import from URL", from the server itself.

The page used to send every address through a public relay site, which then
saw each recipe the household imported. The server now fetches the page.

Because it fetches an address someone typed, it must not be turned on the
home network: only ordinary web addresses are allowed, the name must resolve
to a public address, and every redirect is checked the same way.
"""

import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import requests

MAX_PAGE_BYTES = 3_000_000
MAX_REDIRECTS = 5
TIMEOUT_SECONDS = 12
USER_AGENT = "Mozilla/5.0 (compatible; MealPlanner recipe import)"


class FetchRefused(ValueError):
    """The address may not be fetched, or the page could not be read; the message is shown to the user."""


def _resolve(host: str) -> list:
    try:
        return [info[4][0] for info in socket.getaddrinfo(host, None)]
    except socket.gaierror:
        raise FetchRefused("That web address could not be found")


def check_address(url: str, resolve=_resolve) -> str:
    """The address, if it is an ordinary public web page. Raises FetchRefused otherwise."""
    parsed = urlparse(str(url).strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise FetchRefused("Enter a web address that starts with http:// or https://")
    if parsed.username or parsed.password:
        raise FetchRefused("Addresses with a user name or password in them are not fetched")
    if parsed.port not in (None, 80, 443):
        raise FetchRefused("Only ordinary web addresses are fetched")
    for address in resolve(parsed.hostname):
        ip = ipaddress.ip_address(address.split("%")[0])
        if not ip.is_global:
            raise FetchRefused("Only pages on the public web are fetched, not addresses on the home network")
    return parsed.geturl()


def fetch_page(url: str, get=requests.get, resolve=_resolve) -> str:
    """The HTML of a public web page, following redirects safely."""
    address = check_address(url, resolve)
    for _hop in range(MAX_REDIRECTS + 1):
        try:
            response = get(address, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT_SECONDS,
                           allow_redirects=False, stream=True)
        except requests.RequestException:
            raise FetchRefused("That site did not answer")
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
            address = check_address(urljoin(address, response.headers["Location"]), resolve)
            continue
        if response.status_code != 200:
            raise FetchRefused(f"That site answered with an error ({response.status_code})")
        body = b""
        for chunk in response.iter_content(65536):
            body += chunk
            if len(body) > MAX_PAGE_BYTES:
                raise FetchRefused("That page is too large to import")
        return body.decode(response.encoding or "utf-8", errors="replace")
    raise FetchRefused("That address redirects too many times")
