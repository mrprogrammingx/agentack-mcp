"""OAuth settings for HTTP mode, read from the environment only.

OAuth (sign-in with an email magic link, for claude.ai, ChatGPT and the Gemini app) is on
only when every required setting is present. Without them, HTTP mode runs as before: each
caller sends their own AgenTack key as `Authorization: Bearer ap_...`.
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from agentack_mcp.env import getenv

PUBLIC_URL_ENV = "MCP_PUBLIC_URL"
DB_PATH_ENV = "MCP_DB_PATH"
ENCRYPTION_KEY_ENV = "MCP_ENCRYPTION_KEY"
RESEND_KEY_ENV = "RESEND_API_KEY"
MAIL_FROM_ENV = "MAIL_FROM"
INTERNAL_URL_ENV = "AGENTACK_INTERNAL_URL"
INTERNAL_SECRET_ENV = "AGENTACK_INTERNAL_SECRET"
CLIENT_IP_HEADER_ENV = "MCP_CLIENT_IP_HEADER"
MAIL_BACKEND_ENV = "MCP_MAIL_BACKEND"
REVIEWER_EMAIL_ENV = "MCP_REVIEWER_EMAIL"
REVIEWER_PASSWORD_ENV = "MCP_REVIEWER_PASSWORD"
OPENAI_CHALLENGE_ENV = "MCP_OPENAI_CHALLENGE"
MIN_REVIEWER_PASSWORD = 20

# Any of these set means the operator meant to turn OAuth on.
OAUTH_SETTINGS = (PUBLIC_URL_ENV, ENCRYPTION_KEY_ENV, RESEND_KEY_ENV, MAIL_FROM_ENV, INTERNAL_SECRET_ENV)

DEFAULT_DB_PATH = "/data/agentack-mcp.db"
DEFAULT_INTERNAL_URL = "http://api:8002"
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]", "::1")


class ConfigError(ValueError):
    """A setting is present but unusable. The message names the setting, never its value."""


@dataclass(frozen=True)
class OAuthConfig:
    public_url: str  # issuer, no trailing slash, e.g. https://mcp.example.com
    db_path: str
    encryption_key: bytes = field(repr=False)
    mail_from: str
    internal_url: str
    internal_secret: str = field(repr=False)
    mail_backend: str = "resend"  # or "console" (loopback public URL only)
    resend_api_key: str = field(default="", repr=False)
    client_ip_header: str = ""
    # One demo account that app-directory reviewers open with a password. Both empty: off.
    reviewer_email: str = field(default="", repr=False)
    reviewer_password: str = field(default="", repr=False)

    @property
    def resource_url(self) -> str:
        return f"{self.public_url}/mcp"

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")


def _decode_key(raw: str) -> bytes:
    raw = raw.strip()
    for decode in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            key = decode(raw + "=" * (-len(raw) % 4))
        except (binascii.Error, ValueError):
            continue
        if len(key) == 32:
            return key
    raise ConfigError(
        f"{ENCRYPTION_KEY_ENV} must be 32 random bytes in base64 "
        "(try: python -c \"import os, base64; print(base64.b64encode(os.urandom(32)).decode())\")"
    )


def _public_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.path or parts.query or parts.fragment:
        raise ConfigError(f"{PUBLIC_URL_ENV} must be an origin like https://mcp.example.com (no path)")
    if parts.scheme == "http" and parts.hostname not in LOOPBACK_HOSTS:
        raise ConfigError(f"{PUBLIC_URL_ENV} must use https (http only for localhost)")
    return url


def is_loopback_url(url: str) -> bool:
    return urlsplit(url).hostname in LOOPBACK_HOSTS


def _reviewer(email_raw: str, password: str) -> tuple[str, str]:
    from agentack_mcp.signin import normalize_email  # signin imports this module through oauth

    if not email_raw and not password:
        return "", ""
    if not email_raw or not password:
        raise ConfigError(f"set both {REVIEWER_EMAIL_ENV} and {REVIEWER_PASSWORD_ENV}, or neither")
    email = normalize_email(email_raw)
    if email is None:
        raise ConfigError(f"{REVIEWER_EMAIL_ENV} must be an email address")
    if len(password) < MIN_REVIEWER_PASSWORD:
        raise ConfigError(f"{REVIEWER_PASSWORD_ENV} must have at least {MIN_REVIEWER_PASSWORD} characters (try: openssl rand -hex 16)")
    return email, password


def load_openai_challenge(env: dict[str, str] | None = None) -> str:
    """The domain-verification token from OpenAI's plugin portal, or "". It is public."""
    token = getenv(OPENAI_CHALLENGE_ENV, "", env)
    if not token.isascii() or not token.isprintable() or " " in token:
        raise ConfigError(f"{OPENAI_CHALLENGE_ENV} must be the one token the portal shows")
    return token


def load_oauth_config(env: dict[str, str] | None = None) -> tuple[OAuthConfig | None, list[str]]:
    """(config, missing setting names). config is None when any required setting is missing.
    Raises ConfigError when a setting is present but invalid."""
    env = dict(os.environ if env is None else env)
    get = lambda name, default="": getenv(name, default.strip(), env)  # noqa: E731
    backend = get(MAIL_BACKEND_ENV, "resend").lower()
    if backend not in ("resend", "console"):
        raise ConfigError(f"{MAIL_BACKEND_ENV} must be resend or console")
    required = [PUBLIC_URL_ENV, ENCRYPTION_KEY_ENV, MAIL_FROM_ENV, INTERNAL_SECRET_ENV]
    if backend == "resend":
        required.append(RESEND_KEY_ENV)
    missing = [name for name in required if not get(name)]
    if missing:
        return None, missing
    public_url = _public_url(get(PUBLIC_URL_ENV))
    if backend == "console" and not is_loopback_url(public_url):
        # The console backend prints sign-in links to the log: only ever for a local test.
        raise ConfigError(f"{MAIL_BACKEND_ENV}=console works only when {PUBLIC_URL_ENV} is a localhost URL")
    internal_url = get(INTERNAL_URL_ENV, DEFAULT_INTERNAL_URL).rstrip("/")
    if urlsplit(internal_url).scheme not in ("http", "https"):
        raise ConfigError(f"{INTERNAL_URL_ENV} must be an http(s) URL")
    reviewer_email, reviewer_password = _reviewer(get(REVIEWER_EMAIL_ENV), get(REVIEWER_PASSWORD_ENV))
    return (
        OAuthConfig(
            public_url=public_url,
            db_path=get(DB_PATH_ENV, DEFAULT_DB_PATH),
            encryption_key=_decode_key(get(ENCRYPTION_KEY_ENV)),
            mail_from=get(MAIL_FROM_ENV),
            internal_url=internal_url,
            internal_secret=get(INTERNAL_SECRET_ENV),
            mail_backend=backend,
            resend_api_key=get(RESEND_KEY_ENV),
            client_ip_header=get(CLIENT_IP_HEADER_ENV),
            reviewer_email=reviewer_email,
            reviewer_password=reviewer_password,
        ),
        [],
    )
