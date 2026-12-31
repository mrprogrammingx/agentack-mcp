"""A thin HTTP client for the AgenTack API.

This module has no MCP code, so it can be reused and tested on its own. It does no
validation of its own: the AgenTack API is the single source of truth for what a
valid site is, and its errors are passed through as `AgenTackAPIError`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from agentack_mcp.env import getenv

DEFAULT_TIMEOUT = 30.0

API_URL_ENV = "AGENTACK_API_URL"
API_KEY_ENV = "AGENTACK_API_KEY"

MAX_APP_NAME = 64


def clean_app_name(name: object) -> str | None:
    """An AI app's self-reported name (untrusted text) as a header value: printable ASCII
    only, single spaces, at most MAX_APP_NAME characters. None when nothing is left."""
    if not isinstance(name, str):
        return None
    printable = "".join(c if " " <= c <= "~" else " " for c in name)
    return " ".join(printable.split())[:MAX_APP_NAME].rstrip() or None


def api_headers(bearer: str, app: str | None = None) -> dict[str, str]:
    """The headers of every AgenTack API request. X-AgenTack-Via records that the request
    came through this MCP server; X-AgenTack-App names the AI app, only when known."""
    headers = {"Authorization": f"Bearer {bearer}", "X-AgenTack-Via": "mcp"}
    if name := clean_app_name(app):
        headers["X-AgenTack-App"] = name
    return headers


class AgenTackError(Exception):
    """Base class for every error this client raises."""


class ConfigError(AgenTackError):
    """A required environment variable is missing."""


class AgenTackAPIError(AgenTackError):
    """The API answered with an error body: `{"error": {"code": ..., "message": ...}}`."""

    def __init__(self, code: str, message: str, status_code: int, retry_after: str | None = None) -> None:
        text = f"{code}: {message}"
        if retry_after:
            text += f" (Retry-After: {retry_after} seconds)"
        super().__init__(text)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after


class AgenTackNetworkError(AgenTackError):
    """The API could not be reached, or did not answer in time."""


class AgenTackTimeoutError(AgenTackNetworkError):
    """The API did not answer in time. A write may still have happened."""


@dataclass(frozen=True)
class Site:
    id: str
    slug: str
    url: str
    version: int


@dataclass(frozen=True)
class AgenTackClient:
    api_url: str
    api_key: str
    timeout: float = DEFAULT_TIMEOUT
    app: str | None = None  # the connected AI app's name, when known

    def __repr__(self) -> str:  # never show the key, even in a traceback
        return f"AgenTackClient(api_url={self.api_url!r}, api_key='***', timeout={self.timeout!r})"

    @classmethod
    def from_env(cls, timeout: float = DEFAULT_TIMEOUT, app: str | None = None) -> AgenTackClient:
        """Build a client from AGENTACK_API_URL and AGENTACK_API_KEY."""
        api_url = getenv(API_URL_ENV)
        api_key = getenv(API_KEY_ENV)
        missing = [name for name, value in ((API_URL_ENV, api_url), (API_KEY_ENV, api_key)) if not value]
        if missing:
            raise ConfigError(
                f"missing environment variable(s): {', '.join(missing)}. "
                "Set them in the MCP server's configuration and restart it."
            )
        return cls(api_url=api_url.rstrip("/"), api_key=api_key, timeout=timeout, app=app)

    @classmethod
    def from_env_with_key(
        cls, api_key: str, timeout: float = DEFAULT_TIMEOUT, app: str | None = None
    ) -> AgenTackClient:
        """Build a client from AGENTACK_API_URL and a key supplied by the caller (not the environment)."""
        api_url = getenv(API_URL_ENV)
        if not api_url:
            raise ConfigError(f"the server is misconfigured: {API_URL_ENV} is not set.")
        return cls(api_url=api_url.rstrip("/"), api_key=api_key, timeout=timeout, app=app)

    async def _request(self, method: str, path: str, json: dict[str, Any] | None = None) -> httpx.Response:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as http:
                return await http.request(
                    method,
                    f"{self.api_url}{path}",
                    headers=api_headers(self.api_key, self.app),
                    json=json,
                )
        except httpx.TimeoutException as exc:
            raise AgenTackTimeoutError(
                f"timeout: AgenTack API at {self.api_url} did not answer within {self.timeout:g} s"
            ) from exc
        except httpx.HTTPError as exc:
            raise AgenTackNetworkError(
                f"network_error: could not reach AgenTack API at {self.api_url} ({type(exc).__name__})"
            ) from exc

    async def _json_object(self, method: str, path: str, ok: int, json: dict[str, Any] | None = None) -> dict[str, Any]:
        """The JSON object of a `ok` answer; any other status is the API's error."""
        response = await self._request(method, path, json)
        if response.status_code != ok:
            raise _api_error(response, self.api_url)
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            return body
        raise AgenTackAPIError("bad_response", f"{method} {path} did not return a JSON object", response.status_code)

    async def create_site(self, files: list[dict[str, Any]], name: str | None = None) -> Site:
        """POST /v1/sites with the given files (and `name`, only when one is given) and
        return the new site. Without a name, AgenTack picks one."""
        payload: dict[str, Any] = {"files": files}
        if name:
            payload["name"] = name
        return _site(await self._json_object("POST", "/v1/sites", 201, payload), "POST /v1/sites")

    async def check_name(self, name: str) -> dict[str, Any]:
        """GET /v1/names/{name}: {"name", "available"} and, when it isn't, a "suggestion"."""
        return await self._json_object("GET", f"/v1/names/{quote(name, safe='')}", 200)

    async def list_sites(self) -> list[dict[str, Any]]:
        """GET /v1/sites: this key's sites, each with at least "id", "slug" and "url"."""
        body = await self._json_object("GET", "/v1/sites", 200)
        sites = body.get("sites")
        if not isinstance(sites, list):
            raise AgenTackAPIError("bad_response", "GET /v1/sites did not return a sites list", 200)
        return [s for s in sites if isinstance(s, dict)]

    async def rename_site(self, site_id: str, name: str) -> Site:
        """PATCH /v1/sites/{id} with {"name": name}: the renamed site, with its new url."""
        path = f"/v1/sites/{quote(site_id, safe='')}"
        return _site(await self._json_object("PATCH", path, 200, {"name": name}), f"PATCH {path}")

    async def get_site(self, site_id: str) -> dict[str, Any]:
        """GET /v1/sites/{id}: the site's id, slug, url, version, times and its files as
        {"path", "size"} (no contents)."""
        return await self._json_object("GET", f"/v1/sites/{quote(site_id, safe='')}", 200)

    async def replace_site(self, site_id: str, files: list[dict[str, Any]]) -> Site:
        """PUT /v1/sites/{id} with every file of the new version: the updated site."""
        path = f"/v1/sites/{quote(site_id, safe='')}"
        return _site(await self._json_object("PUT", path, 200, {"files": files}), f"PUT {path}")

    async def delete_site(self, site_id: str) -> None:
        """DELETE /v1/sites/{id}: 204 when the site is gone."""
        response = await self._request("DELETE", f"/v1/sites/{quote(site_id, safe='')}")
        if response.status_code != 204:
            raise _api_error(response, self.api_url)

    async def get_account(self) -> dict[str, Any]:
        """GET /v1/account: the key's kind, usage and limits, as the API sends them."""
        return await self._json_object("GET", "/v1/account", 200)


def _site(body: dict[str, Any], what: str) -> Site:
    """A site from the API's answer. Its url is always the API's: never built from the slug,
    which is either an old 16-character id or a chosen name."""
    try:
        return Site(id=str(body["id"]), slug=str(body["slug"]), url=str(body["url"]), version=int(body["version"]))
    except (KeyError, TypeError, ValueError):
        raise AgenTackAPIError("bad_response", f"{what} did not return id, slug, url and version", 200) from None


# GET /v1/account, in words. Every number comes from the API; nothing is hard-coded here.

_KIND_LABELS = {"trial": "Trial key", "kept": "Kept free key", "standard": "Standard key"}


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _usage(name: str, block: Any) -> str | None:
    if not isinstance(block, dict):
        return None
    used, limit = _count(block.get("used")), _count(block.get("limit"))
    if used is None:
        return None
    if limit is None:
        return f"{used} {name} used (no limit)"
    return f"{used} of {limit} {name} used"


def _bytes(value: Any) -> str | None:
    n = _count(value)
    if n is None:
        return None
    if n >= 1024 * 1024 and n % (1024 * 1024) == 0:
        return f"{n // (1024 * 1024)} MiB"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024} KiB"
    return f"{n} bytes"


def _has_trial_rules(account: dict[str, Any]) -> bool:
    uploads = account.get("uploads")
    return isinstance(uploads, dict) and isinstance(uploads.get("file_types"), list)


def account_summary(account: dict[str, Any]) -> str:
    """A short plain-text summary of GET /v1/account for the model."""
    kind = account.get("kind")
    label = _KIND_LABELS.get(kind, f"{kind} key" if isinstance(kind, str) and kind else "Key")
    usage = [u for u in (_usage("sites", account.get("sites")), _usage("updates", account.get("updates"))) if u]
    first = f"{label}: {', '.join(usage)}." if usage else f"{label}."
    if isinstance(account.get("expires_at"), str) and account["expires_at"]:
        first += f" Expires at {account['expires_at']}."
    lines = [first]

    uploads = account.get("uploads") if isinstance(account.get("uploads"), dict) else {}
    limits = []
    if _count(uploads.get("max_files")) is not None:
        limits.append(f"at most {uploads['max_files']} files per site")
    if (per_file := _bytes(uploads.get("max_file_bytes"))) is not None:
        limits.append(f"{per_file} per file")
    if (per_site := _bytes(uploads.get("max_site_bytes"))) is not None:
        limits.append(f"{per_site} per site")
    if limits:
        lines.append(f"Upload limits: {', '.join(limits)}.")
    if _has_trial_rules(account):
        types = ", ".join(str(t) for t in uploads["file_types"])
        rules = f"Trial rules apply (no scripts; allowed file types: {types})."
        if isinstance(uploads.get("rules"), str) and uploads["rules"]:
            rules += f" Rules: {uploads['rules']}"
        lines.append(rules)
    if isinstance(account.get("next_step"), str) and account["next_step"]:
        lines.append(account["next_step"])
    return "\n".join(lines)


def account_limits_line(account: dict[str, Any]) -> str | None:
    """One sentence for the signed-in page, or None when the answer has no site limit."""
    sites = account.get("sites")
    limit = _count(sites.get("limit")) if isinstance(sites, dict) else None
    if limit is None:
        return None
    noun = "site" if limit == 1 else "sites"
    line = f"Your account can have up to {limit} {noun}"
    line += " (free-account rules apply)." if _has_trial_rules(account) else "."
    return line + " Ask your AI app for your AgenTack account status anytime."


def _api_error(response: httpx.Response, api_url: str) -> AgenTackAPIError:
    try:
        error = response.json()["error"]
        retry_after = response.headers.get("Retry-After", "").strip() or None
        return AgenTackAPIError(str(error["code"]), str(error["message"]), response.status_code, retry_after)
    except (ValueError, KeyError, TypeError):
        # Not an AgenTack error body (e.g. a proxy page or another app on that port):
        # name the URL tried, since a wrong AGENTACK_API_URL is the usual cause.
        return AgenTackAPIError(
            f"http_{response.status_code}",
            f"unexpected response from {response.request.method} {response.request.url} "
            f"({response.reason_phrase or 'no reason'}); is AGENTACK_API_URL ({api_url}) "
            "the AgenTack API base URL?",
            response.status_code,
        )


# Sign-in (HTTP mode with OAuth): the AgenTack internal key endpoint, and a key check.


class AccountKeyError(AgenTackError):
    """The internal key endpoint refused or failed. `code` is the API's error code, or
    network_error / http_<status>; the message never holds the email or a key."""

    def __init__(self, code: str, status_code: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


MAX_KEY_CLIENT = 200  # the API refuses longer values (422); it cleans further itself


def key_request_body(email: str, client: str | None) -> dict[str, str]:
    """The JSON body for the key request. `client` (the app's name, for AgenTack's admin
    stats) is left out unless it has text; it is untrusted, so it is only trimmed and cut."""
    body = {"email": email}
    name = client.strip()[:MAX_KEY_CLIENT] if isinstance(client, str) else ""
    if name:
        body["client"] = name
    return body


async def request_account_key(
    internal_url: str, secret: str, email: str, client: str | None = None, timeout: float = DEFAULT_TIMEOUT
) -> str:
    """POST /internal/v1/accounts/key: the verified email's kept (or standard) key, new or
    rotated. Only reachable on the Docker network, with the internal secret. `client` is the
    name of the app the person signs in through (see key_request_body)."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            response = await http.post(
                f"{internal_url}/internal/v1/accounts/key",
                headers=api_headers(secret, client),
                json=key_request_body(email, client),
            )
    except httpx.HTTPError:
        raise AccountKeyError("network_error") from None
    if response.status_code in (200, 201):
        try:
            key = response.json()["key"]
        except (ValueError, KeyError, TypeError):
            raise AccountKeyError("bad_response", response.status_code) from None
        if isinstance(key, str) and key.startswith("ap_"):
            return key
        raise AccountKeyError("bad_response", response.status_code)
    try:
        code = str(response.json()["error"]["code"])
    except (ValueError, KeyError, TypeError):
        code = f"http_{response.status_code}"
    raise AccountKeyError(code, response.status_code)


async def key_is_valid(api_url: str, key: str, timeout: float = 10.0, app: str | None = None) -> bool | None:
    """GET /v1/sites with the key: True (200), False (401: unknown, revoked or expired), or
    None when the answer says nothing about the key (network error, 5xx, ...)."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            response = await http.get(f"{api_url}/v1/sites", headers=api_headers(key, app))
    except httpx.HTTPError:
        return None
    if response.status_code == 200:
        return True
    if response.status_code == 401:
        return False
    return None
