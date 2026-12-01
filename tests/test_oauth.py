"""HTTP mode with OAuth: metadata, dynamic client registration, the magic-link sign-in,
tokens (PKCE, refresh rotation, reuse detection), and /mcp with OAuth tokens and raw keys.

Everything runs in-process. The test client speaks httpx2 through an ASGI transport, so
respx (which mocks httpx) only intercepts the server's own calls: AgenTack (the API and
the internal key endpoint) and Resend. No real network, no real email.
"""

from __future__ import annotations

import asyncio
import base64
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
    assert [t.name for t in tools.tools] == ["create_website", "rename_website", "account_status"]
    assert not result.is_error and "https://coffee.sites.test/" in text_of(result)
    assert mocks.publish.calls.last.request.headers["Authorization"] == f"Bearer {ACCOUNT_KEY}"
    # The internal endpoint got the verified email and the internal secret.
    internal = mocks.internal.calls.last.request
    assert json.loads(internal.content) == {"email": EMAIL}
    assert internal.headers["Authorization"] == f"Bearer {INTERNAL_SECRET}"
    dumped = result.model_dump_json()
    assert ACCOUNT_KEY not in dumped and tokens["access_token"] not in dumped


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
    assert page.headers["content-security-policy"] == CSP.replace("form-action 'self'", "form-action 'self' https://client.test")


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
    assert known.text == unknown.text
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
    assert [t.name for t in tools.tools] == ["create_website", "rename_website", "account_status"]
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
        (TRIAL_ACCOUNT, "This key can publish up to 3 sites (trial rules apply). Ask the account tool anytime."),
        (KEPT_ACCOUNT, "This key can publish up to 3 sites (trial rules apply). Ask the account tool anytime."),
        (STANDARD_ACCOUNT, "This key can publish up to 10 sites. Ask the account tool anytime."),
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
