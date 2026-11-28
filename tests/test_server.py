"""Tests through a real in-process MCP client, so they see what a model would see."""

import asyncio
import json

import httpx
import pytest
import respx
from mcp import Client

from agentpages_mcp.server import mcp

API_URL = "http://agentpages.test"
API_KEY = "ap_test_secret_key_123"
FILES = [{"path": "index.html", "content": "<h1>Hi</h1>", "encoding": "utf8"}]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AGENTPAGES_API_URL", API_URL)
    monkeypatch.setenv("AGENTPAGES_API_KEY", API_KEY)


def call(arguments: dict):
    async def run():
        async with Client(mcp) as client:
            result = await client.call_tool("create_website", arguments)
        text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
        return result, text

    return asyncio.run(run())


def assert_no_key(result, text):
    assert API_KEY not in text
    assert API_KEY not in result.model_dump_json()


def test_tool_is_listed_with_limits_and_sandbox_rules():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = asyncio.run(run()).tools
    assert [t.name for t in tools] == ["create_website"]
    description = tools[0].description
    for needle in ("index.html", "100 files", "1 MiB", "5 MiB", "10 sites", "webp", "ES modules", "localStorage"):
        assert needle in description


@respx.mock
def test_success_returns_url_id_slug_version(env):
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            201, json={"id": "s_1", "slug": "coffee", "url": "http://localhost:8001/coffee/", "version": 1}
        )
    )

    result, text = call({"files": FILES})

    assert not result.is_error
    assert "http://localhost:8001/coffee/" in text
    assert "id: s_1" in text and "slug: coffee" in text and "version: 1" in text
    request = route.calls.last.request
    assert request.url.path == "/v1/sites"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert json.loads(request.content) == {"files": FILES}
    assert_no_key(result, text)


@respx.mock
def test_encoding_defaults_to_utf8(env):
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(201, json={"id": "s", "slug": "s", "url": "u", "version": 1})
    )

    call({"files": [{"path": "index.html", "content": "<p>x</p>"}]})

    assert json.loads(route.calls.last.request.content)["files"][0]["encoding"] == "utf8"


@respx.mock
def test_index_missing_is_a_tool_error(env):
    respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            422, json={"error": {"code": "index_missing", "message": "index.html is required at the root"}}
        )
    )

    result, text = call({"files": [{"path": "about.html", "content": "<p>x</p>"}]})

    assert result.is_error
    assert text == "index_missing: index.html is required at the root"
    assert_no_key(result, text)


@respx.mock
def test_unauthorized_is_a_tool_error(env):
    respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(401, json={"error": {"code": "unauthorized", "message": "invalid API key"}})
    )

    result, text = call({"files": FILES})

    assert result.is_error
    assert text == "unauthorized: invalid API key"
    assert_no_key(result, text)


@respx.mock
def test_error_message_echoing_the_key_is_redacted(env):
    respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            401, json={"error": {"code": "unauthorized", "message": f"bad key {API_KEY}"}}
        )
    )

    result, text = call({"files": FILES})

    assert result.is_error
    assert text == "unauthorized: bad key ***"
    assert_no_key(result, text)


@respx.mock
def test_timeout_is_a_tool_error(env):
    respx.post(f"{API_URL}/v1/sites").mock(side_effect=httpx.ReadTimeout("timed out"))

    result, text = call({"files": FILES})

    assert result.is_error
    assert text.startswith("timeout:") and "30 s" in text
    assert_no_key(result, text)


@respx.mock
def test_connection_error_is_a_tool_error(env):
    respx.post(f"{API_URL}/v1/sites").mock(side_effect=httpx.ConnectError("refused"))

    result, text = call({"files": FILES})

    assert result.is_error
    assert text.startswith("network_error:")


@respx.mock
def test_missing_env_vars_is_a_tool_error(monkeypatch):
    monkeypatch.delenv("AGENTPAGES_API_URL", raising=False)
    monkeypatch.delenv("AGENTPAGES_API_KEY", raising=False)
    route = respx.post(f"{API_URL}/v1/sites")

    result, text = call({"files": FILES})

    assert result.is_error
    assert "AGENTPAGES_API_URL" in text and "AGENTPAGES_API_KEY" in text
    assert not route.called


@respx.mock
def test_missing_key_only(monkeypatch):
    monkeypatch.setenv("AGENTPAGES_API_URL", API_URL)
    monkeypatch.delenv("AGENTPAGES_API_KEY", raising=False)

    result, text = call({"files": FILES})

    assert result.is_error
    assert "AGENTPAGES_API_KEY" in text and "AGENTPAGES_API_URL" not in text


@respx.mock
def test_empty_files_is_rejected_without_calling_the_api(env):
    route = respx.post(f"{API_URL}/v1/sites")

    result, text = call({"files": []})

    assert result.is_error
    assert "non-empty" in text
    assert not route.called
