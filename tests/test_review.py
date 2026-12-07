"""App-directory review: the reviewer account's password sign-in, OpenAI's domain check and
the plugin package uploaded to OpenAI."""

from __future__ import annotations

import base64
import dataclasses
import importlib.util
import json
import logging
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from starlette.testclient import TestClient

from agentack_mcp.config import ConfigError, load_oauth_config, load_openai_challenge
from agentack_mcp.server import OPENAI_CHALLENGE_PATH, http_app
from test_oauth import (  # noqa: F401  (fixtures)
    ACCOUNT_KEY, CSP, EMAIL, INTERNAL_URL, clock, config, continue_url, env, hidden, mocks, pkce, run, text_of,
)

ROOT = Path(__file__).resolve().parent.parent
REVIEWER = "reviewer@example.com"
PASSWORD = "0123456789abcdef0123456789abcdef"
IP = {"CF-Connecting-IP": "203.0.113.9"}


@pytest.fixture
def review_config(config):  # noqa: F811
    return dataclasses.replace(config, reviewer_email=REVIEWER, reviewer_password=PASSWORD)


async def review_form(h):
    """register → authorize → the sign-in page → its reviewer link."""
    await h.register()
    verifier, challenge = pkce()
    html, fields = await h.login_page(challenge)
    page = await h.http.get("/auth/review", params={"request": fields["request"]})
    return verifier, html, page


async def submit(h, page, email=REVIEWER, password=PASSWORD, headers=IP, http=None):
    data = {**hidden(page.text), "email": email, "password": password}
    return await (http or h.http).post("/auth/review", data=data, headers=headers)


def test_a_reviewer_signs_in_with_the_password_and_no_email(review_config, clock, mocks):  # noqa: F811
    async def scenario(h):
        verifier, login, page = await review_form(h)
        assert "/auth/review?request=" in login
        assert page.status_code == 200 and page.headers["content-security-policy"] == CSP
        assert page.headers["cache-control"] == "no-store" and "<script" not in page.text
        done = await submit(h, page, email=" Reviewer@Example.com ")
        query = parse_qs(urlsplit(continue_url(done)).query)
        assert query["state"] == ["state-123"]
        tokens = await h.exchange(query["code"][0], verifier)
        again = await submit(h, page)
        return (await h.mcp(tokens["access_token"]))[1], again

    result, again = run(review_config, clock, mocks, scenario)
    assert "https://coffee.sites.test/" in text_of(result)
    assert again.status_code == 400  # the request was used up: one code only
    assert not mocks.resend.called
    assert json.loads(mocks.internal.calls.last.request.content)["email"] == REVIEWER
    assert mocks.publish.calls.last.request.headers["authorization"] == f"Bearer {ACCOUNT_KEY}"


def test_wrong_details_all_get_the_same_answer(review_config, clock, mocks):  # noqa: F811
    async def scenario(h):
        _, _, page = await review_form(h)
        return [
            await submit(h, page, password="wrong"),
            await submit(h, page, password=""),
            await submit(h, page, email=EMAIL),  # no other account has a password
            await submit(h, page, email="é", password="é"),
        ]

    answers = run(review_config, clock, mocks, scenario)
    assert {r.status_code for r in answers} == {401}
    assert len({r.text for r in answers}) == 1
    assert REVIEWER not in answers[0].text and PASSWORD not in answers[0].text
    assert not mocks.internal.called


def test_attempts_are_limited_per_ip(review_config, clock, mocks):  # noqa: F811
    async def scenario(h):
        _, _, page = await review_form(h)
        wrong = [(await submit(h, page, password="wrong")).status_code for _ in range(10)]
        blocked = await submit(h, page)  # even the right password
        other_ip = await submit(h, page, headers={"CF-Connecting-IP": "198.51.100.7"})
        return wrong, blocked, other_ip

    wrong, blocked, other_ip = run(review_config, clock, mocks, scenario)
    assert wrong == [401] * 10
    assert blocked.status_code == 429
    continue_url(other_ip)


def test_the_form_needs_its_csrf_token_and_browser(review_config, clock, mocks):  # noqa: F811
    async def scenario(h):
        _, _, page = await review_form(h)
        fields = {**hidden(page.text), "email": REVIEWER, "password": PASSWORD}
        bad = await h.http.post("/auth/review", data={**fields, "csrf": "x"}, headers=IP)
        async with h.browser() as other:
            elsewhere = await submit(h, page, http=other)
        return bad, elsewhere

    for r in run(review_config, clock, mocks, scenario):
        assert r.status_code == 400
    assert not mocks.internal.called


def test_an_expired_request_cannot_finish(review_config, clock, mocks):  # noqa: F811
    async def scenario(h):
        _, _, page = await review_form(h)
        clock.advance(3601)
        return await submit(h, page)

    assert run(review_config, clock, mocks, scenario).status_code == 400
    assert not mocks.internal.called


def test_a_revoked_or_unreachable_account_gets_a_page(review_config, clock, mocks):  # noqa: F811
    mocks.post(f"{INTERNAL_URL}/internal/v1/accounts/key").mock(side_effect=httpx.ConnectError("down"))

    async def scenario(h):
        _, _, page = await review_form(h)
        return await submit(h, page)

    assert run(review_config, clock, mocks, scenario).status_code == 502


def test_it_is_off_by_default(config, clock, mocks):  # noqa: F811
    async def scenario(h):
        _, login, page = await review_form(h)
        post = await h.http.post("/auth/review", data={"email": "", "password": ""}, headers=IP)
        return login, page, post

    login, page, post = run(config, clock, mocks, scenario)
    assert "/auth/review" not in login
    assert page.status_code == post.status_code == 404


def test_the_password_stays_out_of_logs_and_repr(review_config, clock, mocks, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)

    async def scenario(h):
        _, _, page = await review_form(h)
        await submit(h, page, password=PASSWORD + "x")
        await submit(h, page)

    run(review_config, clock, mocks, scenario)
    assert PASSWORD not in caplog.text and REVIEWER not in caplog.text
    assert PASSWORD not in repr(review_config) and REVIEWER not in repr(review_config)


# Settings

SETTINGS = {
    "MCP_PUBLIC_URL": "https://mcp.test",
    "MCP_ENCRYPTION_KEY": base64.b64encode(b"k" * 32).decode(),
    "MAIL_FROM": "noreply@example.com",
    "AGENTACK_INTERNAL_SECRET": "s",
    "RESEND_API_KEY": "re_x",
}


def test_reviewer_settings():
    loaded, _ = load_oauth_config({**SETTINGS, "MCP_REVIEWER_EMAIL": "Reviewer@Example.com", "MCP_REVIEWER_PASSWORD": PASSWORD})
    assert (loaded.reviewer_email, loaded.reviewer_password) == (REVIEWER, PASSWORD)
    assert load_oauth_config(SETTINGS)[0].reviewer_email == ""


@pytest.mark.parametrize(
    "extra",
    [
        {"MCP_REVIEWER_EMAIL": REVIEWER},
        {"MCP_REVIEWER_PASSWORD": PASSWORD},
        {"MCP_REVIEWER_EMAIL": REVIEWER, "MCP_REVIEWER_PASSWORD": "tooshort"},
        {"MCP_REVIEWER_EMAIL": "nobody", "MCP_REVIEWER_PASSWORD": PASSWORD},
    ],
)
def test_bad_reviewer_settings_are_refused_without_their_values(extra):
    with pytest.raises(ConfigError) as exc:
        load_oauth_config({**SETTINGS, **extra})
    assert "MCP_REVIEWER_" in str(exc.value)
    assert PASSWORD not in str(exc.value) and "tooshort" not in str(exc.value)


# OpenAI's domain check


def test_openai_challenge_is_the_exact_token_as_plain_text():
    r = TestClient(http_app(bind_host="0.0.0.0", openai_challenge="tok-123")).get(OPENAI_CHALLENGE_PATH)
    assert (r.status_code, r.text) == (200, "tok-123")
    assert r.headers["content-type"].startswith("text/plain")


def test_openai_challenge_is_404_without_a_token():
    assert TestClient(http_app(bind_host="0.0.0.0")).get(OPENAI_CHALLENGE_PATH).status_code == 404


def test_openai_challenge_setting():
    assert load_openai_challenge({}) == ""
    assert load_openai_challenge({"MCP_OPENAI_CHALLENGE": " tok-123 "}) == "tok-123"
    with pytest.raises(ConfigError):
        load_openai_challenge({"MCP_OPENAI_CHALLENGE": "two tokens"})


# The plugin package


def test_the_openai_package(tmp_path):
    spec = importlib.util.spec_from_file_location("build_openai_plugin", ROOT / "scripts" / "build_openai_plugin.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    out = build.build(tmp_path / "plugin.zip")
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        manifest = json.loads(z.read("plugin.json"))
        servers = json.loads(z.read("mcp.json"))["mcpServers"]
    assert names == {"plugin.json", "mcp.json", "assets/logo.png", "skills/agentack-publish/SKILL.md"}
    assert [s["url"] for s in servers.values()] == ["https://mcp.agentack.app/mcp"]
    openai = manifest["extensions"]["com.openai"]
    interface, cases = openai["interface"], openai["review"]["test_cases"]
    assert len(interface["shortDescription"]) <= 30
    assert len(interface["defaultPrompt"]) <= 3 and all(len(p) <= 128 for p in interface["defaultPrompt"])
    assert interface["logo"].removeprefix("./") in names
    assert all(interface[k].startswith("https://") for k in ("websiteURL", "supportURL", "privacyPolicyURL", "termsOfServiceURL"))
    assert len(cases["positive"]) == 5 and len(cases["negative"]) == 3
    assert all(c["tools_triggered"] and c["expected_behavior"] for c in cases["positive"])


def test_every_manifest_has_the_same_version():
    paths = ("server.json", "gemini-extension.json", "plugin.json", ".cursor-plugin/plugin.json", "openai-plugin/plugin.json")
    assert len({json.loads((ROOT / p).read_text())["version"] for p in paths}) == 1
