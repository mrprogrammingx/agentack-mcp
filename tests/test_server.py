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
    assert [t.name for t in tools] == ["create_website", "rename_website", "update_website", "delete_website", "list_websites", "get_website", "check_site_name", "account_status"]
    description = tools[0].description
    for needle in ("index.html", "100 files", "1 MiB", "5 MiB", "10 sites", "webp", "woff2", "mp4", "ES modules", "localStorage",
                   "other https addresses", "unsupported_media_type", "too_many_files"):
        assert needle in description
    assert "account_status" in description


def test_account_status_takes_no_arguments_and_says_what_it_answers():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tool = {t.name: t for t in asyncio.run(run()).tools}["account_status"]
    assert not tool.input_schema.get("properties")
    for needle in ("room for another site", "trial_limit", "site_limit_reached", "written for the user"):
        assert needle in tool.description


@respx.mock
def test_success_returns_url_id_name_version(env):
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            201, json={"id": "s_1", "slug": "coffee", "url": "http://coffee.localhost:8001/", "version": 1}
        )
    )

    result, text = call({"files": FILES})

    assert not result.is_error
    assert "http://coffee.localhost:8001/" in text
    assert "id: s_1" in text and "name: coffee" in text and "version: 1" in text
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
    # The site may exist although the answer never came: a blind retry would publish a duplicate.
    assert text.endswith("The site may already be online; list_websites shows it.")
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


# Site names: create_website's `name`, and rename_website

SITE_ID = "0b6f3f8e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
OLD_SLUG = "k3vq7m2xw4tpa5re"


def api_error(status_code: int, code: str, message: str, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status_code, headers=headers, json={"error": {"code": code, "message": message}})


def test_create_website_name_is_optional_and_described():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tool = {t.name: t for t in asyncio.run(run()).tools}["create_website"]
    assert tool.input_schema["required"] == ["files"]
    name = tool.input_schema["properties"]["name"]["description"]
    for needle in ("Optional", "3 to 30", "title tag", "-2 to -9", "random"):
        assert needle in name
    for needle in ("name_invalid", "name_unavailable", "name_not_allowed"):
        assert needle in tool.description


@respx.mock
def test_create_website_sends_the_name(env):
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            201, json={"id": SITE_ID, "slug": "my-cafe", "url": "https://my-cafe.sites.test/", "version": 1}
        )
    )

    result, text = call({"files": FILES, "name": " my-cafe "})

    assert not result.is_error
    assert json.loads(route.calls.last.request.content) == {"files": FILES, "name": "my-cafe"}
    assert text.startswith("Published: https://my-cafe.sites.test/\n") and "name: my-cafe" in text


@respx.mock
@pytest.mark.parametrize("name", ["", "   "])
def test_create_website_leaves_an_empty_name_out(env, name):
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            201, json={"id": SITE_ID, "slug": OLD_SLUG, "url": f"https://{OLD_SLUG}.sites.test/", "version": 1}
        )
    )

    result, text = call({"files": FILES, "name": name})

    assert not result.is_error
    assert json.loads(route.calls.last.request.content) == {"files": FILES}
    assert f"Published: https://{OLD_SLUG}.sites.test/" in text


@respx.mock
@pytest.mark.parametrize(
    "status_code, code, message",
    [
        (400, "name_invalid", "A site name is 3 to 30 characters: lowercase letters a-z, digits and hyphens."),
        (403, "name_not_allowed", "Free trial keys can't choose a site name; trial sites get a random one."),
    ],
)
def test_create_website_name_errors_are_passed_through(env, status_code, code, message):
    respx.post(f"{API_URL}/v1/sites").mock(return_value=api_error(status_code, code, message))
    names = respx.get(url__startswith=f"{API_URL}/v1/names/")

    result, text = call({"files": FILES, "name": "My Cafe"})

    assert result.is_error
    assert text == f"{code}: {message}"
    assert not names.called
    assert_no_key(result, text)


@respx.mock
def test_create_website_name_unavailable_adds_the_suggestion(env):
    respx.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": []}))  # not an own site
    respx.post(f"{API_URL}/v1/sites").mock(return_value=api_error(409, "name_unavailable", "That site name is not available."))
    check = respx.get(f"{API_URL}/v1/names/my-cafe").mock(
        return_value=httpx.Response(200, json={"name": "my-cafe", "available": False, "suggestion": "my-cafe-2"})
    )

    result, text = call({"files": FILES, "name": "my-cafe"})

    assert result.is_error
    assert text == 'name_unavailable: That site name is not available.\nSuggestion: "my-cafe-2" is available.'
    assert check.calls.last.request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert_no_key(result, text)


@respx.mock
@pytest.mark.parametrize(
    "check_response",
    [
        api_error(429, "rate_limited", "Too many name checks", {"Retry-After": "12"}),
        httpx.Response(200, json={"name": "my-cafe", "available": True}),
    ],
)
def test_create_website_name_unavailable_without_a_suggestion(env, check_response):
    respx.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": []}))  # not an own site
    respx.post(f"{API_URL}/v1/sites").mock(return_value=api_error(409, "name_unavailable", "That site name is not available."))
    respx.get(f"{API_URL}/v1/names/my-cafe").mock(return_value=check_response)

    result, text = call({"files": FILES, "name": "my-cafe"})

    assert result.is_error
    assert text == "name_unavailable: That site name is not available."


def test_rename_website_is_described():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tool = {t.name: t for t in asyncio.run(run()).tools}["rename_website"]
    assert sorted(tool.input_schema["required"]) == ["new_name", "site"]
    for needle in ("id", "current name", "90 days", "301", "5 times", "Retry-After", "name_unavailable", "site_not_found"):
        assert needle in tool.description


SITES = [
    {"id": "11111111-1c2d-4e5f-8a9b-0c1d2e3f4a5b", "slug": "other", "url": "https://other.sites.test/", "version": 1},
    {"id": SITE_ID, "slug": OLD_SLUG, "url": f"https://{OLD_SLUG}.sites.test/", "version": 2},
]
RENAMED = {"id": SITE_ID, "slug": "my-cafe", "url": "https://my-cafe.sites.test/", "version": 2}


def rename(arguments: dict, patch_response: httpx.Response | None = None):
    respx.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": SITES}))
    route = respx.patch(f"{API_URL}/v1/sites/{SITE_ID}").mock(return_value=patch_response or httpx.Response(200, json=RENAMED))
    result, text = call(arguments, tool="rename_website")
    return route, result, text


@respx.mock
@pytest.mark.parametrize(
    "site", [SITE_ID, OLD_SLUG, OLD_SLUG.upper(), f"https://{OLD_SLUG}.sites.test/", f"https://{OLD_SLUG}.sites.test"]
)
def test_rename_website_by_id_name_or_url(env, site):
    route, result, text = rename({"site": site, "new_name": "my-cafe"})

    assert not result.is_error
    request = route.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert json.loads(request.content) == {"name": "my-cafe"}
    assert text.startswith("Renamed: https://my-cafe.sites.test/\n")
    assert "name: my-cafe" in text
    assert f"The old address https://{OLD_SLUG}.sites.test/ redirects (301) to the new one for 90 days." in text
    assert_no_key(result, text)


@respx.mock
def test_rename_website_unknown_site(env):
    route, result, text = rename({"site": "no-such-site", "new_name": "my-cafe"})

    assert result.is_error
    assert text.startswith("site_not_found:") and "no-such-site" in text
    assert not route.called


@respx.mock
@pytest.mark.parametrize("arguments", [{"site": " ", "new_name": "x-y-z"}, {"site": OLD_SLUG, "new_name": " "}])
def test_rename_website_needs_both_arguments(env, arguments):
    sites = respx.get(f"{API_URL}/v1/sites")

    result, text = call(arguments, tool="rename_website")

    assert result.is_error and "required" in text
    assert not sites.called


@respx.mock
@pytest.mark.parametrize(
    "response, expected",
    [
        (api_error(400, "name_invalid", "A site name is 3 to 30 characters."), "name_invalid: A site name is 3 to 30 characters."),
        (api_error(403, "name_not_allowed", "Free trial keys can't."), "name_not_allowed: Free trial keys can't."),
        (api_error(404, "site_not_found", "site not found"), "site_not_found: site not found"),
        (api_error(401, "unauthorized", "invalid API key"), "unauthorized: invalid API key"),
        (
            api_error(429, "rate_limited", "This site was renamed 5 times in the last 24 hours; try again later.", {"Retry-After": "7200"}),
            "rate_limited: This site was renamed 5 times in the last 24 hours; try again later. (Retry-After: 7200 seconds)",
        ),
    ],
)
def test_rename_website_errors_are_passed_through(env, response, expected):
    _, result, text = rename({"site": OLD_SLUG, "new_name": "my-cafe"}, response)

    assert result.is_error
    assert text == expected
    assert_no_key(result, text)


@respx.mock
def test_rename_website_name_unavailable_adds_the_suggestion(env):
    respx.get(f"{API_URL}/v1/names/my-cafe").mock(
        return_value=httpx.Response(200, json={"name": "my-cafe", "available": False, "suggestion": "my-cafe-3"})
    )

    _, result, text = rename({"site": OLD_SLUG, "new_name": "my-cafe"}, api_error(409, "name_unavailable", "Not available."))

    assert result.is_error
    assert text == 'name_unavailable: Not available.\nSuggestion: "my-cafe-3" is available.'


@respx.mock
def test_rename_website_list_error_is_passed_through(env):
    respx.get(f"{API_URL}/v1/sites").mock(return_value=api_error(401, "key_expired", "this trial key has expired"))
    route = respx.patch(url__startswith=f"{API_URL}/v1/sites/")

    result, text = call({"site": OLD_SLUG, "new_name": "my-cafe"}, tool="rename_website")

    assert result.is_error and text == "key_expired: this trial key has expired"
    assert not route.called


def test_every_tool_has_a_title_and_annotations():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in asyncio.run(run()).tools}
    expected = {
        "account_status": (
            "Account status",
            {"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True, "open_world_hint": False},
        ),
        "create_website": (
            "Create website",
            {"read_only_hint": False, "destructive_hint": False, "idempotent_hint": False, "open_world_hint": True},
        ),
        "rename_website": (
            "Rename website",
            {"read_only_hint": False, "destructive_hint": True, "idempotent_hint": True, "open_world_hint": True},
        ),
        "update_website": (
            "Update website",
            {"read_only_hint": False, "destructive_hint": True, "idempotent_hint": True, "open_world_hint": True},
        ),
        "delete_website": (
            "Delete website",
            {"read_only_hint": False, "destructive_hint": True, "idempotent_hint": True, "open_world_hint": True},
        ),
        "list_websites": (
            "List websites",
            {"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True, "open_world_hint": False},
        ),
        "get_website": (
            "Get website",
            {"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True, "open_world_hint": False},
        ),
        "check_site_name": (
            "Check site name",
            {"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True, "open_world_hint": False},
        ),
    }
    assert set(tools) == set(expected)
    for name, (title, hints) in expected.items():
        tool = tools[name]
        assert tool.title == title
        assert tool.annotations is not None
        assert tool.annotations.title == title
        for hint, value in hints.items():
            assert getattr(tool.annotations, hint) is value, (name, hint)
    # And on the wire, in the camelCase names tools/list uses.
    wire = tools["rename_website"].model_dump(by_alias=True, exclude_none=True)
    assert wire["annotations"] == {
        "title": "Rename website", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True,
    }


def test_no_description_has_angle_brackets():
    """Directories strip anything shaped like an HTML tag, so descriptions must not use any."""

    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    def descriptions(schema):
        if isinstance(schema, dict):
            for key, value in schema.items():
                if key == "description" and isinstance(value, str):
                    yield value
                else:
                    yield from descriptions(value)
        elif isinstance(schema, list):
            for item in schema:
                yield from descriptions(item)

    for tool in asyncio.run(run()).tools:
        texts = [tool.description or "", *descriptions(tool.input_schema)]
        assert len(texts) > 1 or tool.name in ("account_status", "list_websites")
        for text in texts:
            assert "<" not in text and ">" not in text, (tool.name, text)


# The site tools: list, get, update, delete, check a name

MY_SITES = [
    {"id": "s_1", "slug": "coffee", "url": "https://coffee.agentack.site/", "version": 2,
     "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-03T09:30:00Z"},
    {"id": "s_2", "slug": "tea", "url": "https://tea.agentack.site/", "version": 1,
     "created_at": "2026-12-02T10:00:00Z", "updated_at": "2026-12-02T10:00:00Z"},
]


def list_route(respx_mock):
    return respx_mock.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": MY_SITES}))


def test_list_websites_is_short_and_uses_get_sites(env, respx_mock):
    route = list_route(respx_mock)
    result, text = call({}, tool="list_websites")
    assert not result.is_error
    assert route.call_count == 1 and route.calls.last.request.method == "GET"
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert text.splitlines() == [
        "2 sites:",
        "coffee: https://coffee.agentack.site/ (version 2, updated 2026-12-03T09:30:00Z)",
        "tea: https://tea.agentack.site/ (version 1, updated 2026-12-02T10:00:00Z)",
    ]
    assert "s_1" not in text and "created" not in text


def test_list_websites_when_there_are_none(env, respx_mock):
    respx_mock.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": []}))
    result, text = call({}, tool="list_websites")
    assert not result.is_error and "no sites" in text


@pytest.mark.parametrize("site", ["s_1", "coffee", "https://coffee.agentack.site/"])
def test_get_website_uses_get_site_by_id(env, site, respx_mock):
    list_route(respx_mock)
    route = respx_mock.get(f"{API_URL}/v1/sites/s_1").mock(
        return_value=httpx.Response(200, json={**MY_SITES[0], "status": "live", "files": [
            {"path": "index.html", "size": 120}, {"path": "css/style.css", "size": 40}]})
    )
    result, text = call({"site": site}, tool="get_website")
    assert not result.is_error, text
    assert route.call_count == 1 and route.calls.last.request.method == "GET"
    for needle in ("name: coffee", "url: https://coffee.agentack.site/", "version: 2", "- index.html (120 bytes)",
                   "- css/style.css (40 bytes)", "never returns contents"):
        assert needle in text


def test_update_website_puts_every_file_to_the_sites_id(env, respx_mock):
    list_route(respx_mock)
    route = respx_mock.put(f"{API_URL}/v1/sites/s_1").mock(
        return_value=httpx.Response(200, json={"id": "s_1", "slug": "coffee", "url": "https://coffee.agentack.site/", "version": 3})
    )
    files = FILES + [{"path": "css/style.css", "content": "body{}", "encoding": "utf8"}]
    result, text = call({"site": "coffee", "files": files}, tool="update_website")
    assert not result.is_error, text
    assert route.call_count == 1 and route.calls.last.request.method == "PUT"
    assert json.loads(route.calls.last.request.content) == {"files": files}
    assert text.splitlines()[0] == "Updated: https://coffee.agentack.site/" and "version: 3" in text
    assert_no_key(result, text)


def test_update_website_without_index_html_passes_the_api_error_through(env, respx_mock):
    list_route(respx_mock)
    respx_mock.put(f"{API_URL}/v1/sites/s_1").mock(
        return_value=httpx.Response(422, json={"error": {"code": "index_missing", "message": "index.html is required at the root"}})
    )
    result, text = call({"site": "s_1", "files": [{"path": "about.html", "content": "x"}]}, tool="update_website")
    assert result.is_error
    assert text == "index_missing: index.html is required at the root"


def test_update_website_unknown_site(env, respx_mock):
    list_route(respx_mock)
    put = respx_mock.put(url__regex=rf"{API_URL}/v1/sites/.*")
    result, text = call({"site": "nope", "files": FILES}, tool="update_website")
    assert result.is_error and text.startswith("site_not_found:")
    assert not put.called


def test_delete_website_uses_delete_then_get_is_site_not_found(env, respx_mock):
    sites = list(MY_SITES)
    respx_mock.get(f"{API_URL}/v1/sites").mock(side_effect=lambda request: httpx.Response(200, json={"sites": sites}))

    def delete(request):
        sites.pop(0)
        return httpx.Response(204)

    route = respx_mock.delete(f"{API_URL}/v1/sites/s_1").mock(side_effect=delete)
    get = respx_mock.get(f"{API_URL}/v1/sites/s_1").mock(
        return_value=httpx.Response(404, json={"error": {"code": "not_found", "message": "Not Found"}})
    )
    result, text = call({"site": "https://coffee.agentack.site/"}, tool="delete_website")
    assert not result.is_error, text
    assert route.call_count == 1 and route.calls.last.request.method == "DELETE"
    assert text.startswith("Deleted: https://coffee.agentack.site/") and "can't be undone" in text

    result, text = call({"site": "coffee"}, tool="get_website")
    assert result.is_error and text.startswith("site_not_found:")
    assert not get.called


def test_a_site_gone_between_list_and_call_is_site_not_found(env, respx_mock):
    list_route(respx_mock)
    respx_mock.delete(f"{API_URL}/v1/sites/s_2").mock(
        return_value=httpx.Response(404, json={"error": {"code": "not_found", "message": "Not Found"}})
    )
    result, text = call({"site": "tea"}, tool="delete_website")
    assert result.is_error and text.startswith("site_not_found:")


def test_check_site_name_uses_get_names(env, respx_mock):
    route = respx_mock.get(f"{API_URL}/v1/names/my-cafe").mock(
        return_value=httpx.Response(200, json={"name": "my-cafe", "available": False, "suggestion": "my-cafe-2"})
    )
    result, text = call({"name": "my-cafe"}, tool="check_site_name")
    assert not result.is_error
    assert route.call_count == 1 and route.calls.last.request.method == "GET"
    assert text == '"my-cafe" is not available. "my-cafe-2" is available.'

    route.mock(return_value=httpx.Response(200, json={"name": "my-cafe", "available": True}))
    assert call({"name": "my-cafe"}, tool="check_site_name")[1] == '"my-cafe" is available.'


def test_check_site_name_errors_pass_through(env, respx_mock):
    respx_mock.get(f"{API_URL}/v1/names/x").mock(
        return_value=httpx.Response(422, json={"error": {"code": "name_invalid", "message": "The name must be 3 to 30 characters"}})
    )
    result, text = call({"name": "x"}, tool="check_site_name")
    assert result.is_error and text == "name_invalid: The name must be 3 to 30 characters"


def test_update_and_get_descriptions_say_contents_are_not_returned():
    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in asyncio.run(run()).tools}
    update = " ".join(tools["update_website"].description.split())
    for needle in ("replaces the whole site", "only the files sent", "removed", "not their contents", "account_status"):
        assert needle in update
    assert "never file contents" in tools["get_website"].description
    update_files = tools["update_website"].input_schema["properties"]["files"]
    create_files = tools["create_website"].input_schema["properties"]["files"]
    assert update_files["items"] == create_files["items"]
    assert "Files left out are removed" in update_files["description"]
    assert "permanent" in tools["delete_website"].description


def test_descriptions_state_facts_not_instructions():
    """Descriptions say what a tool does and returns; they don't tell the model what to do."""

    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    banned = ("Ask the user", "Call ", "Use it", "call the tool again")
    for tool in asyncio.run(run()).tools:
        texts = [tool.description or ""]
        texts += [p.get("description", "") for p in (tool.input_schema.get("properties") or {}).values()]
        for text in texts:
            for phrase in banned:
                assert phrase.lower() not in text.lower(), (tool.name, phrase)


def test_first_paragraphs_separate_a_new_site_from_a_changed_one():
    """Some clients cut long texts, so what a tool does and when it applies comes first."""

    async def run():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in asyncio.run(run()).tools}
    first = {name: " ".join(t.description.split("\n\n")[0].split()) for name, t in tools.items()}
    for needle in ("web page", "online", "first time", "public link", "another site", "list_websites", "update_website"):
        assert needle in first["create_website"]
    for needle in ("already on AgenTack", "keeps its address"):
        assert needle in first["update_website"]
    for name, tool in tools.items():
        assert len(tool.description) <= 2048, name  # Claude Code cuts longer descriptions
        for parameter, schema in (tool.input_schema.get("properties") or {}).items():
            assert schema.get("description"), (name, parameter)


def test_update_timeout_says_the_update_may_be_online(env, respx_mock):
    respx_mock.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": MY_SITES}))
    respx_mock.put(f"{API_URL}/v1/sites/s_1").mock(side_effect=httpx.ReadTimeout("slow"))
    result, text = call({"site": "coffee", "files": [{"path": "index.html", "content": "x"}]}, tool="update_website")
    assert result.is_error and text.startswith("timeout:")
    assert text.endswith("The update may already be online; get_website shows the site's version.")


def test_site_not_found_says_where_the_sites_are(env, respx_mock):
    respx_mock.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": MY_SITES}))
    result, text = call({"site": "nope"}, tool="get_website")
    assert result.is_error and text.startswith("site_not_found:") and "list_websites" in text


PAGE = [{"path": "index.html", "content": "x"}]


def test_create_with_the_name_of_an_own_site_names_that_site(env, respx_mock):
    respx_mock.post(f"{API_URL}/v1/sites").mock(return_value=api_error(409, "name_unavailable", "Not available."))
    respx_mock.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": MY_SITES}))
    result, text = call({"files": PAGE, "name": "Coffee"})
    assert result.is_error and text.startswith("name_unavailable: coffee is already one of this account's sites")
    assert "https://coffee.agentack.site/" in text and "update_website" in text and "Suggestion" not in text


@pytest.mark.parametrize(
    ("slug", "noted"), [("coffee-2", True), ("coffee", False), ("juice-2", False), ("coffee-corner", False)]
)
@respx.mock(assert_all_called=False)
def test_create_says_when_the_numbered_name_is_next_to_an_own_site(respx_mock, env, slug, noted):
    created = {"id": "s_9", "slug": slug, "url": f"https://{slug}.agentack.site/", "version": 1}
    respx_mock.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=created))
    respx_mock.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": MY_SITES}))
    result, text = call({"files": PAGE})
    assert not result.is_error and text.startswith(f"Published: https://{slug}.agentack.site/")
    assert ("(https://coffee.agentack.site/) is also online" in text) is noted


def test_create_still_succeeds_when_the_extra_lookup_fails(env, respx_mock):
    created = {"id": "s_9", "slug": "coffee-2", "url": "https://coffee-2.agentack.site/", "version": 1}
    respx_mock.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=created))
    respx_mock.get(f"{API_URL}/v1/sites").mock(side_effect=httpx.ConnectError("down"))
    result, text = call({"files": PAGE})
    assert not result.is_error and text.endswith("version: 1")


def test_create_does_not_wait_for_a_slow_extra_lookup(env, respx_mock, monkeypatch):
    monkeypatch.setattr("agentack_mcp.server.OWN_SITE_LOOKUP_TIMEOUT", 0.01)

    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={"sites": MY_SITES})

    created = {"id": "s_9", "slug": "coffee-2", "url": "https://coffee-2.agentack.site/", "version": 1}
    respx_mock.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=created))
    respx_mock.get(f"{API_URL}/v1/sites").mock(side_effect=slow)
    result, text = call({"files": PAGE})
    assert not result.is_error and text.endswith("version: 1")
