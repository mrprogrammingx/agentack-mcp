"""HTTP mode with OAuth: metadata, dynamic client registration, the magic-link sign-in,
tokens (PKCE, refresh rotation, reuse detection), and /mcp with OAuth tokens and raw keys.

Everything runs in-process. The test client speaks httpx2 through an ASGI transport, so
respx (which mocks httpx) only intercepts the server's own calls: AgenTack (the API and
the internal key endpoint) and Resend. No real network, no real email.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import json
import logging
import os
import re
import secrets
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
import respx
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mcp.server.auth.provider import construct_redirect_uri

from agentack_mcp import signin
from agentack_mcp.config import OAuthConfig
from agentack_mcp.server import build_oauth, http_app

PUBLIC = "https://mcp.test"
API_URL = "http://agentack.test"
INTERNAL_URL = "http://api.internal:8002"
INTERNAL_SECRET = "internal-secret-0123456789abcdef0123456789"
RESEND_KEY = "re_test_resend_key_123456"
EMAIL = "someone@example.org"
ACCOUNT_KEY = "ap_kept_" + "A" * 43
ROTATED_KEY = "ap_kept_" + "B" * 43
RAW_KEY = "ap_" + "R" * 43
REDIRECT = "https://client.test/callback"
CSP = "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'"
FILES = [{"path": "index.html", "content": "<h1>Hi</h1>"}]
KEPT_ACCOUNT = {
    "kind": "kept", "expires_at": None, "sites": {"used": 3, "limit": 3}, "updates": {"used": 4, "limit": 10},
    "uploads": {"max_files": 20, "max_file_bytes": 524288, "max_site_bytes": 2097152, "file_types": ["css", "html"],
                "rules": "https://example.com/rules"},
    "next_step": "This key has the free-trial limits. To have them lifted, email help@example.com.",
    "contact": "help@example.com",
}
CREATED = {"id": "s_1", "slug": "coffee", "url": "https://coffee.sites.test/", "version": 1}


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Hidden(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.fields: dict[str, str] = {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "input" and a.get("type") == "hidden":
            self.fields[a["name"]] = a["value"]


def hidden(html: str) -> dict[str, str]:
    parser = Hidden()
    parser.feed(html)
    return parser.fields


class SignedIn(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.refresh: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("class") == "button":
            self.links.append(a["href"])
        if tag == "meta" and a.get("http-equiv") == "refresh":
            self.refresh.append(a["content"])


def continue_url(r) -> str:
    """The signed-in page's Continue link (what the 303 Location used to be). The meta
    refresh goes to the same URL."""
    assert r.status_code == 200, r.text
    assert "You're signed in" in r.text
    parser = SignedIn()
    parser.feed(r.text)
    assert len(parser.links) == 1 and len(parser.refresh) == 1
    assert parser.refresh[0] == f"3;url={parser.links[0]}"
    return parser.links[0]


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("AGENTACK_API_URL", API_URL)
    monkeypatch.delenv("AGENTACK_API_KEY", raising=False)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def config(tmp_path):
    return OAuthConfig(
        public_url=PUBLIC,
        db_path=str(tmp_path / "mcp.db"),
        encryption_key=os.urandom(32),
        mail_from="AgenTack <noreply@example.com>",
        internal_url=INTERNAL_URL,
        internal_secret=INTERNAL_SECRET,
        resend_api_key=RESEND_KEY,
        client_ip_header="CF-Connecting-IP",
    )


@pytest.fixture
def mocks():
    """respx routes for Resend, the internal key endpoint, the key check and publishing."""
    with respx.mock(assert_all_called=False) as router:
        router.resend = router.post("https://api.resend.com/emails").mock(return_value=httpx.Response(200, json={"id": "e1"}))
        router.internal = router.post(f"{INTERNAL_URL}/internal/v1/accounts/key").mock(
            return_value=httpx.Response(201, json={"key": ACCOUNT_KEY, "kind": "kept", "sites": []})
        )
        router.check = router.get(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(200, json={"sites": []}))
        router.publish = router.post(f"{API_URL}/v1/sites").mock(return_value=httpx.Response(201, json=CREATED))
        router.account = router.get(f"{API_URL}/v1/account").mock(return_value=httpx.Response(200, json=KEPT_ACCOUNT))
        yield router


class Harness:
    """One browser (a cookie jar) and one OAuth client against the app."""

    def __init__(self, app, mocks) -> None:
        self.app = app
        self.mocks = mocks
        self.http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=PUBLIC)
        self.client: dict = {}

    def browser(self) -> httpx2.AsyncClient:
        """Another browser: no cookies."""
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url=PUBLIC)

    async def register(self, **extra) -> dict:
        body = {"redirect_uris": [REDIRECT], "client_name": "Test Client", **extra}
        r = await self.http.post("/register", json=body)
        assert r.status_code == 201, r.text
        self.client = r.json()
        return self.client

    async def authorize(self, challenge: str, **params) -> httpx2.Response:
        query = {
            "response_type": "code",
            "client_id": self.client["client_id"],
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "state-123",
            "resource": f"{PUBLIC}/mcp",
            **params,
        }
        return await self.http.get("/authorize", params=query)

    async def login_page(self, challenge: str) -> tuple[str, dict[str, str]]:
        r = await self.authorize(challenge)
        assert r.status_code == 302, r.text
        location = r.headers["location"]
        assert location.startswith(f"{PUBLIC}/auth/login?request=")
        page = await self.http.get(location)
        assert page.status_code == 200, page.text
        return page.text, hidden(page.text)

    async def submit_email(self, fields: dict[str, str], email: str = EMAIL, ip: str = "203.0.113.5", http=None):
        return await (http or self.http).post(
            "/auth/login", data={**fields, "email": email}, headers={"CF-Connecting-IP": ip}
        )

    def last_link(self) -> str:
        sent = json.loads(self.mocks.resend.calls.last.request.content)
        return re.search(r"https://mcp\.test/auth/verify\?token=[A-Za-z0-9_-]+", sent["text"])[0]

    async def confirm(self, link: str, http=None) -> httpx2.Response:
        http = http or self.http
        page = await http.get(link)
        assert page.status_code == 200, page.text
        return await http.post("/auth/verify", data=hidden(page.text))

    async def sign_in(self, email: str = EMAIL) -> tuple[str, str]:
        """authorize → email → link → confirm. Returns (code, verifier)."""
        verifier, challenge = pkce()
        _, fields = await self.login_page(challenge)
        r = await self.submit_email(fields, email)
        assert r.status_code == 200 and "Check your email" in r.text, r.text
        r = await self.confirm(self.last_link())
        location = urlsplit(continue_url(r))
        assert f"{location.scheme}://{location.netloc}{location.path}" == REDIRECT
        query = parse_qs(location.query)
        assert query["state"] == ["state-123"]
        return query["code"][0], verifier

    async def token(self, **form) -> httpx2.Response:
        base = {"client_id": self.client["client_id"], "client_secret": self.client.get("client_secret")}
        return await self.http.post("/token", data={k: v for k, v in {**base, **form}.items() if v is not None})

    async def exchange(self, code: str, verifier: str) -> dict:
        r = await self.token(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier)
        assert r.status_code == 200, r.text
        return r.json()

    async def tokens(self, email: str = EMAIL) -> dict:
        return await self.exchange(*await self.sign_in(email))

    async def mcp(self, bearer: str | None, call: bool = True, tool: str = "create_website"):
        headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.app), base_url=PUBLIC, headers=headers)
        async with http, Client(streamable_http_client(f"{PUBLIC}/mcp", http_client=http)) as client:
            tools = await client.list_tools()
            if not call:
                return tools, None
            result = await client.call_tool(tool, {"files": FILES} if tool == "create_website" else {})
        return tools, result


def run(config, clock, mocks, scenario, **app_kwargs):
    app = http_app(bind_host="0.0.0.0", oauth=build_oauth(config, clock=clock), **app_kwargs)

    async def main():
        async with app.router.lifespan_context(app):
            harness = Harness(app, mocks)
            async with harness.http:
                return await scenario(harness)

    return asyncio.run(main())


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "text", None))


# Metadata


def test_metadata_documents(config, clock, mocks):
    async def scenario(h: Harness):
        asm = (await h.http.get("/.well-known/oauth-authorization-server")).json()
        prm = (await h.http.get("/.well-known/oauth-protected-resource/mcp")).json()
        root = (await h.http.get("/.well-known/oauth-protected-resource")).json()
        return asm, prm, root

    asm, prm, root = run(config, clock, mocks, scenario)
    assert asm["issuer"] == PUBLIC
    assert asm["authorization_endpoint"] == f"{PUBLIC}/authorize"
    assert asm["token_endpoint"] == f"{PUBLIC}/token"
    assert asm["registration_endpoint"] == f"{PUBLIC}/register"
    assert asm["revocation_endpoint"] == f"{PUBLIC}/revoke"
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert asm["response_types_supported"] == ["code"]
    assert set(asm["grant_types_supported"]) == {"authorization_code", "refresh_token"}
    for doc in (prm, root):
        assert doc["resource"] == f"{PUBLIC}/mcp"
        assert doc["authorization_servers"] == [PUBLIC]


def test_metadata_for_the_public_host(config, clock, mocks):
    """The exact documents directories read, with the production address."""
    config = dataclasses.replace(config, public_url="https://mcp.agentack.app")

    async def scenario(h: Harness):
        prm = [await h.http.get(p) for p in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp")]
        asm = await h.http.get("/.well-known/oauth-authorization-server")
        init = await h.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            headers={"Accept": "application/json, text/event-stream"},
        )
        return prm, asm, init

    prm, asm, init = run(config, clock, mocks, scenario)
    for r in prm:
        assert r.status_code == 200
        doc = r.json()
        assert doc["resource"] == "https://mcp.agentack.app/mcp"
        assert doc["authorization_servers"] == ["https://mcp.agentack.app"]
        assert doc["bearer_methods_supported"] == ["header"]
    assert prm[0].json() == prm[1].json()
    meta = asm.json()
    assert meta["registration_endpoint"] == "https://mcp.agentack.app/register"
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert "refresh_token" in meta["grant_types_supported"]
    assert meta["token_endpoint_auth_methods_supported"] == ["client_secret_post", "client_secret_basic", "none"]
    assert init.status_code == 401
    assert (
        'resource_metadata="https://mcp.agentack.app/.well-known/oauth-protected-resource/mcp"'
        in init.headers["www-authenticate"]
    )
    assert init.headers["www-authenticate"].startswith("Bearer ")


def test_a_public_client_still_needs_its_pkce_verifier(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register(token_endpoint_auth_method="none")
        code, _ = await h.sign_in()
        return await h.token(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=pkce()[0])

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


# Dynamic client registration


@pytest.mark.parametrize("uri", ["https://claude.ai/api/mcp/auth_callback", "http://localhost:6274/oauth/callback", "http://127.0.0.1:33418/cb"])
def test_registration_accepts_https_and_local_http(config, clock, mocks, uri):
    async def scenario(h: Harness):
        return await h.http.post("/register", json={"redirect_uris": [uri], "client_name": "X"})

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["client_id"] and body["redirect_uris"] == [uri] and body["scope"] == "publish"


@pytest.mark.parametrize(
    "uri", ["http://evil.test/cb", "javascript:alert(1)", "cursor://callback", "https://client.test/cb#frag", "ftp://x.test/cb"]
)
def test_registration_refuses_other_redirect_uris(config, clock, mocks, uri):
    async def scenario(h: Harness):
        return await h.http.post("/register", json={"redirect_uris": [uri]})

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400, r.text
    assert r.json()["error"] in ("invalid_redirect_uri", "invalid_client_metadata")


def test_registration_is_rate_limited_per_ip(config, clock, mocks):
    async def scenario(h: Harness):
        codes = []
        for _ in range(11):
            r = await h.http.post("/register", json={"redirect_uris": [REDIRECT]}, headers={"CF-Connecting-IP": "198.51.100.1"})
            codes.append(r.status_code)
        other = await h.http.post("/register", json={"redirect_uris": [REDIRECT]}, headers={"CF-Connecting-IP": "198.51.100.2"})
        clock.advance(3601)
        later = await h.http.post("/register", json={"redirect_uris": [REDIRECT]}, headers={"CF-Connecting-IP": "198.51.100.1"})
        return codes, other.status_code, later.status_code

    codes, other, later = run(config, clock, mocks, scenario)
    assert codes == [201] * 10 + [429]
    assert other == 201 and later == 201


# /authorize


def test_authorize_checks_redirect_uri_resource_and_pkce(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, challenge = pkce()
        wrong_uri = await h.authorize(challenge, redirect_uri="https://client.test/other")
        wrong_resource = await h.authorize(challenge, resource="https://elsewhere.test/mcp")
        plain = await h.authorize(challenge, code_challenge_method="plain")
        short = await h.authorize("abc")
        unknown = await h.http.get("/authorize", params={"response_type": "code", "client_id": "nope", "code_challenge": challenge})
        return wrong_uri, wrong_resource, plain, short, unknown

    wrong_uri, wrong_resource, plain, short, unknown = run(config, clock, mocks, scenario)
    assert wrong_uri.status_code == 400  # never redirected to an unregistered URI
    assert wrong_resource.status_code == 302 and "error=invalid_target" in wrong_resource.headers["location"]
    assert plain.status_code == 302 and "error=invalid_request" in plain.headers["location"]
    assert short.status_code == 302 and "error=invalid_request" in short.headers["location"]
    assert unknown.status_code == 400


def test_sign_in_page(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        r = await h.authorize(pkce()[1])
        return await h.http.get(r.headers["location"])

    page = run(config, clock, mocks, scenario)
    assert "Test Client" in page.text
    assert "will publish websites with your AgenTack account" in page.text
    assert 'type="email"' in page.text and "client.test" in page.text
    assert page.headers["content-security-policy"] == CSP
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "<script" not in page.text and "http" not in page.text.split("<body>")[1].replace("client.test", "")
    cookie = page.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Secure" in cookie and "Path=/auth" in cookie


def test_client_name_is_escaped(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register(client_name='<img src=x onerror=alert(1)>"')
        r = await h.authorize(pkce()[1])
        return (await h.http.get(r.headers["location"])).text

    html = run(config, clock, mocks, scenario)
    assert "<img" not in html and "&lt;img" in html


# The whole flow


def test_full_flow_publishes_with_the_accounts_key(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        tokens = await h.tokens()
        tools, result = await h.mcp(tokens["access_token"])
        return tokens, tools, result

    tokens, tools, result = run(config, clock, mocks, scenario)
    assert tokens["token_type"] == "Bearer" and tokens["expires_in"] == 3600 and tokens["scope"] == "publish"
    assert tokens["access_token"].startswith("apm_at_") and tokens["refresh_token"].startswith("apm_rt_")
    assert [t.name for t in tools.tools] == ["create_website", "rename_website", "update_website", "delete_website", "list_websites", "get_website", "check_site_name", "account_status"]
    assert not result.is_error and "https://coffee.sites.test/" in text_of(result)
    assert mocks.publish.calls.last.request.headers["Authorization"] == f"Bearer {ACCOUNT_KEY}"
    # The internal endpoint got the verified email and the internal secret.
    internal = mocks.internal.calls.last.request
    assert json.loads(internal.content) == {"email": EMAIL, "client": "Test Client"}
    assert internal.headers["Authorization"] == f"Bearer {INTERNAL_SECRET}"
    dumped = result.model_dump_json()
    assert ACCOUNT_KEY not in dumped and tokens["access_token"] not in dumped


def test_the_key_request_names_the_client_the_person_signs_in_through(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register(client_name="Claude")
        await h.sign_in()

    run(config, clock, mocks, scenario)
    assert json.loads(mocks.internal.calls.last.request.content) == {"email": EMAIL, "client": "Claude"}


@pytest.mark.parametrize("name", [None, "", "   "])
def test_a_client_without_a_name_sends_no_client_field(config, clock, mocks, name):
    async def scenario(h: Harness):
        await h.register(client_name=name)
        await h.sign_in()

    run(config, clock, mocks, scenario)
    assert json.loads(mocks.internal.calls.last.request.content) == {"email": EMAIL}


def test_the_email(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields, "  SomeOne@Example.ORG ")
        return json.loads(mocks.resend.calls.last.request.content), mocks.resend.calls.last.request.headers

    sent, headers = run(config, clock, mocks, scenario)
    assert headers["Authorization"] == f"Bearer {RESEND_KEY}"
    assert sent["from"] == "AgenTack <noreply@example.com>"
    assert sent["to"] == [EMAIL]
    assert sent["subject"] == "Sign in to AgenTack"
    for body in (sent["text"], sent["html"]):
        assert "https://mcp.test/auth/verify?token=" in body
        assert "expires in 15 minutes" in body
        assert "If you didn't ask to sign in, ignore this email" in body


def test_second_login_reuses_the_stored_key(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        first = await h.tokens()
        second = await h.tokens()
        await h.mcp(second["access_token"])
        return first, second

    first, second = run(config, clock, mocks, scenario)
    assert mocks.internal.call_count == 1
    assert mocks.check.call_count == 1  # the stored key was checked once, on the second sign-in
    assert first["access_token"] != second["access_token"]
    assert mocks.publish.calls.last.request.headers["Authorization"] == f"Bearer {ACCOUNT_KEY}"


def test_a_stored_key_agentack_refuses_is_replaced(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        await h.tokens()
        mocks.check.mock(return_value=httpx.Response(401, json={"error": {"code": "unauthorized", "message": "invalid API key"}}))
        mocks.internal.mock(return_value=httpx.Response(200, json={"key": ROTATED_KEY, "kind": "kept", "sites": []}))
        tokens = await h.tokens()
        await h.mcp(tokens["access_token"])

    run(config, clock, mocks, scenario)
    assert mocks.internal.call_count == 2
    assert mocks.publish.calls.last.request.headers["Authorization"] == f"Bearer {ROTATED_KEY}"


def test_a_revoked_account_gets_a_clear_page(config, clock, mocks):
    mocks.internal.mock(return_value=httpx.Response(403, json={"error": {"code": "key_revoked", "message": "x"}}))

    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        return await h.confirm(h.last_link())

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 403 and "disabled" in r.text


def test_agentack_unreachable_is_a_502_page(config, clock, mocks):
    mocks.internal.mock(side_effect=httpx.ConnectError("down"))

    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        return await h.confirm(h.last_link())

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 502 and r.headers["content-security-policy"] == CSP


def test_a_public_client_without_a_secret_works(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register(token_endpoint_auth_method="none")
        assert "client_secret" not in h.client
        tokens = await h.tokens()
        return (await h.mcp(tokens["access_token"]))[1]

    assert not run(config, clock, mocks, scenario).is_error


# Codes and PKCE


def test_wrong_pkce_verifier_is_refused(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        code, _ = await h.sign_in()
        return await h.token(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=pkce()[0])

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_a_code_works_once_and_its_replay_revokes_the_tokens(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        code, verifier = await h.sign_in()
        tokens = await h.exchange(code, verifier)
        again = await h.token(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier)
        mcp = await h.http.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={})
        return again, mcp

    again, mcp = run(config, clock, mocks, scenario)
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"
    assert mcp.status_code == 401


def test_codes_expire_after_5_minutes(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        code, verifier = await h.sign_in()
        clock.advance(301)
        return await h.token(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier)

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_a_code_is_bound_to_its_client(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        code, verifier = await h.sign_in()
        await h.register()  # another client
        return await h.token(grant_type="authorization_code", code=code, redirect_uri=REDIRECT, code_verifier=verifier)

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


# Access and refresh tokens


def test_access_tokens_expire_after_an_hour(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        tokens = await h.tokens()
        clock.advance(3601)
        return await h.http.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={})

    assert run(config, clock, mocks, scenario).status_code == 401


def test_refresh_rotates_and_reuse_revokes_the_family(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        first = await h.tokens()
        r = await h.token(grant_type="refresh_token", refresh_token=first["refresh_token"])
        assert r.status_code == 200, r.text
        second = r.json()
        works = (await h.mcp(second["access_token"]))[1]
        # The old refresh token again: reuse. The whole family dies, the new tokens too.
        reuse = await h.token(grant_type="refresh_token", refresh_token=first["refresh_token"])
        after = await h.token(grant_type="refresh_token", refresh_token=second["refresh_token"])
        mcp = await h.http.post("/mcp", headers={"Authorization": f"Bearer {second['access_token']}"}, json={})
        return first, second, works, reuse, after, mcp

    first, second, works, reuse, after, mcp = run(config, clock, mocks, scenario)
    assert second["refresh_token"] != first["refresh_token"] and second["access_token"] != first["access_token"]
    assert not works.is_error
    assert reuse.status_code == 400 and reuse.json()["error"] == "invalid_grant"
    assert after.status_code == 400 and after.json()["error"] == "invalid_grant"
    assert mcp.status_code == 401


def test_other_sign_ins_survive_a_reuse(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        a = await h.tokens()
        b = await h.tokens()
        await h.token(grant_type="refresh_token", refresh_token=a["refresh_token"])
        await h.token(grant_type="refresh_token", refresh_token=a["refresh_token"])  # reuse of a's chain
        return (await h.mcp(b["access_token"]))[1]

    assert not run(config, clock, mocks, scenario).is_error


def test_refresh_tokens_expire_after_30_days(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        tokens = await h.tokens()
        clock.advance(30 * 86400 + 1)
        return await h.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"


def test_revoke_ends_the_sign_in(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        tokens = await h.tokens()
        r = await h.http.post(
            "/revoke",
            data={"token": tokens["refresh_token"], "client_id": h.client["client_id"], "client_secret": h.client["client_secret"]},
        )
        mcp = await h.http.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={})
        refresh = await h.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        return r, mcp, refresh

    r, mcp, refresh = run(config, clock, mocks, scenario)
    assert r.status_code == 200 and mcp.status_code == 401 and refresh.status_code == 400


# Magic links


def test_a_magic_link_works_once(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        link = h.last_link()
        page = await h.http.get(link)
        form = hidden(page.text)
        first = await h.http.post("/auth/verify", data=form)
        again_get = await h.http.get(link)
        again_post = await h.http.post("/auth/verify", data=form)
        return first, again_get, again_post

    first, again_get, again_post = run(config, clock, mocks, scenario)
    assert continue_url(first)
    assert again_get.status_code == 400 and "work any more" in again_get.text
    assert again_post.status_code == 400
    assert mocks.internal.call_count == 1


def test_a_magic_link_expires_after_15_minutes(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        link = h.last_link()
        page = await h.http.get(link)
        clock.advance(15 * 60 + 1)
        return await h.http.get(link), await h.http.post("/auth/verify", data=hidden(page.text))

    get, post = run(config, clock, mocks, scenario)
    assert get.status_code == 400 and post.status_code == 400
    assert mocks.internal.call_count == 0


def test_opening_the_link_does_not_use_it(config, clock, mocks):
    # Mail scanners fetch links: a GET only shows the button.
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        link = h.last_link()
        for _ in range(3):
            page = await h.http.get(link)
        return page, await h.http.post("/auth/verify", data=hidden(page.text))

    page, post = run(config, clock, mocks, scenario)
    assert "Sign in to Test Client?" in page.text and continue_url(post)
    # The confirm page may submit to the client's origin (its redirect follows the POST).
    assert page.headers["content-security-policy"] == CSP.replace(
        "form-action 'self'", "form-action 'self' https://client.test"
    ).replace("default-src 'none';", "default-src 'none'; script-src 'self'; connect-src 'self';")


def test_the_link_only_works_in_the_browser_that_asked(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        link = h.last_link()
        own_page = await h.http.get(link)
        async with h.browser() as other:
            get = await other.get(link)
            post = await other.post("/auth/verify", data=hidden(own_page.text))
        return get, post

    get, post = run(config, clock, mocks, scenario)
    assert get.status_code == 400 and "same browser" in get.text
    assert post.status_code == 400
    assert mocks.internal.call_count == 0


def test_an_expired_sign_in_request_cannot_finish(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        clock.advance(15 * 60 + 1)
        return await h.submit_email(fields)

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400 and "expired" in r.text
    assert mocks.resend.call_count == 0


# Rate limits, enumeration, CSRF


def test_three_links_per_email_per_hour(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        codes = []
        for i in range(4):
            _, fields = await h.login_page(pkce()[1])
            codes.append((await h.submit_email(fields, ip=f"203.0.113.{i}")).status_code)
        _, fields = await h.login_page(pkce()[1])
        other = (await h.submit_email(fields, "other@example.org")).status_code
        clock.advance(3601)
        _, fields = await h.login_page(pkce()[1])
        later = (await h.submit_email(fields)).status_code
        return codes, other, later

    codes, other, later = run(config, clock, mocks, scenario)
    assert codes == [200, 200, 200, 429]
    assert other == 200 and later == 200
    assert mocks.resend.call_count == 5


def test_ten_links_per_ip_per_hour(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        codes = []
        for i in range(11):
            _, fields = await h.login_page(pkce()[1])
            codes.append((await h.submit_email(fields, f"user{i}@example.org", ip="198.51.100.9")).status_code)
        return codes

    codes = run(config, clock, mocks, scenario)
    assert codes == [200] * 10 + [429]


def test_responses_do_not_tell_whether_an_account_exists(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        await h.tokens()  # EMAIL now has an account
        _, fields = await h.login_page(pkce()[1])
        known = await h.submit_email(fields)
        _, fields = await h.login_page(pkce()[1])
        unknown = await h.submit_email(fields, "nobody@example.org")
        return known, unknown

    known, unknown = run(config, clock, mocks, scenario)
    assert known.status_code == unknown.status_code == 200
    # Equal apart from the per-sign-in token the polling script carries.
    mask = lambda text: re.sub(r'data-(finish|tab)="[0-9a-f]+"', r'data-\1=""', text)  # noqa: E731
    assert mask(known.text) == mask(unknown.text)
    assert EMAIL not in known.text


def test_csrf_is_checked_on_every_form(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        bad_login = await h.submit_email({**fields, "csrf": "0" * 64})
        no_csrf = await h.submit_email({k: v for k, v in fields.items() if k != "csrf"})
        async with h.browser() as other:  # the right token, but not this browser's cookie
            no_cookie = await h.submit_email(fields, http=other)
        await h.submit_email(fields)
        page = await h.http.get(h.last_link())
        form = hidden(page.text)
        bad_verify = await h.http.post("/auth/verify", data={**form, "csrf": "0" * 64})
        good = await h.http.post("/auth/verify", data=form)
        return bad_login, no_csrf, no_cookie, bad_verify, good

    bad_login, no_csrf, no_cookie, bad_verify, good = run(config, clock, mocks, scenario)
    for r in (bad_login, no_csrf, no_cookie, bad_verify):
        assert r.status_code == 400 and "form has expired" in r.text
    assert continue_url(good)
    assert mocks.resend.call_count == 1


def test_an_invalid_email_shows_the_form_again(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        return await h.submit_email(fields, "not-an-email")

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 422 and "look like an email address" in r.text and 'type="email"' in r.text
    assert mocks.resend.call_count == 0


def test_a_mail_failure_is_a_503_page(config, clock, mocks):
    mocks.resend.mock(return_value=httpx.Response(500, json={"message": "down"}))

    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        return await h.submit_email(fields)

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 503 and "send the email" in r.text


def test_forms_refuse_large_or_odd_bodies(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        big = await h.http.post("/auth/login", data={**fields, "email": "a" * 9000 + "@example.org"})
        as_json = await h.http.post("/auth/login", json={**fields, "email": EMAIL})
        return big, as_json

    big, as_json = run(config, clock, mocks, scenario)
    assert big.status_code == 400 and as_json.status_code == 400
    assert mocks.resend.call_count == 0


# /mcp


def test_mcp_without_a_token_is_401_with_resource_metadata(config, clock, mocks):
    async def scenario(h: Harness):
        return (
            await h.http.post("/mcp", json={}),
            await h.http.post("/mcp", json={}, headers={"Authorization": "Bearer apm_at_not-a-real-token"}),
            await h.http.post("/mcp", json={}, headers={"Authorization": "Basic abc"}),
        )

    for r in run(config, clock, mocks, scenario):
        assert r.status_code == 401
        assert r.headers["www-authenticate"].startswith("Bearer ")
        assert f'resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]


def test_raw_agentack_keys_still_work(config, clock, mocks):
    async def scenario(h: Harness):
        return await h.mcp(RAW_KEY)

    tools, result = run(config, clock, mocks, scenario)
    assert [t.name for t in tools.tools] == ["create_website", "rename_website", "update_website", "delete_website", "list_websites", "get_website", "check_site_name", "account_status"]
    assert not result.is_error
    assert mocks.publish.calls.last.request.headers["Authorization"] == f"Bearer {RAW_KEY}"
    assert RAW_KEY not in result.model_dump_json()


def test_get_on_mcp_still_answers_405(config, clock, mocks):
    async def scenario(h: Harness):
        return await h.http.get("/mcp", headers={"Accept": "text/event-stream"})

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 405 and r.headers["allow"] == "POST"


def test_healthz_needs_no_token(config, clock, mocks):
    async def scenario(h: Harness):
        return await h.http.get("/healthz")

    assert run(config, clock, mocks, scenario).text == "ok"


def test_a_deleted_account_cannot_publish(config, clock, mocks, monkeypatch, capsys):
    from agentack_mcp.server import main

    async def scenario(h: Harness):
        await h.register()
        tokens = await h.tokens()
        monkeypatch.setenv("MCP_DB_PATH", config.db_path)
        monkeypatch.setenv("MCP_ENCRYPTION_KEY", base64.b64encode(config.encryption_key).decode())
        with pytest.raises(SystemExit) as exit_:
            main(["delete-account", "  SOMEONE@example.org "])
        assert exit_.value.code == 0
        r = await h.http.post("/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}, json={})
        refresh = await h.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        return r, refresh

    r, refresh = run(config, clock, mocks, scenario)
    assert r.status_code == 401 and refresh.status_code == 400
    out = capsys.readouterr().out
    assert "Deleted the account" in out and EMAIL not in out


# Finishing in the tab where sign-in started


class Script(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.scripts: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.scripts.append(dict(attrs))


def finish_token(page_text: str) -> str:
    parser = Script()
    parser.feed(page_text)
    assert len(parser.scripts) == 1 and parser.scripts[0]["src"] == "/auth/login.js"
    return parser.scripts[0]["data-finish"]


async def check_email(h: Harness):
    """register → authorize → email. Returns (the "Check your email" page, verifier)."""
    await h.register()
    verifier, challenge = pkce()
    _, fields = await h.login_page(challenge)
    r = await h.submit_email(fields)
    assert r.status_code == 200 and "Check your email" in r.text, r.text
    return r, verifier


def code_from(location: str) -> str:
    parts = urlsplit(location)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == REDIRECT
    query = parse_qs(parts.query)
    assert query["state"] == ["state-123"]
    return query["code"][0]


def test_check_email_page_polls_with_a_same_origin_script(config, clock, mocks):
    async def scenario(h: Harness):
        r, _ = await check_email(h)
        js = await h.http.get("/auth/login.js")
        return r, js

    r, js = run(config, clock, mocks, scenario)
    assert "Keep this tab open. It continues by itself after you click the link." in r.text.replace("<strong>", "").replace("</strong>", "")
    assert "Don't request another email; the newest link replaces older ones." in r.text
    assert r.headers["content-security-policy"] == CSP.replace(
        "default-src 'none';", "default-src 'none'; script-src 'self'; connect-src 'self';"
    )
    assert "<script>" not in r.text and "onload" not in r.text  # nothing inline
    cookie = r.headers.get_list("set-cookie") if hasattr(r.headers, "get_list") else [r.headers["set-cookie"]]
    pending = [c for c in cookie if c.startswith("ap_pending=")]
    assert len(pending) == 1
    lowered = pending[0].lower()
    assert "httponly" in lowered and "secure" in lowered and "samesite=lax" in lowered and "path=/auth" in lowered
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert "/auth/login/status" in js.text and "2000" in js.text and "15 * 60 * 1000" in js.text
    assert 'addEventListener("visibilitychange"' in js.text and 'addEventListener("focus", poll)' in js.text
    assert "document.hidden) { poll(); }" in js.text  # polls on becoming visible; never pauses while hidden


def test_status_is_pending_then_confirmed_and_says_nothing_else(config, clock, mocks):
    async def scenario(h: Harness):
        await check_email(h)
        before = await h.http.get("/auth/login/status")
        page = await h.http.get(h.last_link())
        await h.http.post("/auth/verify", data=hidden(page.text))
        after = await h.http.get("/auth/login/status")
        return before, after

    before, after = run(config, clock, mocks, scenario)
    assert before.status_code == 200 and before.json() == {"status": "pending"}
    assert after.status_code == 200 and after.json() == {"status": "confirmed"}
    assert before.headers["cache-control"] == "no-store"


def test_same_tab_flow_still_finishes_in_the_link_tab(config, clock, mocks):
    # No tab polls (the link was opened where sign-in started): the link tab gets the code.
    async def scenario(h: Harness):
        _, verifier = await check_email(h)
        r = await h.confirm(h.last_link())
        code = parse_qs(urlsplit(continue_url(r)).query)["code"][0]
        tokens = await h.exchange(code, verifier)
        status = await h.http.get("/auth/login/status")
        return tokens, status

    tokens, status = run(config, clock, mocks, scenario)
    assert tokens["access_token"]
    assert status.json() == {"status": "confirmed"}


def test_different_tab_flow_sends_the_code_to_the_original_tab(config, clock, mocks):
    async def scenario(h: Harness):
        r, verifier = await check_email(h)
        finish = finish_token(r.text)
        assert (await h.http.get("/auth/login/status")).json() == {"status": "pending"}  # the first tab polls
        link_tab = await h.confirm(h.last_link())  # same browser, another tab
        clock.advance(2)
        status = await h.http.get("/auth/login/status")
        done = await h.http.get("/auth/login/finish", params={"csrf": finish})
        code = code_from(done.headers["location"])
        tokens = await h.exchange(code, verifier)
        again = await h.http.get("/auth/login/finish", params={"csrf": finish})
        clock.advance(20)
        link_later = await h.http.get("/auth/login/continue")
        return link_tab, status, done, tokens, again, link_later

    link_tab, status, done, tokens, again, link_later = run(config, clock, mocks, scenario)
    assert link_tab.status_code == 200
    assert "You're signed in. Go back to the tab where you started; you can close this one." in link_tab.text.replace("&#x27;", "'")
    assert "code=" not in link_tab.text
    assert "20;url=/auth/login/continue" in link_tab.text
    assert status.json() == {"status": "confirmed"}
    assert done.status_code == 303 and done.headers["cache-control"] == "no-store"
    assert tokens["access_token"]
    assert again.status_code == 200 and "other tab" in again.text and "code=" not in again.text
    assert "Continue here" not in link_later.text and "Go back to the tab" in link_later.text.replace("&#x27;", "'")


def test_two_tabs_cannot_both_get_a_code(config, clock, mocks):
    async def scenario(h: Harness):
        r, _ = await check_email(h)
        finish = finish_token(r.text)
        await h.http.get("/auth/login/status")
        await h.confirm(h.last_link())
        clock.advance(21)  # the link tab may now offer Continue here
        offer = await h.http.get("/auth/login/continue")
        form = hidden(offer.text)
        # Both tabs go for the code at once.
        origin, link = await asyncio.gather(
            h.http.get("/auth/login/finish", params={"csrf": finish}),
            h.http.post("/auth/login/continue", data=form),
        )
        replay = await h.http.post("/auth/login/continue", data=form)
        return offer, origin, link, replay

    offer, origin, link, replay = run(config, clock, mocks, scenario)
    assert "Continue here" in offer.text
    got_code = [origin.status_code == 303, "code=" in link.text]
    assert got_code.count(True) == 1, (origin.status_code, link.text)
    assert "code=" not in replay.text and replay.status_code == 200
    codes = [r for r in [origin.headers.get("location", ""), link.text] if "code=" in r]
    assert len(codes) == 1


def test_polling_without_the_cookie_is_404(config, clock, mocks):
    async def scenario(h: Harness):
        await check_email(h)
        async with h.browser() as other:
            none = await other.get("/auth/login/status")
            other.cookies.set("ap_pending", "made-up", domain="mcp.test", path="/auth")
            other.cookies.set("ap_signin", "made-up", domain="mcp.test", path="/auth")
            wrong = await other.get("/auth/login/status")
        # The right attempt id in another browser (no matching ap_signin) is refused too.
        stolen = h.http.cookies.get("ap_pending")
        async with h.browser() as thief:
            thief.cookies.set("ap_pending", stolen, domain="mcp.test", path="/auth")
            elsewhere = await thief.get("/auth/login/status")
        return none, wrong, elsewhere

    none, wrong, elsewhere = run(config, clock, mocks, scenario)
    for r in (none, wrong, elsewhere):
        assert r.status_code == 404 and r.content == b""


def test_status_is_expired_after_15_minutes(config, clock, mocks):
    async def scenario(h: Harness):
        r, _ = await check_email(h)
        clock.advance(15 * 60 + 1)
        status = await h.http.get("/auth/login/status")
        finish = await h.http.get("/auth/login/finish", params={"csrf": finish_token(r.text)})
        return status, finish

    status, finish = run(config, clock, mocks, scenario)
    assert status.json() == {"status": "expired"}
    assert finish.status_code == 400 and "location" not in finish.headers


def test_a_poll_minutes_before_confirmation_still_sends_the_code_to_the_original_tab(config, clock, mocks):
    # A background tab may poll only about once a minute: an old poll still counts.
    async def scenario(h: Harness):
        r, verifier = await check_email(h)
        await h.http.get("/auth/login/status")
        clock.advance(3 * 60)
        link_tab = await h.confirm(h.last_link())
        clock.advance(15)  # the person switches back: the tab polls at once
        status = await h.http.get("/auth/login/status")
        done = await h.http.get("/auth/login/finish", params={"csrf": finish_token(r.text)})
        tokens = await h.exchange(code_from(done.headers["location"]), verifier)
        clock.advance(20)
        link_later = await h.http.get("/auth/login/continue")
        return link_tab, status, done, tokens, link_later

    link_tab, status, done, tokens, link_later = run(config, clock, mocks, scenario)
    assert "Go back to the tab" in link_tab.text.replace("&#x27;", "'") and "code=" not in link_tab.text
    assert status.json() == {"status": "confirmed"}
    assert done.status_code == 303 and tokens["access_token"]
    assert "Continue here" not in link_later.text


def test_continue_here_after_20_seconds_when_the_original_tab_never_takes_the_code(config, clock, mocks):
    async def scenario(h: Harness):
        _, verifier = await check_email(h)
        await h.http.get("/auth/login/status")  # the page loaded and polled once, then was closed
        link_tab = await h.confirm(h.last_link())
        clock.advance(19)
        early = await h.http.get("/auth/login/continue")
        clock.advance(1)
        offer = await h.http.get("/auth/login/continue")
        r = await h.http.post("/auth/login/continue", data=hidden(offer.text))
        code = parse_qs(urlsplit(continue_url(r)).query)["code"][0]
        tokens = await h.exchange(code, verifier)
        # The original tab comes back too late: the code is gone.
        late = await h.http.get("/auth/login/status")
        return link_tab, early, offer, tokens, late

    link_tab, early, offer, tokens, late = run(config, clock, mocks, scenario)
    assert "Go back to the tab" in link_tab.text.replace("&#x27;", "'")
    assert "Continue here" not in early.text and "1;url=/auth/login/continue" in early.text
    assert offer.status_code == 200 and "Continue here" in offer.text
    assert tokens["access_token"]
    assert late.json() == {"status": "confirmed"}


def test_continue_here_works_when_the_original_tab_never_polled(config, clock, mocks):
    # No poll at all (same tab, or scripts off there): the link tab finishes with no wait,
    # and Continue here then can't hand out a second code.
    async def scenario(h: Harness):
        r, verifier = await check_email(h)
        link_tab = await h.confirm(h.last_link())
        tokens = await h.exchange(parse_qs(urlsplit(continue_url(link_tab)).query)["code"][0], verifier)
        clock.advance(21)
        after = await h.http.get("/auth/login/continue")
        finish = await h.http.get("/auth/login/finish", params={"csrf": finish_token(r.text)})
        return tokens, after, finish

    tokens, after, finish = run(config, clock, mocks, scenario)
    assert tokens["access_token"]
    assert "Continue here" not in after.text and "code=" not in after.text
    assert finish.status_code == 200 and "location" not in finish.headers


def tab_marker(page_text: str, src: str) -> str:
    parser = Script()
    parser.feed(page_text)
    found = [s for s in parser.scripts if s.get("src") == src]
    assert len(found) == 1
    return found[0]["data-tab"]


def test_the_link_page_gets_the_same_tab_marker_but_never_the_cookie_id(config, clock, mocks):
    async def scenario(h: Harness):
        r, _ = await check_email(h)
        link_page = await h.http.get(h.last_link())
        js = await h.http.get("/auth/verify.js")
        return r, link_page, js, h.http.cookies.get("ap_pending")

    r, link_page, js, attempt_id = run(config, clock, mocks, scenario)
    marker = tab_marker(r.text, "/auth/login.js")
    assert marker == tab_marker(link_page.text, "/auth/verify.js")
    assert attempt_id not in r.text and attempt_id not in link_page.text
    assert "<script>" not in link_page.text and 'id="signin-form"' in link_page.text
    assert "same_tab" not in hidden(link_page.text)  # only the script adds it
    assert js.status_code == 200 and "sessionStorage" in js.text and '"same_tab"' in js.text


def test_same_tab_flag_finishes_at_once_even_after_polling(config, clock, mocks):
    async def scenario(h: Harness):
        _, verifier = await check_email(h)
        await h.http.get("/auth/login/status")  # the page polled on load, in this same tab
        page = await h.http.get(h.last_link())
        r = await h.http.post("/auth/verify", data={**hidden(page.text), "same_tab": "1"})
        tokens = await h.exchange(parse_qs(urlsplit(continue_url(r)).query)["code"][0], verifier)
        return r, tokens

    r, tokens = run(config, clock, mocks, scenario)
    assert "Go back to the tab" not in r.text.replace("&#x27;", "'")
    assert tokens["access_token"]


def test_without_the_flag_a_polled_sign_in_still_goes_back(config, clock, mocks):
    async def scenario(h: Harness):
        await check_email(h)
        await h.http.get("/auth/login/status")
        return await h.confirm(h.last_link())

    r = run(config, clock, mocks, scenario)
    assert "Go back to the tab" in r.text.replace("&#x27;", "'") and "code=" not in r.text


def test_same_tab_flag_cannot_give_out_a_second_code(config, clock, mocks):
    async def scenario(h: Harness):
        r, verifier = await check_email(h)
        await h.http.get("/auth/login/status")
        page = await h.http.get(h.last_link())
        form = hidden(page.text)
        await h.http.post("/auth/verify", data=form)  # another tab confirmed: Go back
        done = await h.http.get("/auth/login/finish", params={"csrf": finish_token(r.text)})
        tokens = await h.exchange(code_from(done.headers["location"]), verifier)
        replay = await h.http.post("/auth/verify", data={**form, "same_tab": "1"})
        return tokens, replay

    tokens, replay = run(config, clock, mocks, scenario)
    assert tokens["access_token"]
    assert replay.status_code == 400 and "code=" not in replay.text


def test_after_a_same_tab_finish_the_original_tab_gets_no_code(config, clock, mocks):
    async def scenario(h: Harness):
        r, _ = await check_email(h)
        await h.http.get("/auth/login/status")
        page = await h.http.get(h.last_link())
        confirm = await h.http.post("/auth/verify", data={**hidden(page.text), "same_tab": "1"})
        origin = await h.http.get("/auth/login/finish", params={"csrf": finish_token(r.text)})
        return confirm, origin

    confirm, origin = run(config, clock, mocks, scenario)
    assert continue_url(confirm)
    assert origin.status_code == 200 and "location" not in origin.headers and "code=" not in origin.text


def test_finish_needs_the_pages_token(config, clock, mocks):
    async def scenario(h: Harness):
        await check_email(h)
        await h.http.get("/auth/login/status")
        await h.confirm(h.last_link())
        return await h.http.get("/auth/login/finish", params={"csrf": "0" * 64})

    r = run(config, clock, mocks, scenario)
    assert r.status_code == 400 and "location" not in r.headers


def test_a_new_email_replaces_the_older_link(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        old = h.last_link()
        await h.submit_email(fields)
        return await h.http.get(old), await h.http.get(h.last_link())

    old, new = run(config, clock, mocks, scenario)
    assert old.status_code == 400 and new.status_code == 200


# Nothing secret in responses or logs


def test_no_secret_reaches_the_logs_or_the_pages(config, clock, mocks, caplog):
    caplog.set_level(logging.DEBUG)
    seen: dict[str, str] = {}

    async def scenario(h: Harness):
        await h.register()
        verifier, challenge = pkce()
        _, fields = await h.login_page(challenge)
        email_page = await h.submit_email(fields)
        link = h.last_link()
        confirm_page = await h.http.get(link)
        r = await h.http.post("/auth/verify", data=hidden(confirm_page.text))
        code = parse_qs(urlsplit(continue_url(r)).query)["code"][0]
        tokens = await h.exchange(code, verifier)
        refreshed = (await h.token(grant_type="refresh_token", refresh_token=tokens["refresh_token"])).json()
        _, result = await h.mcp(refreshed["access_token"])
        seen.update(
            link_token=link.split("=", 1)[1], code=code, access=tokens["access_token"], refresh=tokens["refresh_token"],
            access2=refreshed["access_token"], refresh2=refreshed["refresh_token"], client_secret=h.client["client_secret"],
        )
        return [email_page.text, confirm_page.text, result.model_dump_json()]

    pages = run(config, clock, mocks, scenario)
    # The server's own log lines (the test's httpx2 client logs the URLs it requests itself).
    server_log = "\n".join(f"{r.name} {r.getMessage()}" for r in caplog.records if not r.name.startswith("httpx2"))
    assert "sign-in completed" in server_log
    secrets_ = [*seen.values(), EMAIL, ACCOUNT_KEY, INTERNAL_SECRET, RESEND_KEY, base64.b64encode(config.encryption_key).decode()]
    for secret in secrets_:
        assert secret not in server_log, secret
    for secret in [ACCOUNT_KEY, INTERNAL_SECRET, RESEND_KEY, EMAIL, seen["access2"]]:
        for text in pages:
            assert secret not in text


def test_the_database_holds_no_secret_in_the_clear(config, clock, mocks):
    seen = {}

    async def scenario(h: Harness):
        await h.register()
        tokens = await h.tokens()
        seen.update(tokens)
        seen["client_secret"] = h.client["client_secret"]

    run(config, clock, mocks, scenario)
    raw = b"".join(open(path, "rb").read() for path in (config.db_path, config.db_path + "-wal") if os.path.exists(path))
    for secret in [EMAIL, ACCOUNT_KEY, seen["access_token"], seen["refresh_token"], seen["client_secret"]]:
        assert secret.encode() not in raw, secret


# The signed-in page and account_status


TRIAL_ACCOUNT = {**KEPT_ACCOUNT, "kind": "trial", "expires_at": "2026-12-07T10:00:00Z", "sites": {"used": 0, "limit": 3}}
STANDARD_ACCOUNT = {
    "kind": "standard", "expires_at": None, "sites": {"used": 0, "limit": 10}, "updates": {"used": 0, "limit": None},
    "uploads": {"max_files": 100, "max_file_bytes": 1048576}, "next_step": None, "contact": None,
}


async def confirmed(h: Harness):
    await h.register()
    _, fields = await h.login_page(pkce()[1])
    await h.submit_email(fields)
    return await h.confirm(h.last_link())


@pytest.mark.parametrize(
    "account, line",
    [
        (TRIAL_ACCOUNT, "Your account can have up to 3 sites (free-account rules apply). Ask your AI app for your AgenTack account status anytime."),
        (KEPT_ACCOUNT, "Your account can have up to 3 sites (free-account rules apply). Ask your AI app for your AgenTack account status anytime."),
        (STANDARD_ACCOUNT, "Your account can have up to 10 sites. Ask your AI app for your AgenTack account status anytime."),
    ],
)
def test_signed_in_page_shows_the_keys_limits(config, clock, mocks, account, line):
    mocks.account.mock(return_value=httpx.Response(200, json=account))

    r = run(config, clock, mocks, confirmed)

    assert continue_url(r)
    assert f"<p>{line}</p>" in r.text
    assert mocks.account.calls.last.request.headers["Authorization"] == f"Bearer {ACCOUNT_KEY}"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="oops"),
        httpx.Response(401, json={"error": {"code": "key_expired", "message": "expired"}}),
        httpx.Response(200, json=["not", "an", "object"]),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ],
)
def test_sign_in_succeeds_when_the_account_call_fails(config, clock, mocks, response):
    if isinstance(response, Exception):
        mocks.account.mock(side_effect=response)
    else:
        mocks.account.mock(return_value=response)

    async def scenario(h: Harness):
        await h.register()
        return await h.exchange(*await h.sign_in())

    tokens = run(config, clock, mocks, scenario)
    assert tokens["access_token"]
    assert mocks.account.called


def test_a_slow_account_call_does_not_stall_sign_in(config, clock, mocks, monkeypatch):
    monkeypatch.setattr(signin, "ACCOUNT_TIMEOUT", 0.05)

    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json=KEPT_ACCOUNT)

    mocks.account.mock(side_effect=slow)

    async def scenario(h: Harness):
        start = asyncio.get_running_loop().time()
        r = await confirmed(h)
        return r, asyncio.get_running_loop().time() - start

    r, elapsed = run(config, clock, mocks, scenario)
    assert continue_url(r) and "can publish" not in r.text
    assert elapsed < 2


def test_signed_in_page_headers_and_continue_link(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register()
        verifier, challenge = pkce()
        _, fields = await h.login_page(challenge)
        await h.submit_email(fields)
        r = await h.confirm(h.last_link())
        target = continue_url(r)
        code = parse_qs(urlsplit(target).query)["code"][0]
        tokens = await h.exchange(code, verifier)  # the code in the link is a working one
        return r, target, code, tokens

    r, target, code, tokens = run(config, clock, mocks, scenario)
    # Exactly the Location the 303 used to send.
    assert target == construct_redirect_uri(REDIRECT, code=code, state="state-123")
    assert tokens["access_token"]
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["content-security-policy"] == CSP
    assert "location" not in r.headers
    assert "<script" not in r.text.lower()
    # Nothing from other sites: the only external URL is the Continue target (link and refresh).
    assert r.text.count(code) == 2
    assert re.findall(r"(?:src|href)=\"([^\"]+)\"", r.text) == ["/auth/style.css", target.replace("&", "&amp;")]


def test_signed_in_page_escapes_the_client_name(config, clock, mocks):
    async def scenario(h: Harness):
        await h.register(client_name='<img src=x onerror="alert(1)">')
        _, fields = await h.login_page(pkce()[1])
        await h.submit_email(fields)
        return await h.confirm(h.last_link())

    r = run(config, clock, mocks, scenario)
    assert continue_url(r)
    assert "<img" not in r.text and "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in r.text


def test_the_code_never_reaches_the_logs(config, clock, mocks, caplog):
    caplog.set_level(logging.DEBUG)
    mocks.account.mock(side_effect=httpx.ConnectError("refused"))  # the failure path logs too

    async def scenario(h: Harness):
        r = await confirmed(h)
        return parse_qs(urlsplit(continue_url(r)).query)["code"][0]

    code = run(config, clock, mocks, scenario)
    server_log = "\n".join(f"{r.name} {r.getMessage()}" for r in caplog.records if not r.name.startswith("httpx2"))
    assert "signed-in page without limits" in server_log
    assert code not in server_log and ACCOUNT_KEY not in server_log


def test_account_status_with_an_oauth_token(config, clock, mocks):
    seen = {}

    async def scenario(h: Harness):
        await h.register()
        tokens = await h.tokens()
        seen["access"] = tokens["access_token"]
        _, ok = await h.mcp(tokens["access_token"], tool="account_status")
        mocks.account.mock(
            return_value=httpx.Response(
                401, json={"error": {"code": "unauthorized", "message": f"key {ACCOUNT_KEY} token {seen['access']}"}}
            )
        )
        _, bad = await h.mcp(tokens["access_token"], tool="account_status")
        return ok, bad

    ok, bad = run(config, clock, mocks, scenario)
    assert not ok.is_error
    assert text_of(ok).startswith("Kept free key: 3 of 3 sites used, 4 of 10 updates used.")
    assert mocks.account.calls.last.request.headers["Authorization"] == f"Bearer {ACCOUNT_KEY}"
    assert bad.is_error and text_of(bad) == "unauthorized: key *** token ***"
    for result in (ok, bad):
        dumped = result.model_dump_json()
        assert ACCOUNT_KEY not in dumped and seen["access"] not in dumped


@pytest.mark.parametrize(("registered", "sent"), [("Claude", "Claude"), (None, None)])
def test_signed_in_requests_name_the_registered_app(config, clock, mocks, registered, sent):
    async def scenario(h):
        await h.register(client_name=registered)
        tokens = await h.tokens()
        await h.tokens()  # signing in again checks the stored key
        await h.mcp(tokens["access_token"])

    run(config, clock, mocks, scenario)

    for route in (mocks.internal, mocks.account, mocks.check, mocks.publish):
        assert route.called
        for c in route.calls:
            assert c.request.headers["X-AgenTack-Via"] == "mcp"
            assert c.request.headers.get("X-AgenTack-App") == sent
    for c in mocks.resend.calls:  # not the AgenTack API
        assert "X-AgenTack-Via" not in c.request.headers
