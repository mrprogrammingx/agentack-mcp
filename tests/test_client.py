import asyncio
import json

import httpx
import pytest
import respx

from agentack_mcp.client import (
    AgenTackAPIError,
    AgenTackClient,
    AgenTackNetworkError,
    ConfigError,
    Site,
)

API_URL = "http://agentack.test"
API_KEY = "ap_test_secret_key_123"
FILES = [{"path": "index.html", "content": "<h1>Hi</h1>", "encoding": "utf8"}]


def client() -> AgenTackClient:
    return AgenTackClient(api_url=API_URL, api_key=API_KEY)


@respx.mock
def test_create_site_success_sends_contract():
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(201, json={"id": "s_1", "slug": "abc", "url": "http://x/abc/", "version": 1})
    )

    site = asyncio.run(client().create_site(FILES))

    assert site == Site(id="s_1", slug="abc", url="http://x/abc/", version=1)
    request = route.calls.last.request
    assert request.url.path == "/v1/sites"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {"files": FILES}


@respx.mock
def test_create_site_api_error_is_passed_through():
    respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            422, json={"error": {"code": "index_missing", "message": "index.html is required at the root"}}
        )
    )

    with pytest.raises(AgenTackAPIError) as info:
        asyncio.run(client().create_site(FILES))

    assert info.value.code == "index_missing"
    assert info.value.status_code == 422
    assert str(info.value) == "index_missing: index.html is required at the root"


@respx.mock
def test_create_site_non_json_error():
    respx.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(502, text="<html>Bad Gateway</html>"))

    with pytest.raises(AgenTackAPIError) as info:
        asyncio.run(client().create_site(FILES))

    assert info.value.code == "http_502"
    assert f"POST {API_URL}/v1/sites" in info.value.message
    assert f"AGENTACK_API_URL ({API_URL})" in info.value.message


@respx.mock
def test_create_site_timeout():
    respx.post(f"{API_URL}/v1/sites").mock(side_effect=httpx.ReadTimeout("timed out"))

    with pytest.raises(AgenTackNetworkError, match=f"timeout: .*{API_URL}"):
        asyncio.run(client().create_site(FILES))


@respx.mock
def test_create_site_connection_error():
    respx.post(f"{API_URL}/v1/sites").mock(side_effect=httpx.ConnectError("refused"))

    with pytest.raises(AgenTackNetworkError, match=f"could not reach .*{API_URL}"):
        asyncio.run(client().create_site(FILES))


def test_from_env_missing_vars(monkeypatch):
    monkeypatch.delenv("AGENTACK_API_URL", raising=False)
    monkeypatch.delenv("AGENTACK_API_KEY", raising=False)

    with pytest.raises(ConfigError, match="AGENTACK_API_URL, AGENTACK_API_KEY"):
        AgenTackClient.from_env()


def test_from_env_strips_trailing_slash(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_URL", API_URL + "/")
    monkeypatch.setenv("AGENTACK_API_KEY", API_KEY)

    c = AgenTackClient.from_env()

    assert c.api_url == API_URL
    assert c.timeout == 30.0
    assert API_KEY not in repr(c)


def test_from_env_reads_the_names_from_before_the_rename(monkeypatch):
    monkeypatch.delenv("AGENTACK_API_URL", raising=False)
    monkeypatch.delenv("AGENTACK_API_KEY", raising=False)
    monkeypatch.setenv("AGENTPAGES_API_URL", API_URL)
    monkeypatch.setenv("AGENTPAGES_API_KEY", API_KEY)

    c = AgenTackClient.from_env()

    assert (c.api_url, c.api_key) == (API_URL, API_KEY)


@respx.mock
def test_get_account_returns_the_body():
    body = {"kind": "standard", "sites": {"used": 1, "limit": 10}, "updates": {"used": 2, "limit": None}}
    route = respx.get(f"{API_URL}/v1/account").mock(return_value=httpx.Response(200, json=body))

    assert asyncio.run(client().get_account()) == body
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {API_KEY}"


@respx.mock
def test_get_account_errors():
    respx.get(f"{API_URL}/v1/account").mock(
        return_value=httpx.Response(401, json={"error": {"code": "key_expired", "message": "expired"}})
    )
    with pytest.raises(AgenTackAPIError) as info:
        asyncio.run(client().get_account())
    assert (info.value.code, info.value.status_code) == ("key_expired", 401)

    respx.get(f"{API_URL}/v1/account").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(AgenTackNetworkError):
        asyncio.run(client().get_account())
