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
    key_request_body,
    request_account_key,
)

API_URL = "http://agentack.test"
API_KEY = "ap_test_secret_key_123"
FILES = [{"path": "index.html", "content": "<h1>Hi</h1>", "encoding": "utf8"}]


def client() -> AgenTackClient:
    return AgenTackClient(api_url=API_URL, api_key=API_KEY)


@respx.mock
def test_create_site_success_sends_contract():
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(201, json={"id": "s_1", "slug": "abc", "url": "https://abc.sites.test/", "version": 1})
    )

    site = asyncio.run(client().create_site(FILES))

    assert site == Site(id="s_1", slug="abc", url="https://abc.sites.test/", version=1)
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


# Site names (AgenTack: chosen names or the old 16-character slugs) and renaming.

OLD_SLUG = "k3vq7m2xw4tpa5re"  # 16 of [a-z2-7]
SITE_ID = "0b6f3f8e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"


@respx.mock
def test_create_site_sends_name_only_when_given():
    route = respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(
            201, json={"id": SITE_ID, "slug": "my-cafe", "url": "https://my-cafe.sites.test/", "version": 1}
        )
    )

    site = asyncio.run(client().create_site(FILES, "my-cafe"))
    assert json.loads(route.calls.last.request.content) == {"files": FILES, "name": "my-cafe"}
    assert site.url == "https://my-cafe.sites.test/"

    for empty in (None, ""):
        asyncio.run(client().create_site(FILES, empty))
        assert json.loads(route.calls.last.request.content) == {"files": FILES}


@respx.mock
@pytest.mark.parametrize("slug", [OLD_SLUG, "abc", "a" * 30, "calm-river-4821", "x9"])
def test_site_url_is_the_apis_whatever_the_slug(slug):
    url = f"https://whatever.example/{slug}/"
    respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(201, json={"id": SITE_ID, "slug": slug, "url": url, "version": 3})
    )

    site = asyncio.run(client().create_site(FILES))

    assert (site.slug, site.url) == (slug, url)


@respx.mock
@pytest.mark.parametrize(
    "status_code, code",
    [(400, "name_invalid"), (409, "name_unavailable"), (403, "name_not_allowed")],
)
def test_create_site_name_errors_are_passed_through(status_code, code):
    respx.post(f"{API_URL}/v1/sites").mock(
        return_value=httpx.Response(status_code, json={"error": {"code": code, "message": "the API's words"}})
    )

    with pytest.raises(AgenTackAPIError) as info:
        asyncio.run(client().create_site(FILES, "my-cafe"))

    assert (info.value.code, info.value.status_code, str(info.value)) == (code, status_code, f"{code}: the API's words")


@respx.mock
def test_check_name():
    body = {"name": "my-cafe", "available": False, "suggestion": "my-cafe-2"}
    route = respx.get(f"{API_URL}/v1/names/my-cafe").mock(return_value=httpx.Response(200, json=body))

    assert asyncio.run(client().check_name("my-cafe")) == body
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {API_KEY}"


@respx.mock
def test_check_name_quotes_the_name_into_one_path_segment():
    route = respx.get(f"{API_URL}/v1/names/a%2F..%2Fb").mock(
        return_value=httpx.Response(200, json={"name": "x", "available": True})
    )

    asyncio.run(client().check_name("a/../b"))

    assert route.called


@respx.mock
def test_list_sites():
    sites = [{"id": SITE_ID, "slug": OLD_SLUG, "url": "https://a.test/", "version": 1}]
    respx.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": sites}))

    assert asyncio.run(client().list_sites()) == sites


@respx.mock
def test_list_sites_bad_body():
    respx.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"nope": 1}))

    with pytest.raises(AgenTackAPIError, match="bad_response"):
        asyncio.run(client().list_sites())


@respx.mock
def test_rename_site_sends_patch():
    renamed = {"id": SITE_ID, "slug": "new-name", "url": "https://new-name.sites.test/", "version": 4}
    route = respx.patch(f"{API_URL}/v1/sites/{SITE_ID}").mock(return_value=httpx.Response(200, json=renamed))

    site = asyncio.run(client().rename_site(SITE_ID, "new-name"))

    assert site == Site(id=SITE_ID, slug="new-name", url="https://new-name.sites.test/", version=4)
    request = route.calls.last.request
    assert request.method == "PATCH"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert json.loads(request.content) == {"name": "new-name"}


@respx.mock
def test_rate_limited_keeps_retry_after():
    respx.patch(f"{API_URL}/v1/sites/{SITE_ID}").mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "3600"},
            json={"error": {"code": "rate_limited", "message": "renamed 5 times in 24 hours"}},
        )
    )

    with pytest.raises(AgenTackAPIError) as info:
        asyncio.run(client().rename_site(SITE_ID, "new-name"))

    assert info.value.retry_after == "3600"
    assert str(info.value) == "rate_limited: renamed 5 times in 24 hours (Retry-After: 3600 seconds)"


@respx.mock
def test_rename_site_bad_success_body():
    respx.patch(f"{API_URL}/v1/sites/{SITE_ID}").mock(return_value=httpx.Response(200, json={"id": SITE_ID}))

    with pytest.raises(AgenTackAPIError, match="bad_response"):
        asyncio.run(client().rename_site(SITE_ID, "new-name"))


# The internal key request: the optional "client" field (the app's name, for AgenTack's stats).

KEY_URL = "http://internal.test/internal/v1/accounts/key"


@pytest.mark.parametrize("name", [None, "", "   ", "\n\t", 42])
def test_key_body_leaves_out_a_missing_or_blank_client(name):
    assert key_request_body("a@example.com", name) == {"email": "a@example.com"}


def test_key_body_trims_and_cuts_the_client_to_200():
    assert key_request_body("a@example.com", "  Claude  ") == {"email": "a@example.com", "client": "Claude"}
    long = "x" * 250
    body = key_request_body("a@example.com", long)
    assert body["client"] == "x" * 200
    assert len(body["client"]) == 200


@respx.mock
def test_key_request_sends_the_client_name_without_logging_it(caplog):
    route = respx.post(KEY_URL).mock(return_value=httpx.Response(201, json={"key": "ap_k", "kind": "new", "sites": []}))
    key = asyncio.run(request_account_key("http://internal.test", "secret", "a@example.com", client="y" * 250))
    assert key == "ap_k"
    assert json.loads(route.calls.last.request.content) == {"email": "a@example.com", "client": "y" * 200}
    assert "ap_k" not in caplog.text and "a@example.com" not in caplog.text


@respx.mock
def test_key_request_without_a_client_sends_only_the_email():
    route = respx.post(KEY_URL).mock(return_value=httpx.Response(201, json={"key": "ap_k", "kind": "new", "sites": []}))
    asyncio.run(request_account_key("http://internal.test", "secret", "a@example.com"))
    assert json.loads(route.calls.last.request.content) == {"email": "a@example.com"}
