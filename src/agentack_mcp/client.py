"""A thin HTTP client for the AgenTack API.

This module has no MCP code, so it can be reused and tested on its own. It does no
validation of its own: the AgenTack API is the single source of truth for what a
valid site is, and its errors are passed through as `AgenTackAPIError`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

from agentack_mcp.env import getenv

DEFAULT_TIMEOUT = 30.0

API_URL_ENV = "AGENTACK_API_URL"
API_KEY_ENV = "AGENTACK_API_KEY"


class AgenTackError(Exception):
    """Base class for every error this client raises."""


class ConfigError(AgenTackError):
    """A required environment variable is missing."""


class AgenTackAPIError(AgenTackError):
    """The API answered with an error body: `{"error": {"code": ..., "message": ...}}`."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status_code = status_code


class AgenTackNetworkError(AgenTackError):
    """The API could not be reached, or did not answer in time."""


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

    def __repr__(self) -> str:  # never show the key, even in a traceback
        return f"AgenTackClient(api_url={self.api_url!r}, api_key='***', timeout={self.timeout!r})"

    @classmethod
    def from_env(cls, timeout: float = DEFAULT_TIMEOUT) -> AgenTackClient:
        """Build a client from AGENTACK_API_URL and AGENTACK_API_KEY."""
        api_url = getenv(API_URL_ENV)
        api_key = getenv(API_KEY_ENV)
        missing = [name for name, value in ((API_URL_ENV, api_url), (API_KEY_ENV, api_key)) if not value]
        if missing:
            raise ConfigError(
                f"missing environment variable(s): {', '.join(missing)}. "
                "Set them in the MCP server's configuration and restart it."
            )
        return cls(api_url=api_url.rstrip("/"), api_key=api_key, timeout=timeout)

    @classmethod
    def from_env_with_key(cls, api_key: str, timeout: float = DEFAULT_TIMEOUT) -> AgenTackClient:
        """Build a client from AGENTACK_API_URL and a key supplied by the caller (not the environment)."""
        api_url = getenv(API_URL_ENV)
        if not api_url:
            raise ConfigError(f"the server is misconfigured: {API_URL_ENV} is not set.")
        return cls(api_url=api_url.rstrip("/"), api_key=api_key, timeout=timeout)

    async def create_site(self, files: list[dict[str, Any]]) -> Site:
        """POST /v1/sites with the given files and return the new site."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as http:
                response = await http.post(
                    f"{self.api_url}/v1/sites",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={"files": files},
                )
        except httpx.TimeoutException as exc:
            raise AgenTackNetworkError(
                f"timeout: AgenTack API at {self.api_url} did not answer within {self.timeout:g} s"
            ) from exc
        except httpx.HTTPError as exc:
            raise AgenTackNetworkError(
                f"network_error: could not reach AgenTack API at {self.api_url} ({type(exc).__name__})"
            ) from exc

        if response.status_code == 201:
            body = response.json()
            return Site(id=body["id"], slug=body["slug"], url=body["url"], version=body["version"])
        raise _api_error(response, self.api_url)

    async def get_account(self) -> dict[str, Any]:
        """GET /v1/account: the key's kind, usage and limits, as the API sends them."""
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as http:
                response = await http.get(
                    f"{self.api_url}/v1/account", headers={"Authorization": f"Bearer {self.api_key}"}
                )
        except httpx.TimeoutException as exc:
            raise AgenTackNetworkError(
                f"timeout: AgenTack API at {self.api_url} did not answer within {self.timeout:g} s"
            ) from exc
        except httpx.HTTPError as exc:
            raise AgenTackNetworkError(
                f"network_error: could not reach AgenTack API at {self.api_url} ({type(exc).__name__})"
            ) from exc

        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                return body
            raise AgenTackAPIError("bad_response", "GET /v1/account did not return a JSON object", response.status_code)
        raise _api_error(response, self.api_url)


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
    line = f"This key can publish up to {limit} {noun}"
    line += " (trial rules apply)." if _has_trial_rules(account) else "."
    return line + " Ask the account tool anytime."


def _api_error(response: httpx.Response, api_url: str) -> AgenTackAPIError:
    try:
        error = response.json()["error"]
        return AgenTackAPIError(str(error["code"]), str(error["message"]), response.status_code)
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


async def request_account_key(internal_url: str, secret: str, email: str, timeout: float = DEFAULT_TIMEOUT) -> str:
    """POST /internal/v1/accounts/key: the verified email's kept (or standard) key, new or
    rotated. Only reachable on the Docker network, with the internal secret."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            response = await http.post(
                f"{internal_url}/internal/v1/accounts/key",
                headers={"Authorization": f"Bearer {secret}"},
                json={"email": email},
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


async def key_is_valid(api_url: str, key: str, timeout: float = 10.0) -> bool | None:
    """GET /v1/sites with the key: True (200), False (401: unknown, revoked or expired), or
    None when the answer says nothing about the key (network error, 5xx, ...)."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            response = await http.get(f"{api_url}/v1/sites", headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError:
        return None
    if response.status_code == 200:
        return True
    if response.status_code == 401:
        return False
    return None
