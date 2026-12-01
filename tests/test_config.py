"""OAuth settings, the console mail backend's guard, startup logging, and the access-log
filter that keeps tokens out of uvicorn's log."""

from __future__ import annotations

import base64
import logging
import os

import pytest

from agentack_mcp import server
from agentack_mcp.config import ConfigError, load_oauth_config
from agentack_mcp.mail import ConsoleMailer, ResendMailer, render

KEY = base64.b64encode(os.urandom(32)).decode()
FULL = {
    "MCP_PUBLIC_URL": "https://mcp.example.com/",
    "MCP_ENCRYPTION_KEY": KEY,
    "RESEND_API_KEY": "re_secret_value",
    "MAIL_FROM": "AgenTack <noreply@example.com>",
    "AGENTACK_INTERNAL_SECRET": "internal-secret-value-0123456789abcdef",
}


def test_full_config():
    config, missing = load_oauth_config(FULL)
    assert missing == []
    assert config.public_url == "https://mcp.example.com"
    assert config.resource_url == "https://mcp.example.com/mcp"
    assert config.db_path == "/data/agentack-mcp.db"
    assert config.internal_url == "http://api:8002"
    assert config.mail_backend == "resend" and config.secure_cookies
    assert len(config.encryption_key) == 32
    # Secrets never show in a repr (tracebacks, debug logs).
    for secret in ("re_secret_value", "internal-secret-value", KEY):
        assert secret not in repr(config)


def test_missing_settings_turn_oauth_off():
    config, missing = load_oauth_config({})
    assert config is None
    assert set(missing) == {"MCP_PUBLIC_URL", "MCP_ENCRYPTION_KEY", "RESEND_API_KEY", "MAIL_FROM", "AGENTACK_INTERNAL_SECRET"}
    config, missing = load_oauth_config({k: v for k, v in FULL.items() if k != "RESEND_API_KEY"})
    assert config is None and missing == ["RESEND_API_KEY"]


@pytest.mark.parametrize(
    "name, value",
    [
        ("MCP_ENCRYPTION_KEY", "too-short"),
        ("MCP_ENCRYPTION_KEY", base64.b64encode(os.urandom(16)).decode()),
        ("MCP_PUBLIC_URL", "http://mcp.example.com"),
        ("MCP_PUBLIC_URL", "https://mcp.example.com/mcp"),
        ("MCP_PUBLIC_URL", "mcp.example.com"),
        ("MCP_MAIL_BACKEND", "smtp"),
        ("AGENTACK_INTERNAL_URL", "api:8002"),
    ],
)
def test_invalid_settings_are_errors_that_never_echo_the_value(name, value):
    with pytest.raises(ConfigError) as exc:
        load_oauth_config({**FULL, name: value})
    assert name in str(exc.value)
    if name == "MCP_ENCRYPTION_KEY":
        assert value not in str(exc.value)


def test_a_public_url_with_a_path_names_an_origin_example():
    with pytest.raises(ConfigError, match=r"an origin like https://mcp\.example\.com \(no path\)"):
        load_oauth_config({**FULL, "MCP_PUBLIC_URL": "https://mcp.example.com/mcp"})


def test_urlsafe_keys_are_accepted():
    raw = os.urandom(32)
    config, _ = load_oauth_config({**FULL, "MCP_ENCRYPTION_KEY": base64.urlsafe_b64encode(raw).decode().rstrip("=")})
    assert config.encryption_key == raw


def test_console_mail_only_for_a_localhost_public_url():
    local = {**FULL, "MCP_MAIL_BACKEND": "console", "MCP_PUBLIC_URL": "http://localhost:8080"}
    del local["RESEND_API_KEY"]
    config, missing = load_oauth_config(local)
    assert missing == [] and config.mail_backend == "console" and not config.secure_cookies
    with pytest.raises(ConfigError, match="localhost"):
        load_oauth_config({**local, "MCP_PUBLIC_URL": "https://mcp.example.com"})


def test_console_mailer_prints_the_link_but_not_the_address(capsys):
    import asyncio

    asyncio.run(ConsoleMailer().send_sign_in("someone@example.org", "http://localhost:8080/auth/verify?token=abc", 15))
    err = capsys.readouterr().err
    assert "http://localhost:8080/auth/verify?token=abc" in err and "someone@example.org" not in err


def test_resend_mailer_repr_hides_the_key():
    assert "re_secret" not in repr(ResendMailer("re_secret", "a <b@c.d>"))


def test_email_bodies_escape_the_link():
    text, html = render('https://x.test/auth/verify?token=a"b<c', 15)
    assert 'token=a"b<c' in text and "&quot;" in html and "<c" not in html


def test_access_log_drops_query_strings():
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/auth/verify?token=SECRET", "1.1", 200), None,
    )
    assert server._NoQueryInAccessLog().filter(record)
    assert "SECRET" not in record.getMessage() and "/auth/verify?…" in record.getMessage()
    config = server._log_config()
    assert config["handlers"]["access"]["filters"] == ["no_query"]


@pytest.fixture
def no_oauth_env(monkeypatch):
    for name in (*FULL, "MCP_MAIL_BACKEND", "MCP_ALLOWED_HOSTS", "AGENTACK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTACK_API_URL", "http://agentack.test")


def _start(monkeypatch, caplog):
    import uvicorn

    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: started.update(app=app, **kw))
    monkeypatch.setattr(logging.config, "dictConfig", lambda config: None)  # keep caplog's handlers
    caplog.set_level(logging.INFO, logger="agentack_mcp")
    server.main(["--http", "--host", "0.0.0.0"])
    return started


def test_http_mode_without_oauth_says_so(no_oauth_env, monkeypatch, caplog):
    started = _start(monkeypatch, caplog)
    assert "OAuth sign-in is off" in caplog.text and "Raw-key auth only" in caplog.text
    assert not any(getattr(r, "path", "") == "/authorize" for r in started["app"].routes)


def test_http_mode_with_partial_oauth_warns_with_names_only(no_oauth_env, monkeypatch, caplog):
    monkeypatch.setenv("MCP_PUBLIC_URL", "https://mcp.example.com")
    monkeypatch.setenv("RESEND_API_KEY", "re_secret_value")
    _start(monkeypatch, caplog)
    warning = [r for r in caplog.records if r.levelno == logging.WARNING][0].getMessage()
    assert "MCP_ENCRYPTION_KEY" in warning and "re_secret_value" not in caplog.text


def test_http_mode_with_oauth_serves_the_auth_endpoints(no_oauth_env, monkeypatch, caplog, tmp_path):
    for name, value in FULL.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MCP_DB_PATH", str(tmp_path / "mcp.db"))
    started = _start(monkeypatch, caplog)
    assert "OAuth sign-in is on" in caplog.text
    paths = {getattr(r, "path", "") for r in started["app"].routes}
    assert {"/authorize", "/token", "/register", "/revoke", "/auth/login", "/auth/verify"} <= paths
    for secret in ("re_secret_value", "internal-secret-value", KEY):
        assert secret not in caplog.text


def test_http_mode_refuses_invalid_oauth_settings(no_oauth_env, monkeypatch, capsys):
    for name, value in FULL.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("MCP_ENCRYPTION_KEY", "nope")
    with pytest.raises(SystemExit):
        server.main(["--http"])
    assert "MCP_ENCRYPTION_KEY" in capsys.readouterr().err


def test_delete_account_needs_a_valid_email_and_database(no_oauth_env, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MCP_ENCRYPTION_KEY", KEY)
    monkeypatch.setenv("MCP_DB_PATH", str(tmp_path / "missing.db"))
    with pytest.raises(SystemExit) as exc:
        server.main(["delete-account", "not-an-email"])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        server.main(["delete-account", "a@example.org"])
    assert exc.value.code == 2 and "no database" in capsys.readouterr().err


def test_settings_from_before_the_rename_still_work():
    env = {name.replace("AGENTACK_", "AGENTPAGES_"): value for name, value in FULL.items()}
    config, missing = load_oauth_config(env)
    assert missing == []
    assert config.internal_secret == FULL["AGENTACK_INTERNAL_SECRET"]


def test_the_new_name_wins_over_the_old_one():
    env = {**FULL, "AGENTPAGES_INTERNAL_SECRET": "old-secret-value"}
    config, _ = load_oauth_config(env)
    assert config.internal_secret == FULL["AGENTACK_INTERNAL_SECRET"]
