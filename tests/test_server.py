"""Tests through a real in-process MCP client, so they see what a model would see."""

import asyncio
import json

import httpx
import pytest
import respx
from mcp import Client

from agentack_mcp.server import mcp

API_URL = "http://agentack.test"
API_KEY = "ap_test_secret_key_123"
FILES = [{"path": "index.html", "content": "<h1>Hi</h1>", "encoding": "utf8"}]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_URL", API_URL)
    monkeypatch.setenv("AGENTACK_API_KEY", API_KEY)


def call(arguments: dict, tool: str = "create_website"):
    async def run():
        async with Client(mcp) as client:
            result = await client.call_tool(tool, arguments)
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
    assert [t.name for t in tools] == ["create_website", "account_status"]
    description = tools[0].description
    for needle in ("index.html", "100 files", "1 MiB", "5 MiB", "10 sites", "webp", "ES modules", "localStorage"):
        assert needle in description
    assert "account_status" in description


def test_account_status_takes_no_arguments_and_says_when_to_call_it():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tool = {t.name: t for t in asyncio.run(run()).tools}["account_status"]
    assert not tool.input_schema.get("properties")
    for needle in ("before publishing", "trial_limit", "site_limit_reached", "instead of guessing"):
        assert needle in tool.description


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
    monkeypatch.delenv("AGENTACK_API_URL", raising=False)
    monkeypatch.delenv("AGENTACK_API_KEY", raising=False)
    route = respx.post(f"{API_URL}/v1/sites")

    result, text = call({"files": FILES})

    assert result.is_error
    assert "AGENTACK_API_URL" in text and "AGENTACK_API_KEY" in text
    assert not route.called


@respx.mock
def test_missing_key_only(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_URL", API_URL)
    monkeypatch.delenv("AGENTACK_API_KEY", raising=False)

    result, text = call({"files": FILES})

    assert result.is_error
    assert "AGENTACK_API_KEY" in text and "AGENTACK_API_URL" not in text


@respx.mock
def test_empty_files_is_rejected_without_calling_the_api(env):
    route = respx.post(f"{API_URL}/v1/sites")

    result, text = call({"files": []})

    assert result.is_error
    assert "non-empty" in text
    assert not route.called


# account_status

NEXT_STEP = "This key has the free-trial limits. To have them lifted, email help@example.com."
TRIAL_UPLOADS = {
    "max_files": 20, "max_file_bytes": 524288, "max_site_bytes": 2097152,
    "file_types": ["css", "html", "png"], "rules": "https://example.com/rules",
}
ACCOUNTS = {
    "trial": {
        "kind": "trial", "expires_at": "2026-12-07T10:00:00Z",
        "sites": {"used": 1, "limit": 3}, "updates": {"used": 0, "limit": 10},
        "uploads": TRIAL_UPLOADS, "next_step": NEXT_STEP, "contact": "help@example.com",
    },
    "kept": {
        "kind": "kept", "expires_at": None,
        "sites": {"used": 3, "limit": 3}, "updates": {"used": 4, "limit": 10},
        "uploads": TRIAL_UPLOADS, "next_step": NEXT_STEP, "contact": "help@example.com",
    },
    "standard": {
        "kind": "standard", "expires_at": None,
        "sites": {"used": 2, "limit": 10}, "updates": {"used": 57, "limit": None},
        "uploads": {"max_files": 100, "max_file_bytes": 1048576}, "next_step": None, "contact": None,
    },
}


def status(body=None, *, response=None):
    route = respx.get(f"{API_URL}/v1/account").mock(return_value=response or httpx.Response(200, json=body))
    result, text = call({}, tool="account_status")
    return route, result, text


@respx.mock
def test_account_status_trial(env):
    route, result, text = status(ACCOUNTS["trial"])

    assert not result.is_error
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert text.startswith("Trial key: 1 of 3 sites used, 0 of 10 updates used. Expires at 2026-12-07T10:00:00Z.")
    assert "at most 20 files per site, 512 KiB per file, 2 MiB per site" in text
    assert "Trial rules apply (no scripts; allowed file types: css, html, png)." in text
    assert "https://example.com/rules" in text
    assert text.endswith(NEXT_STEP)
    assert_no_key(result, text)


@respx.mock
def test_account_status_kept(env):
    _, result, text = status(ACCOUNTS["kept"])

    assert not result.is_error
    assert text.startswith("Kept free key: 3 of 3 sites used, 4 of 10 updates used.")
    assert "Expires" not in text
    assert "Trial rules apply" in text
    assert NEXT_STEP in text  # exactly as the API sent it
    assert_no_key(result, text)


@respx.mock
def test_account_status_standard_with_no_update_limit(env):
    _, result, text = status(ACCOUNTS["standard"])

    assert not result.is_error
    assert text.startswith("Standard key: 2 of 10 sites used, 57 updates used (no limit).")
    assert "at most 100 files per site, 1 MiB per file" in text
    assert "Trial rules" not in text and "None" not in text
    assert_no_key(result, text)


def test_account_summary_uses_only_what_the_api_sends():
    from agentack_mcp.client import account_summary

    odd = {**ACCOUNTS["kept"], "sites": {"used": 0, "limit": 7}, "uploads": {**TRIAL_UPLOADS, "max_files": 9}}
    text = account_summary(odd)
    assert "0 of 7 sites" in text and "at most 9 files" in text


@respx.mock
@pytest.mark.parametrize(
    "status_code, code, message",
    [(401, "unauthorized", "invalid or revoked API key"), (401, "key_expired", "this trial key has expired")],
)
def test_account_status_errors_are_tool_errors(env, status_code, code, message):
    _, result, text = status(response=httpx.Response(status_code, json={"error": {"code": code, "message": message}}))

    assert result.is_error
    assert text == f"{code}: {message}"
    assert_no_key(result, text)


@respx.mock
def test_account_status_redacts_a_key_in_an_error(env):
    _, result, text = status(
        response=httpx.Response(401, json={"error": {"code": "unauthorized", "message": f"bad key {API_KEY}"}})
    )

    assert text == "unauthorized: bad key ***"
    assert_no_key(result, text)


@respx.mock
def test_account_status_network_error(env):
    respx.get(f"{API_URL}/v1/account").mock(side_effect=httpx.ConnectError("refused"))

    result, text = call({}, tool="account_status")

    assert result.is_error and text.startswith("network_error:")
    assert_no_key(result, text)
