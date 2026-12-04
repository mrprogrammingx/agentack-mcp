"""HTTP mode (--http): a real Streamable HTTP MCP client against the ASGI app, in-process.

The MCP client speaks httpx2 through an ASGI transport, so respx (which mocks httpx) only
intercepts the server's calls to the AgenTack API.
"""

import asyncio
import json

import httpx
import httpx2
import pytest
import respx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from agentack_mcp.server import http_app, main

API_URL = "http://agentack.test"
CALLER_KEY = "ap_caller_key_456"
ENV_KEY = "ap_env_key_must_not_be_used"
FILES = [{"path": "index.html", "content": "<h1>Hi</h1>"}]
CREATED = {"id": "s_1", "slug": "coffee", "url": "https://coffee.sites.test/", "version": 1}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_URL", API_URL)
    monkeypatch.delenv("AGENTACK_API_KEY", raising=False)


def call(headers: dict, arguments: dict | None = None, *, app=None, host: str = "mcp.test", tool: str = "create_website"):
    app = app or http_app(bind_host="0.0.0.0")

    async def run():
        async with app.router.lifespan_context(app):
            http = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=f"http://{host}", headers=headers
            )
            async with http, Client(streamable_http_client(f"http://{host}/mcp", http_client=http)) as client:
                tools = await client.list_tools()
                if arguments is None:
                    return tools, None, ""
                result = await client.call_tool(tool, arguments)
        text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
        return tools, result, text

    return asyncio.run(run())


@respx.mock
def test_caller_key_is_forwarded_as_bearer():
    route = respx.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=CREATED))

    _, result, text = call({"Authorization": f"Bearer {CALLER_KEY}"}, {"files": FILES})

    assert not result.is_error
    assert "https://coffee.sites.test/" in text
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {CALLER_KEY}"
    assert json.loads(request.content)["files"][0]["encoding"] == "utf8"
    assert CALLER_KEY not in result.model_dump_json()


@respx.mock
def test_rename_uses_the_callers_key(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_KEY", ENV_KEY)
    sites = {"sites": [CREATED]}
    renamed = {**CREATED, "slug": "tea", "url": "https://tea.sites.test/"}
    listing = respx.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json=sites))
    patch = respx.patch(f"{API_URL}/v1/sites/s_1").mock(return_value=httpx.Response(200, json=renamed))

    tools, result, text = call(
        {"Authorization": f"Bearer {CALLER_KEY}"}, {"site": "coffee", "new_name": "tea"}, tool="rename_website"
    )

    assert "rename_website" in [t.name for t in tools.tools]
    assert not result.is_error and text.startswith("Renamed: https://tea.sites.test/")
    for route in (listing, patch):
        assert route.calls.last.request.headers["Authorization"] == f"Bearer {CALLER_KEY}"
    assert CALLER_KEY not in result.model_dump_json() and ENV_KEY not in result.model_dump_json()


@respx.mock
def test_env_key_is_never_used_over_http(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_KEY", ENV_KEY)
    route = respx.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=CREATED))

    _, result, text = call({}, {"files": FILES})

    assert result.is_error
    assert text.startswith("unauthorized:") and "Authorization: Bearer" in text
    assert not route.called


@respx.mock
def test_non_bearer_scheme_is_rejected():
    route = respx.post(f"{API_URL}/v1/sites")

    _, result, text = call({"Authorization": f"Basic {CALLER_KEY}"}, {"files": FILES})

    assert result.is_error and text.startswith("unauthorized:")
    assert not route.called


@respx.mock
def test_api_error_passes_through_and_key_is_redacted():
    respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(401, json={"error": {"code": "unauthorized", "message": f"bad {CALLER_KEY}"}})
    )

    _, result, text = call({"Authorization": f"Bearer {CALLER_KEY}"}, {"files": FILES})

    assert result.is_error
    assert text == "unauthorized: bad ***"


def test_tools_can_be_listed_without_a_key():
    tools, _, _ = call({})

    assert [t.name for t in tools.tools] == ["create_website", "rename_website", "update_website", "delete_website", "list_websites", "get_website", "check_site_name", "account_status"]
    for tool in tools.tools:
        assert "ctx" not in json.dumps(tool.input_schema)


def test_localhost_bind_rejects_other_hosts_by_default():
    with pytest.raises(Exception):
        call({}, app=http_app(bind_host="127.0.0.1"), host="evil.test")


def test_healthz():
    app = http_app(bind_host="0.0.0.0")

    async def run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://mcp.test") as http:
            return await http.get("/healthz")

    response = asyncio.run(run())
    assert response.status_code == 200 and response.text == "ok"


def test_allowed_hosts_rejects_other_hosts():
    app = http_app(["mcp.example.com"], bind_host="0.0.0.0")

    with pytest.raises(Exception):
        call({"Authorization": f"Bearer {CALLER_KEY}"}, app=app, host="evil.test")


def test_allowed_hosts_accepts_configured_host():
    app = http_app(["mcp.example.com"], bind_host="0.0.0.0")

    tools, _, _ = call({}, app=app, host="mcp.example.com")

    assert [t.name for t in tools.tools] == ["create_website", "rename_website", "update_website", "delete_website", "list_websites", "get_website", "check_site_name", "account_status"]


def test_http_mode_refuses_to_start_with_a_shared_key(monkeypatch, capsys):
    monkeypatch.setenv("AGENTACK_API_KEY", ENV_KEY)

    with pytest.raises(SystemExit):
        main(["--http"])

    err = capsys.readouterr().err
    assert "must not be set in --http mode" in err
    assert ENV_KEY not in err


def test_http_mode_requires_the_api_url(monkeypatch, capsys):
    monkeypatch.delenv("AGENTACK_API_URL", raising=False)

    with pytest.raises(SystemExit):
        main(["--http"])

    assert "AGENTACK_API_URL is required" in capsys.readouterr().err


def test_http_mode_starts_uvicorn_with_allowed_hosts(monkeypatch):
    import uvicorn

    started = {}
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "mcp.example.com, other.example.com")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.update(app=app, **kw))

    main(["--http", "--host", "0.0.0.0", "--port", "9999"])

    assert started["host"] == "0.0.0.0" and started["port"] == 9999
    tools, _, _ = call({}, app=started["app"], host="mcp.example.com")
    assert [t.name for t in tools.tools] == ["create_website", "rename_website", "update_website", "delete_website", "list_websites", "get_website", "check_site_name", "account_status"]


def _plain(method: str, path: str = "/mcp", app=None):
    """One plain HTTP request (not MCP), failing instead of hanging after 2 seconds."""
    import anyio

    app = app or http_app(bind_host="0.0.0.0")

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url="http://mcp.test") as http:
                with anyio.fail_after(2):
                    return await http.request(method, path, headers={"Accept": "text/event-stream"})

    return asyncio.run(run())


@pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
def test_get_on_the_endpoint_answers_405_instead_of_holding_a_stream(path):
    # Stateless mode never sends server-initiated messages, so the optional GET stream
    # would only hold a connection open (a crawler following the URL would hang).
    response = _plain("GET", path)

    assert response.status_code == 405
    assert response.headers["allow"] == "POST"
    assert "MCP endpoint" in response.text


def test_head_on_the_endpoint_answers_405():
    response = _plain("HEAD")

    assert response.status_code == 405 and response.headers["allow"] == "POST"


def test_get_405_still_respects_allowed_hosts():
    response = _plain("GET", app=http_app(["mcp.example.com"], bind_host="0.0.0.0"))

    assert response.status_code == 421


def test_get_405_respects_the_localhost_default():
    app = http_app(bind_host="127.0.0.1")

    assert _plain("GET", app=app).status_code == 421  # Host mcp.test is not localhost
