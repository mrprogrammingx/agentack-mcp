"""A thin HTTP client for the AgentPages API.

This module has no MCP code, so it can be reused and tested on its own. It does no
validation of its own: the AgentPages API is the single source of truth for what a
valid site is, and its errors are passed through as `AgentPagesAPIError`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_TIMEOUT = 30.0

API_URL_ENV = "AGENTPAGES_API_URL"
API_KEY_ENV = "AGENTPAGES_API_KEY"


class AgentPagesError(Exception):
    """Base class for every error this client raises."""


class ConfigError(AgentPagesError):
    """A required environment variable is missing."""


class AgentPagesAPIError(AgentPagesError):
    """The API answered with an error body: `{"error": {"code": ..., "message": ...}}`."""

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status_code = status_code


class AgentPagesNetworkError(AgentPagesError):
    """The API could not be reached, or did not answer in time."""


@dataclass(frozen=True)
class Site:
    id: str
    slug: str
    url: str
    version: int


@dataclass(frozen=True)
class AgentPagesClient:
    api_url: str
    api_key: str
    timeout: float = DEFAULT_TIMEOUT

    def __repr__(self) -> str:  # never show the key, even in a traceback
        return f"AgentPagesClient(api_url={self.api_url!r}, api_key='***', timeout={self.timeout!r})"

    @classmethod
    def from_env(cls, timeout: float = DEFAULT_TIMEOUT) -> AgentPagesClient:
        """Build a client from AGENTPAGES_API_URL and AGENTPAGES_API_KEY."""
        api_url = os.environ.get(API_URL_ENV, "").strip()
        api_key = os.environ.get(API_KEY_ENV, "").strip()
        missing = [name for name, value in ((API_URL_ENV, api_url), (API_KEY_ENV, api_key)) if not value]
        if missing:
            raise ConfigError(
                f"missing environment variable(s): {', '.join(missing)}. "
                "Set them in the MCP server's configuration and restart it."
            )
        return cls(api_url=api_url.rstrip("/"), api_key=api_key, timeout=timeout)

    @classmethod
    def from_env_with_key(cls, api_key: str, timeout: float = DEFAULT_TIMEOUT) -> AgentPagesClient:
        """Build a client from AGENTPAGES_API_URL and a key supplied by the caller (not the environment)."""
        api_url = os.environ.get(API_URL_ENV, "").strip()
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
            raise AgentPagesNetworkError(
                f"timeout: AgentPages API at {self.api_url} did not answer within {self.timeout:g} s"
            ) from exc
        except httpx.HTTPError as exc:
            raise AgentPagesNetworkError(
                f"network_error: could not reach AgentPages API at {self.api_url} ({type(exc).__name__})"
            ) from exc

        if response.status_code == 201:
            body = response.json()
            return Site(id=body["id"], slug=body["slug"], url=body["url"], version=body["version"])
        raise _api_error(response, self.api_url)


def _api_error(response: httpx.Response, api_url: str) -> AgentPagesAPIError:
    try:
        error = response.json()["error"]
        return AgentPagesAPIError(str(error["code"]), str(error["message"]), response.status_code)
    except (ValueError, KeyError, TypeError):
        # Not an AgentPages error body (e.g. a proxy page or another app on that port):
        # name the URL tried, since a wrong AGENTPAGES_API_URL is the usual cause.
        return AgentPagesAPIError(
            f"http_{response.status_code}",
            f"unexpected response from {response.request.method} {response.request.url} "
            f"({response.reason_phrase or 'no reason'}); is AGENTPAGES_API_URL ({api_url}) "
            "the AgentPages API base URL?",
            response.status_code,
        )


# Sign-in (HTTP mode with OAuth): the AgentPages internal key endpoint, and a key check.


class AccountKeyError(AgentPagesError):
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
