"""The OAuth authorization server behind HTTP mode, for the MCP SDK's built-in auth.

The SDK serves the endpoints (/register, /authorize, /token, /revoke and the metadata
documents) and calls this provider. Sign-in itself (the email magic link) is in signin.py.

- Authorization code + PKCE (S256 only; the SDK checks the verifier). Codes live 5 minutes
  and work once; a replayed code revokes what it issued.
- Access tokens: opaque, random, 1 hour. Refresh tokens: 30 days, rotated on every use;
  presenting an already-used refresh token revokes its whole family (every access and
  refresh token descended from the same sign-in).
- Only SHA-256 hashes of codes and tokens are stored.
- Raw AgentPages keys (`Bearer ap_...`) keep working at /mcp: they are recognised here and
  passed through to the tool, never stored.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from agentpages_mcp.config import LOOPBACK_HOSTS, OAuthConfig
from agentpages_mcp.crypto import Crypto, DecryptError, random_token, sha256_hex
from agentpages_mcp.store import Store

logger = logging.getLogger("agentpages_mcp.oauth")

SCOPE = "publish"
CODE_TTL = 5 * 60
ACCESS_TTL = 60 * 60
REFRESH_TTL = 30 * 24 * 60 * 60
PENDING_TTL = 15 * 60
RAW_KEY_PREFIX = "ap_"
ACCESS_PREFIX = "apm_at_"
REFRESH_PREFIX = "apm_rt_"
CODE_PREFIX = "apm_code_"
MAX_REDIRECT_URIS = 10
MAX_CLIENT_NAME = 100


class AccountAccessToken(AccessToken):
    account_id: int | None = None  # None: a raw AgentPages key, passed through as is


class AccountAuthorizationCode(AuthorizationCode):
    account_id: int


class AccountRefreshToken(RefreshToken):
    account_id: int
    family_id: str


def redirect_uri_allowed(uri: str) -> bool:
    """https anywhere, or http on localhost/127.0.0.1 for local tools. No fragment."""
    parts = urlsplit(uri)
    if parts.fragment or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def same_resource(requested: str, expected: str) -> bool:
    return requested.rstrip("/").lower() == expected.rstrip("/").lower()


class AgentPagesOAuthProvider:
    """Implements mcp.server.auth.provider.OAuthAuthorizationServerProvider."""

    def __init__(self, config: OAuthConfig, store: Store, crypto: Crypto, clock: Callable[[], float] = time.time) -> None:
        self.config = config
        self.store = store
        self.crypto = crypto
        self.clock = clock

    def now(self) -> int:
        return int(self.clock())

    # Clients (dynamic registration)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.store.one("SELECT info_enc FROM clients WHERE client_id = ?", client_id)
        if row is None:
            return None
        try:
            return OAuthClientInformationFull.model_validate_json(self.crypto.decrypt(row["info_enc"], f"client:{client_id}"))
        except DecryptError:
            logger.warning("a registered client could not be decrypted; it must register again")
            return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or len(uris) > MAX_REDIRECT_URIS:
            raise RegistrationError("invalid_redirect_uri", f"give 1 to {MAX_REDIRECT_URIS} redirect_uris")
        for uri in uris:
            if not redirect_uri_allowed(uri):
                raise RegistrationError(
                    "invalid_redirect_uri", "redirect URIs must use https, or http on localhost or 127.0.0.1"
                )
        if client_info.client_name and len(client_info.client_name) > MAX_CLIENT_NAME:
            raise RegistrationError("invalid_client_metadata", f"client_name is over {MAX_CLIENT_NAME} characters")
        if client_info.scope is not None and client_info.scope.split() != [SCOPE]:
            # Some clients register with scopes copied from elsewhere; there is only one here.
            client_info.scope = SCOPE
        info = client_info.model_dump_json(exclude_none=True)
        with self.store.write() as conn:
            conn.execute(
                "INSERT INTO clients (client_id, info_enc, created_at) VALUES (?, ?, ?)",
                (client_info.client_id, self.crypto.encrypt(info, f"client:{client_info.client_id}"), self.now()),
            )
        logger.info("client registered")

    # /authorize: remember the request, then show the sign-in page

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and not (
            same_resource(params.resource, self.config.resource_url) or same_resource(params.resource, self.config.public_url)
        ):
            raise AuthorizeError("invalid_target", "this server only issues tokens for its own /mcp endpoint")
        if not 43 <= len(params.code_challenge) <= 128:
            raise AuthorizeError("invalid_request", "code_challenge must be an S256 PKCE challenge")
        redirect = str(params.redirect_uri)
        if redirect not in [str(u) for u in client.redirect_uris or []]:  # exact match, as registered
            raise AuthorizeError("invalid_request", "redirect_uri is not registered for this client")
        now = self.now()
        self.store.purge_expired(now)
        handle = random_token()
        pending = {
            "redirect_uri": redirect,
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "code_challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [SCOPE],
            "resource": self.config.resource_url,
        }
        with self.store.write() as conn:
            conn.execute(
                "INSERT INTO pending_auth (handle_hash, client_id, params_json, expires_at) VALUES (?, ?, ?, ?)",
                (sha256_hex(handle), client.client_id, json.dumps(pending), now + PENDING_TTL),
            )
        return f"{self.config.public_url}/auth/login?request={handle}"

    def issue_code(self, client_id: str, account_id: int, pending: dict[str, Any]) -> str:
        code = random_token(CODE_PREFIX)
        with self.store.write() as conn:
            conn.execute(
                "INSERT INTO auth_codes (code_hash, client_id, account_id, params_json, expires_at) VALUES (?, ?, ?, ?, ?)",
                (sha256_hex(code), client_id, account_id, json.dumps(pending), self.now() + CODE_TTL),
            )
        return code

    # /token: authorization code

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AccountAuthorizationCode | None:
        row = self.store.one("SELECT * FROM auth_codes WHERE code_hash = ?", sha256_hex(authorization_code))
        if row is None or row["client_id"] != client.client_id:
            return None
        if row["used_at"] is not None:
            # RFC 6749 4.1.2: a code used twice revokes the tokens it issued.
            if row["family_id"]:
                self.revoke_family(row["family_id"])
            logger.warning("an authorization code was replayed; its tokens are revoked")
            return None
        if row["expires_at"] <= self.now():
            return None
        params = json.loads(row["params_json"])
        return AccountAuthorizationCode(
            code=authorization_code,
            scopes=params["scopes"],
            expires_at=float(row["expires_at"]),
            client_id=row["client_id"],
            code_challenge=params["code_challenge"],
            redirect_uri=params["redirect_uri"],
            redirect_uri_provided_explicitly=params["redirect_uri_provided_explicitly"],
            resource=params["resource"],
            subject=str(row["account_id"]),
            account_id=row["account_id"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AccountAuthorizationCode
    ) -> OAuthToken:
        family = random_token()
        with self.store.write() as conn:
            claimed = conn.execute(
                "UPDATE auth_codes SET used_at = ?, family_id = ? WHERE code_hash = ? AND used_at IS NULL",
                (self.now(), family, sha256_hex(authorization_code.code)),
            ).rowcount
            if claimed != 1:
                raise TokenError("invalid_grant", "authorization code was already used")
            tokens = self._issue(conn, client.client_id, authorization_code.account_id, authorization_code.scopes, family)
        return tokens

    def _issue(self, conn: Any, client_id: str, account_id: int, scopes: list[str], family: str) -> OAuthToken:
        now = self.now()
        access = random_token(ACCESS_PREFIX)
        refresh = random_token(REFRESH_PREFIX)
        scope_text = " ".join(scopes)
        for token, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
            conn.execute(
                "INSERT INTO tokens (token_hash, kind, family_id, client_id, account_id, scopes, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (sha256_hex(token), kind, family, client_id, account_id, scope_text, now + ttl),
            )
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=scope_text, refresh_token=refresh)

    # /token: refresh

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> AccountRefreshToken | None:
        row = self.store.one(
            "SELECT * FROM tokens WHERE token_hash = ? AND kind = 'refresh'", sha256_hex(refresh_token)
        )
        if row is None or row["client_id"] != client.client_id or row["revoked_at"] is not None:
            return None
        if row["used_at"] is not None:
            # Reuse of a rotated refresh token: someone else may hold the chain. Kill it all.
            self.revoke_family(row["family_id"])
            logger.warning("a used refresh token was presented again; its family is revoked")
            return None
        if row["expires_at"] <= self.now():
            return None
        return AccountRefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=row["expires_at"],
            resource=self.config.resource_url,
            subject=str(row["account_id"]),
            account_id=row["account_id"],
            family_id=row["family_id"],
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: AccountRefreshToken, scopes: list[str]
    ) -> OAuthToken:
        with self.store.write() as conn:
            claimed = conn.execute(
                "UPDATE tokens SET used_at = ? WHERE token_hash = ? AND kind = 'refresh' AND used_at IS NULL"
                " AND revoked_at IS NULL",
                (self.now(), sha256_hex(refresh_token.token)),
            ).rowcount
            if claimed == 1:
                return self._issue(conn, client.client_id, refresh_token.account_id, scopes, refresh_token.family_id)
        # Lost a race with another use of the same token: treat it as reuse.
        self.revoke_family(refresh_token.family_id)
        raise TokenError("invalid_grant", "refresh token was already used")

    # /mcp

    async def load_access_token(self, token: str) -> AccountAccessToken | None:
        if token.startswith(RAW_KEY_PREFIX):
            # A raw AgentPages key: the API checks it on every call, as before OAuth.
            return AccountAccessToken(
                token=token, client_id="", scopes=[SCOPE], resource=self.config.resource_url, account_id=None
            )
        row = self.store.one("SELECT * FROM tokens WHERE token_hash = ? AND kind = 'access'", sha256_hex(token))
        if row is None or row["revoked_at"] is not None or row["expires_at"] <= self.now():
            return None
        return AccountAccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=row["scopes"].split(),
            expires_at=row["expires_at"],
            resource=self.config.resource_url,
            subject=str(row["account_id"]),
            account_id=row["account_id"],
        )

    def agentpages_key(self, account_id: int) -> str | None:
        """The account's AgentPages key, decrypted, or None."""
        row = self.store.one("SELECT email_hash, key_enc FROM accounts WHERE id = ?", account_id)
        if row is None:
            return None
        try:
            return self.crypto.decrypt(row["key_enc"], f"account-key:{row['email_hash']}")
        except DecryptError:
            logger.warning("an account key could not be decrypted; the user must sign in again")
            return None

    # /revoke

    async def revoke_token(self, token: AccountAccessToken | AccountRefreshToken) -> None:
        row = self.store.one("SELECT family_id FROM tokens WHERE token_hash = ?", sha256_hex(token.token))
        if row is not None:
            self.revoke_family(row["family_id"])

    def revoke_family(self, family_id: str) -> None:
        with self.store.write() as conn:
            conn.execute(
                "UPDATE tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL", (self.now(), family_id)
            )
