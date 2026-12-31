"""Every request to the AgenTack API says it came through MCP, and names the AI app when known."""

import asyncio

import httpx
import httpx2
import pytest
import respx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation

from agentack_mcp.client import AgenTackClient, clean_app_name, key_is_valid, request_account_key
from agentack_mcp.server import http_app, mcp

API_URL = "http://agentack.test"
KEY = "ap_test_key"
FILES = [{"path": "index.html", "content": "<h1>Hi</h1>"}]
CREATED = {"id": "s_1", "slug": "coffee", "url": "https://coffee.sites.test/", "version": 1}


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_URL", API_URL)
    monkeypatch.setenv("AGENTACK_API_KEY", KEY)


def app_header(request) -> str | None:
    assert request.headers["X-AgenTack-Via"] == "mcp"
    return request.headers.get("X-AgenTack-App")


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("Claude", "Claude"),
        ("  Cursor  ", "Cursor"),
        ("Chat\r\nX-Evil: 1", "Chat X-Evil: 1"),
        ("a\tb\x00c\x7fd\u2028e", "a b c d e"),
        ("Caf\u00e9 app", "Caf app"),
        ("x" * 200, "x" * 64),
        ("x" * 63 + " tail", "x" * 63),
        ("", None),
        (" \r\n ", None),
        ("\u043f\u0440\u0438", None),
        (None, None),
        (7, None),
    ],
)
def test_clean_app_name(raw, cleaned):
    assert clean_app_name(raw) == cleaned


@respx.mock
@pytest.mark.parametrize(("app", "sent"), [("Claude", "Claude"), ("Bad\nName", "Bad Name"), (None, None), ("\n", None)])
def test_every_client_request_carries_the_headers(app, sent):
    routes = respx.route(url__startswith=API_URL).mock(return_value=httpx.Response(204))
    client = AgenTackClient(api_url=API_URL, api_key=KEY, app=app)

    asyncio.run(client.delete_site("s_1"))
    asyncio.run(key_is_valid(API_URL, KEY, app=app))

    assert [app_header(c.request) for c in routes.calls] == [sent, sent]


@respx.mock
@pytest.mark.parametrize(("app", "sent"), [("Claude", "Claude"), (None, None)])
def test_the_key_request_carries_the_headers(app, sent):
    keys = respx.post(f"{API_URL}/internal/v1/accounts/key").mock(
        return_value=httpx.Response(201, json={"key": "ap_k"})
    )

    asyncio.run(request_account_key(API_URL, "secret", "someone@example.org", client=app))

    assert app_header(keys.calls.last.request) == sent


def publish(server, **client_args):
    async def run():
        async with Client(server, **client_args) as client:
            return await client.call_tool("create_website", {"files": FILES, "name": "coffee"})

    return asyncio.run(run())


@respx.mock
@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_a_tool_call_names_the_app_from_client_info(mode):
    route = respx.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=CREATED))

    result = publish(mcp, client_info=Implementation(name="Cursor", version="1"), mode=mode)

    assert not result.is_error
    assert app_header(route.calls.last.request) == "Cursor"


@respx.mock
def test_a_tool_call_without_an_app_name_still_works():
    route = respx.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=CREATED))

    result = publish(mcp)  # the SDK's default clientInfo, "mcp", names no app

    assert not result.is_error
    assert app_header(route.calls.last.request) is None


@respx.mock
@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_raw_key_over_http_never_needs_a_name(mode):
    route = respx.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=CREATED))
    app = http_app(bind_host="0.0.0.0")

    async def run():
        async with app.router.lifespan_context(app):
            http = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://mcp.test",
                headers={"Authorization": f"Bearer {KEY}"},
            )
            transport = streamable_http_client("http://mcp.test/mcp", http_client=http)
            info = Implementation(name="Cursor", version="1")
            async with http, Client(transport, client_info=info, mode=mode) as client:
                return await client.call_tool("create_website", {"files": FILES})

    assert not asyncio.run(run()).is_error
    # Stateless HTTP: only the newer protocol repeats clientInfo on every request.
    assert app_header(route.calls.last.request) == ("Cursor" if mode == "auto" else None)
