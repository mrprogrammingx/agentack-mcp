"""MCP server for the AgenTack API: `create_website`, `update_website`, `rename_website`,
`delete_website`, `list_websites`, `get_website`, `check_site_name` and `account_status`.

stdio (default): one local user; the key comes from AGENTACK_API_KEY.
--http: a hosted server at /mcp. Each caller sends their own AgenTack key as a Bearer
header, or, when OAuth is configured (MCP_PUBLIC_URL and friends), signs in with an email
magic link and sends an OAuth access token instead.
"""

from __future__ import annotations

import argparse
import copy
import logging
import logging.config
import os
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Annotated, Any

from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.routes import build_metadata, cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.requests import Request
from mcp.shared.auth import ProtectedResourceMetadata
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from agentack_mcp import config as oauth_config
from agentack_mcp.client import (
    API_KEY_ENV,
    API_URL_ENV,
    AgenTackAPIError,
    AgenTackClient,
    AgenTackError,
    account_summary,
)
from agentack_mcp.config import ConfigError, OAuthConfig, load_oauth_config
from agentack_mcp.crypto import Crypto
from agentack_mcp.env import getenv
from agentack_mcp.mail import ConsoleMailer, Mailer, ResendMailer
from agentack_mcp.oauth import RAW_KEY_PREFIX, SCOPE, AgenTackOAuthProvider
from agentack_mcp.signin import SignIn, client_ip, normalize_email
from agentack_mcp.store import Store

logger = logging.getLogger("agentack_mcp")

NAME_RULES = (
    "3 to 30 characters: lowercase letters a-z, digits and hyphens, starting with a letter, "
    'ending with a letter or a digit, no "--"'
)

CREATE_WEBSITE_DESCRIPTION = f"""\
Publishes a static website on AgenTack and returns its public URL, id, name and version.

`files` holds every file of the site. Each file has a `path` (relative, e.g.
"index.html" or "css/style.css"), its `content`, and an `encoding`: "utf8" for text
files (the default) or "base64" for binary files such as images.

`name` (optional) is the site's name, which is part of its address: {NAME_RULES}.
Without a name, AgenTack names the site after the page's title tag (or its first h1
heading), adding -2 to -9 if that is taken, else a random readable name like
calm-river-4821. Free trial keys always get a random name and can't choose one. The
returned URL is the site's address; it is not always the name plus a fixed domain.
`rename_website` changes the name later.

Limits (the API rejects anything else):
- `index.html` is required at the root.
- Allowed extensions: html, css, js, svg, png, jpg, jpeg, webp, ico, txt, json.
- At most 100 files per site, 1 MiB per file after decoding, 5 MiB per request.
- At most 10 sites per API key.
These are the standard limits. A key can have lower ones (free trial keys: fewer sites,
files and file types, no scripts). `account_status` reports this key's limits and usage.

Sandbox rules (sites are served in a sandbox with an opaque origin):
- Only classic script tags with a src attribute run. ES modules (`type="module"`,
  `import`) don't.
- Fetch and XHR of the site's own files fail; data inlined in a JS file or the HTML works.
- localStorage, sessionStorage and cookies are unavailable.
- External network resources (CDNs, web fonts, remote images, APIs) don't load; only
  files in the site, or inlined content, do.

On an error the tool returns the API's error code and message, such as
`index_missing: index.html is required at the root`. Other codes include path_invalid,
payload_too_large, validation_error, trial_limit and site_limit_reached (the key's
limits, which `account_status` reports), name_invalid (the message states the rules),
name_unavailable (taken, reserved or recently released; the error names an available
suggestion) and name_not_allowed (free trial keys can't choose a name).
"""

RENAME_WEBSITE_DESCRIPTION = f"""\
Renames one of this key's AgenTack sites, which changes its address, and returns the new
URL, id, name and version.

`site` is the site's id, its current name, or its current URL. `new_name` is the new
name: {NAME_RULES}. The old address redirects (301) to the new one for 90 days. A site
can be renamed at most 5 times in 24 hours, and free trial keys can't rename.

On an error the tool returns the API's error code and message, such as
`name_invalid: The name must be 3 to 30 characters`. The codes are name_invalid,
name_unavailable (the error names an available suggestion), name_not_allowed (free trial
key), site_not_found, unauthorized, and rate_limited (with a Retry-After header: the
number of seconds until the next rename is allowed).
"""

OLD_ADDRESS_REDIRECT_DAYS = 90
NAME_HOLD_DAYS = 90

SITE_FIELD = "The site's id, its current name, or its current URL."

UPDATE_WEBSITE_DESCRIPTION = """\
Replaces every file of one of this key's AgenTack sites with a new version and returns
the URL, id, name and new version. The address stays the same and the version number
goes up by one.

`site` is the site's id, its current name, or its current URL. `files` has exactly the
same shape as in `create_website`: each file has a `path`, its `content`, and an
`encoding` ("utf8" or "base64").

The update replaces the whole site: the new version holds only the files sent, and any
file not sent is removed. `get_website` returns a site's file paths and sizes but not
their contents, so an edit needs the full files from when the site was published, or
rebuilt ones.

The same limits and sandbox rules as `create_website` apply (index.html at the root, the
allowed file types, files and sizes). Updates count toward the key's update limit, which
depends on its plan: free keys (trial and kept) have a small number of updates, standard
keys have no update limit. `account_status` reports the key's update limit and usage.

On an error the tool returns the API's error code and message, such as
`index_missing: index.html is required at the root`. Other codes include path_invalid,
payload_too_large, validation_error, trial_limit (the key's update limit or file rules,
which `account_status` reports), site_not_found and unauthorized.
"""

DELETE_WEBSITE_DESCRIPTION = f"""\
Deletes one of this key's AgenTack sites. The deletion is permanent: every file is
removed and the site stops being served at once.

`site` is the site's id, its current name, or its current URL.

The site no longer counts toward the key's site limit. Its address is freed for this
key: the same key can use the name again. Other keys can't take the name for
{NAME_HOLD_DAYS} days, so nobody else can put a site at an address people still have.
Old addresses from earlier renames stop redirecting.

On an error the tool returns the API's error code and message, such as
`site_not_found: none of this key's sites has that id, name or URL`. Other codes include
unauthorized and key_expired.
"""

LIST_WEBSITES_DESCRIPTION = """\
Lists this key's AgenTack sites: for each one its name, URL, version and when it was
last updated, one site per line. Takes no arguments.

The names and URLs it returns are accepted as `site` by `get_website`,
`update_website`, `rename_website` and `delete_website`. A key has at most 10 sites
(fewer on free trial keys); `account_status` reports this key's limit.

On an error the tool returns the API's error code and message, such as
`unauthorized: invalid API key`.
"""

GET_WEBSITE_DESCRIPTION = """\
Returns one of this key's AgenTack sites: its id, name, URL, version, when it was
created and last updated, and its files as paths with sizes in bytes.

`site` is the site's id, its current name, or its current URL.

The API returns file paths and sizes only, never file contents. Because `update_website`
replaces every file, an edit needs the full files from when the site was published, or
rebuilt ones.

On an error the tool returns the API's error code and message, such as
`site_not_found: none of this key's sites has that id, name or URL`. Other codes include
unauthorized and key_expired.
"""

CHECK_SITE_NAME_DESCRIPTION = f"""\
Reports whether this key could give a site a given name now, as `create_website`'s `name`
or `rename_website`'s `new_name`, and, if it can't, an available suggestion (the name
with -2 to -9 added, else a random readable name).

`name` is the name to check: {NAME_RULES}. Uppercase letters are lowercased. A name is
unavailable when another site has it, it is reserved, or it was given up in the last
{NAME_HOLD_DAYS} days. Each key has at most 30 checks a minute.

On an error the tool returns the API's error code and message, such as
`name_invalid: The name must be 3 to 30 characters`. Other codes include name_not_allowed
(free trial keys can't choose names), unauthorized, and rate_limited (with a Retry-After
header: the number of seconds until the next check is allowed).
"""

ACCOUNT_STATUS_DESCRIPTION = """\
Reports this AgenTack key's kind (trial, kept or standard), how many sites and updates
it has used of its limits, its upload limits and rules, and how to have the limits
lifted. Takes no arguments.

It answers whether there is room for another site or update and which files fit the
key's rules, including after a trial_limit or site_limit_reached error. The summary's
last line is the step that has the limits lifted, written for the user.
"""

# Hints for clients and directories. create_website publishes a public site (open world);
# rename_website is destructive because the old address stops working (after the redirect
# window) and idempotent because renaming to the same name again changes nothing.
CREATE_WEBSITE_ANNOTATIONS = ToolAnnotations(
    title="Create website", read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
RENAME_WEBSITE_ANNOTATIONS = ToolAnnotations(
    title="Rename website", read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
)
ACCOUNT_STATUS_ANNOTATIONS = ToolAnnotations(
    title="Account status", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
UPDATE_WEBSITE_ANNOTATIONS = ToolAnnotations(
    title="Update website", read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
)
DELETE_WEBSITE_ANNOTATIONS = ToolAnnotations(
    title="Delete website", read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True
)
LIST_WEBSITES_ANNOTATIONS = ToolAnnotations(
    title="List websites", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
GET_WEBSITE_ANNOTATIONS = ToolAnnotations(
    title="Get website", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
CHECK_SITE_NAME_ANNOTATIONS = ToolAnnotations(
    title="Check site name", read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


class SiteFile(BaseModel):
    path: str = Field(description='Relative path in the site, e.g. "index.html" or "img/logo.png".')
    content: str = Field(description="File content: text for utf8, base64 text for base64.")
    encoding: str = Field(default="utf8", description='"utf8" for text files, "base64" for binary files.')


NAME_FIELD = (
    "Optional site name, part of its address: 3-30 lowercase letters, digits and hyphens. "
    "Without one, the site is named after the page's title tag."
)


async def _api_error_text(client: AgenTackClient, exc: AgenTackError, name: str | None) -> str:
    """The API's "code: message", plus an available name after name_unavailable (from
    GET /v1/names/{name}). If that check fails, the original error stands alone."""
    text = str(exc)
    if not (isinstance(exc, AgenTackAPIError) and exc.code == "name_unavailable" and name):
        return text
    try:
        check = await client.check_name(name)
    except AgenTackError:
        return text
    suggestion = check.get("suggestion")
    if isinstance(suggestion, str) and suggestion:
        return f'{text}\nSuggestion: "{suggestion}" is available.'
    return text


def _find_site(sites: list[dict[str, Any]], wanted: str) -> dict[str, Any] | None:
    """The site whose id, name (slug) or URL is `wanted`."""
    wanted = wanted.strip()
    for site in sites:
        if site.get("id") == wanted:
            return site
    lowered = wanted.lower()
    for site in sites:
        if str(site.get("slug", "")).lower() == lowered:
            return site
    bare = lowered.rstrip("/")
    for site in sites:
        url = str(site.get("url", "")).lower().rstrip("/")
        if url and url == bare:
            return site
    return None


def _site_not_found(wanted: str) -> str:
    return f"site_not_found: none of this key's sites has the id, name or URL {wanted.strip()!r}."


def _site_line(site: Mapping[str, Any]) -> str:
    return (
        f"{site.get('slug', '?')}: {site.get('url', '?')} "
        f"(version {site.get('version', '?')}, updated {site.get('updated_at', '?')})"
    )


# HTTP mode: the MCP request body carries the whole site, so allow a little more than the
# API's own 5 MiB limit and let the API answer payload_too_large itself.
MAX_HTTP_BODY_BYTES = 6 * 1024 * 1024
UNAUTHORIZED_RAW = (
    "unauthorized: send the header 'Authorization: Bearer' followed by a space and your AgenTack API key "
    "in your MCP client's configuration for this server."
)
UNAUTHORIZED_OAUTH = "unauthorized: your sign-in has expired. Disconnect AgenTack in your app and connect it again."


def _bearer_key(headers: Mapping[str, str]) -> str | None:
    value = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    scheme, _, token = value.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


def _redact(text: str, *secrets: str | None) -> str:
    """Belt and braces: keys and tokens must never reach tool output, whatever an error says."""
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def _result(text: str, *, is_error: bool = False, key: str | None = None, token: str | None = None) -> CallToolResult:
    # Returned directly (not raised as ToolError) so the model sees exactly
    # "<code>: <message>", without the SDK's "Error executing tool ..." prefix.
    return CallToolResult(content=[TextContent(type="text", text=_redact(text, key, token))], is_error=is_error)


CLIENT_REGISTRATION = ClientRegistrationOptions(enabled=True, default_scopes=[SCOPE])
REVOCATION = RevocationOptions(enabled=True)


def build_server(provider: AgenTackOAuthProvider | None = None) -> MCPServer:
    """The MCP server. With a provider, it is also an OAuth authorization server (the SDK's
    built-in auth) and /mcp requires a Bearer: an OAuth access token or a raw AgenTack key."""
    auth = None
    if provider is not None:
        auth = AuthSettings(
            # Plain strings: AuthSettings keeps a path-less issuer exactly (no trailing slash).
            issuer_url=provider.config.public_url,  # type: ignore[arg-type]
            resource_server_url=provider.config.resource_url,  # type: ignore[arg-type]
            validate_token_resource=True,
            client_registration_options=CLIENT_REGISTRATION,
            revocation_options=REVOCATION,
        )
    server = MCPServer(name="agentack", auth=auth, auth_server_provider=provider)

    async def caller(ctx: Context) -> tuple[Callable[[], AgenTackClient] | None, str | None, str | None, CallToolResult | None]:
        """(make_client, key, token, error): whose key this call uses. stdio: the environment's.
        HTTP: only this request's (a raw key, or the signed-in account's for an OAuth token),
        never the environment's, so nobody can act with someone else's key."""
        headers = ctx.headers
        if headers is None:
            return AgenTackClient.from_env, getenv(API_KEY_ENV) or None, None, None
        bearer = _bearer_key(headers)
        if bearer is None:
            return None, None, None, _result(UNAUTHORIZED_RAW, is_error=True)
        token = None
        if provider is not None and not bearer.startswith(RAW_KEY_PREFIX):
            # An OAuth access token (the auth middleware already checked it).
            token = bearer
            access = await provider.load_access_token(bearer)
            key = provider.agentack_key(access.account_id) if access and access.account_id is not None else None
            if key is None:
                return None, None, token, _result(UNAUTHORIZED_OAUTH, is_error=True, token=token)
        else:
            key = bearer
        return (lambda: AgenTackClient.from_env_with_key(key)), key, token, None

    async def resolve(client: AgenTackClient, wanted: str) -> dict[str, Any] | None:
        """The key's site whose id, name or URL is `wanted` (the API only takes ids)."""
        return _find_site(await client.list_sites(), wanted)

    def api_error(exc: AgenTackError, wanted: str, key: str | None, token: str | None) -> CallToolResult:
        # The API's 404 for a site is "not_found"; the tools call it site_not_found.
        if isinstance(exc, AgenTackAPIError) and exc.code == "not_found":
            return _result(_site_not_found(wanted), is_error=True, key=key, token=token)
        return _result(str(exc), is_error=True, key=key, token=token)

    @server.tool(title="Create website", description=CREATE_WEBSITE_DESCRIPTION, annotations=CREATE_WEBSITE_ANNOTATIONS)
    async def create_website(
        files: list[SiteFile], ctx: Context, name: Annotated[str, Field(description=NAME_FIELD)] = ""
    ) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        if not files:
            return _result("files must be a non-empty list; include at least index.html.", is_error=True, key=key, token=token)
        name = (name or "").strip() or None
        try:
            client = make_client()
            site = await client.create_site([f.model_dump() for f in files], name)
        except AgenTackError as exc:
            text = await _api_error_text(client, exc, name) if isinstance(exc, AgenTackAPIError) else str(exc)
            return _result(text, is_error=True, key=key, token=token)
        return _result(
            f"Published: {site.url}\n"
            f"id: {site.id}\n"
            f"name: {site.slug}\n"
            f"version: {site.version}",
            key=key,
            token=token,
        )

    @server.tool(title="Rename website", description=RENAME_WEBSITE_DESCRIPTION, annotations=RENAME_WEBSITE_ANNOTATIONS)
    async def rename_website(
        ctx: Context,
        site: Annotated[str, Field(description=SITE_FIELD)],
        new_name: Annotated[str, Field(description="The new name: 3-30 lowercase letters, digits and hyphens.")],
    ) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        new_name = (new_name or "").strip()
        if not (site or "").strip() or not new_name:
            return _result("site and new_name are both required.", is_error=True, key=key, token=token)
        try:
            client = make_client()
            found = await resolve(client, site)
            if found is None:
                return _result(_site_not_found(site), is_error=True, key=key, token=token)
            renamed = await client.rename_site(str(found["id"]), new_name)
        except AgenTackError as exc:
            text = await _api_error_text(client, exc, new_name) if isinstance(exc, AgenTackAPIError) else str(exc)
            return _result(text, is_error=True, key=key, token=token)
        old_url = found.get("url")
        moved = (
            f"The old address {old_url} redirects (301) to the new one for {OLD_ADDRESS_REDIRECT_DAYS} days."
            if isinstance(old_url, str) and old_url and old_url != renamed.url
            else f"The old address redirects (301) to the new one for {OLD_ADDRESS_REDIRECT_DAYS} days."
        )
        return _result(
            f"Renamed: {renamed.url}\n"
            f"id: {renamed.id}\n"
            f"name: {renamed.slug}\n"
            f"version: {renamed.version}\n"
            f"{moved}",
            key=key,
            token=token,
        )

    @server.tool(title="Update website", description=UPDATE_WEBSITE_DESCRIPTION, annotations=UPDATE_WEBSITE_ANNOTATIONS)
    async def update_website(
        ctx: Context, site: Annotated[str, Field(description=SITE_FIELD)], files: list[SiteFile]
    ) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        if not (site or "").strip():
            return _result("site is required.", is_error=True, key=key, token=token)
        if not files:
            return _result(
                "files must be a non-empty list with every file of the site, including index.html.",
                is_error=True, key=key, token=token,
            )
        try:
            client = make_client()
            found = await resolve(client, site)
            if found is None:
                return _result(_site_not_found(site), is_error=True, key=key, token=token)
            updated = await client.replace_site(str(found["id"]), [f.model_dump() for f in files])
        except AgenTackError as exc:
            return api_error(exc, site, key, token)
        return _result(
            f"Updated: {updated.url}\n"
            f"id: {updated.id}\n"
            f"name: {updated.slug}\n"
            f"version: {updated.version}",
            key=key,
            token=token,
        )

    @server.tool(title="Delete website", description=DELETE_WEBSITE_DESCRIPTION, annotations=DELETE_WEBSITE_ANNOTATIONS)
    async def delete_website(ctx: Context, site: Annotated[str, Field(description=SITE_FIELD)]) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        if not (site or "").strip():
            return _result("site is required.", is_error=True, key=key, token=token)
        try:
            client = make_client()
            found = await resolve(client, site)
            if found is None:
                return _result(_site_not_found(site), is_error=True, key=key, token=token)
            await client.delete_site(str(found["id"]))
        except AgenTackError as exc:
            return api_error(exc, site, key, token)
        return _result(
            f"Deleted: {found.get('url', '')} (id {found['id']}, name {found.get('slug', '')}). "
            "This can't be undone. The site no longer counts toward this key's site limit.",
            key=key,
            token=token,
        )

    @server.tool(title="List websites", description=LIST_WEBSITES_DESCRIPTION, annotations=LIST_WEBSITES_ANNOTATIONS)
    async def list_websites(ctx: Context) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        try:
            sites = await make_client().list_sites()
        except AgenTackError as exc:
            return _result(str(exc), is_error=True, key=key, token=token)
        if not sites:
            return _result("This key has no sites yet. Publish one with create_website.", key=key, token=token)
        count = f"{len(sites)} site" + ("" if len(sites) == 1 else "s")
        return _result(f"{count}:\n" + "\n".join(_site_line(site) for site in sites), key=key, token=token)

    @server.tool(title="Get website", description=GET_WEBSITE_DESCRIPTION, annotations=GET_WEBSITE_ANNOTATIONS)
    async def get_website(ctx: Context, site: Annotated[str, Field(description=SITE_FIELD)]) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        if not (site or "").strip():
            return _result("site is required.", is_error=True, key=key, token=token)
        try:
            client = make_client()
            found = await resolve(client, site)
            if found is None:
                return _result(_site_not_found(site), is_error=True, key=key, token=token)
            info = await client.get_site(str(found["id"]))
        except AgenTackError as exc:
            return api_error(exc, site, key, token)
        files = [f for f in info.get("files") or [] if isinstance(f, dict)]
        lines = [
            f"name: {info.get('slug', '?')}",
            f"url: {info.get('url', '?')}",
            f"id: {info.get('id', '?')}",
            f"version: {info.get('version', '?')}",
            f"created: {info.get('created_at', '?')}",
            f"updated: {info.get('updated_at', '?')}",
            f"files ({len(files)}, paths and sizes only; the API never returns contents):",
            *(f"- {f.get('path', '?')} ({f.get('size', '?')} bytes)" for f in sorted(files, key=lambda f: str(f.get("path")))),
        ]
        return _result("\n".join(lines), key=key, token=token)

    @server.tool(title="Check site name", description=CHECK_SITE_NAME_DESCRIPTION, annotations=CHECK_SITE_NAME_ANNOTATIONS)
    async def check_site_name(
        ctx: Context, name: Annotated[str, Field(description="The name to check: 3-30 lowercase letters, digits and hyphens.")]
    ) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        if not (name or "").strip():
            return _result("name is required.", is_error=True, key=key, token=token)
        try:
            check = await make_client().check_name(name.strip())
        except AgenTackError as exc:
            return _result(str(exc), is_error=True, key=key, token=token)
        checked = check.get("name", name.strip())
        if check.get("available"):
            return _result(f'"{checked}" is available.', key=key, token=token)
        suggestion = check.get("suggestion")
        text = f'"{checked}" is not available.'
        if isinstance(suggestion, str) and suggestion:
            text += f' "{suggestion}" is available.'
        return _result(text, key=key, token=token)

    @server.tool(title="Account status", description=ACCOUNT_STATUS_DESCRIPTION, annotations=ACCOUNT_STATUS_ANNOTATIONS)
    async def account_status(ctx: Context) -> CallToolResult:
        make_client, key, token, error = await caller(ctx)
        if error is not None or make_client is None:
            return error  # type: ignore[return-value]
        try:
            account = await make_client().get_account()
        except AgenTackError as exc:
            return _result(str(exc), is_error=True, key=key, token=token)
        return _result(account_summary(account), key=key, token=token)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:
        return PlainTextResponse("ok")

    return server


mcp = build_server()


MCP_PATH = "/mcp"
_LOCALHOST = ("127.0.0.1", "localhost", "::1")


class _NoGetStream:
    """Answer GET/HEAD on the MCP endpoint with 405 instead of opening an SSE stream.

    In stateless mode the server never sends messages of its own, so the optional GET
    stream would only hold a connection open until a proxy timeout: a crawler or agent
    following the URL from llms.txt would hang, and each one ties up the container. The
    MCP spec allows 405 here, and clients then carry on with POST. The Host/Origin check
    runs first, with the same settings as the SDK's, so a wrong host still gets 421.
    """

    def __init__(self, app: ASGIApp, security: TransportSecurityMiddleware) -> None:
        self.app = app
        self.security = security

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] in ("GET", "HEAD")
            and scope["path"].rstrip("/") == MCP_PATH
        ):
            response = await self.security.validate_request(Request(scope))
            if response is None:
                response = PlainTextResponse(
                    "This is an MCP endpoint (Streamable HTTP): add this URL to an MCP client, which "
                    "sends POST requests. See https://github.com/mrprogrammingx/agentack-mcp\n",
                    status_code=405,
                    headers={"Allow": "POST"},
                )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


REGISTRATIONS_PER_IP_PER_HOUR = 10


class _RegistrationLimit:
    """At most REGISTRATIONS_PER_IP_PER_HOUR dynamic client registrations per client IP
    (MCP_CLIENT_IP_HEADER behind the tunnel). Runs before the SDK's /register handler."""

    def __init__(self, app: ASGIApp, provider: AgenTackOAuthProvider) -> None:
        self.app = app
        self.provider = provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] == "POST" and scope["path"] == "/register":
            request = Request(scope)
            ip_hash = self.provider.crypto.mac("ip", client_ip(request, self.provider.config.client_ip_header))
            now = self.provider.now()
            if not self.provider.store.hit("register-ip", ip_hash, now, 3600, REGISTRATIONS_PER_IP_PER_HOUR):
                response = JSONResponse(
                    {"error": "invalid_client_metadata", "error_description": "too many registrations; try again later"},
                    status_code=429,
                    headers={"Retry-After": "3600", "Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_oauth(
    config: OAuthConfig, *, mailer: Mailer | None = None, clock: Callable[[], float] = time.time
) -> tuple[AgenTackOAuthProvider, SignIn]:
    store = Store(config.db_path)
    provider = AgenTackOAuthProvider(config, store, Crypto(config.encryption_key), clock)
    if mailer is None:
        mailer = ConsoleMailer() if config.mail_backend == "console" else ResendMailer(config.resend_api_key, config.mail_from)
    api_url = getenv(API_URL_ENV)
    return provider, SignIn(provider, mailer, api_url)


def _transport_security(allowed_hosts: list[str] | None, bind_host: str) -> TransportSecuritySettings:
    if allowed_hosts:
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"https://{h}" for h in allowed_hosts] + [f"http://{h}" for h in allowed_hosts],
        )
    if bind_host in _LOCALHOST:
        # The SDK's own default for a localhost bind, spelled out so _NoGetStream checks the same.
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


PROTECTED_RESOURCE_PATHS = ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp")
AUTHORIZATION_SERVER_PATH = "/.well-known/oauth-authorization-server"
OPENAI_CHALLENGE_PATH = "/.well-known/openai-apps-challenge"


def _replace_discovery_routes(app: Starlette, provider: AgenTackOAuthProvider) -> None:
    """Serve the discovery documents ourselves, in place of the SDK's routes.

    Protected resource (RFC 9728): the same document at /.well-known/oauth-protected-resource/mcp
    (where RFC 9728 puts it for /mcp, and where the 401's resource_metadata points) and at the
    root path, which some clients and directories read.

    Authorization server (RFC 8414): the SDK's document plus "none" in
    token_endpoint_auth_methods_supported. The SDK already registers and serves public
    clients without a secret; they are safe because every code needs its S256 PKCE verifier
    and refresh tokens rotate with reuse detection. Advertising it lets directory and
    desktop clients register as public PKCE clients.
    """
    resource = ProtectedResourceMetadata.model_validate(
        {
            "resource": provider.config.resource_url,
            "authorization_servers": [provider.config.public_url],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
            "resource_name": "AgenTack",
        }
    )
    resource_endpoint = cors_middleware(ProtectedResourceMetadataHandler(resource).handle, ["GET", "OPTIONS"])
    server_metadata = build_metadata(
        provider.config.public_url,  # type: ignore[arg-type]
        None,
        CLIENT_REGISTRATION,
        REVOCATION,
    )
    methods = list(server_metadata.token_endpoint_auth_methods_supported or [])
    if "none" not in methods:
        methods.append("none")
    server_metadata.token_endpoint_auth_methods_supported = methods
    server_endpoint = cors_middleware(MetadataHandler(server_metadata).handle, ["GET", "OPTIONS"])
    replaced = {*PROTECTED_RESOURCE_PATHS, AUTHORIZATION_SERVER_PATH}
    app.router.routes[:] = [r for r in app.router.routes if not (isinstance(r, Route) and r.path in replaced)]
    for path in PROTECTED_RESOURCE_PATHS:
        app.router.routes.insert(0, Route(path, endpoint=resource_endpoint, methods=["GET", "OPTIONS"]))
    app.router.routes.insert(0, Route(AUTHORIZATION_SERVER_PATH, endpoint=server_endpoint, methods=["GET", "OPTIONS"]))


def http_app(
    allowed_hosts: list[str] | None = None,
    bind_host: str = "127.0.0.1",
    oauth: tuple[AgenTackOAuthProvider, SignIn] | None = None,
    openai_challenge: str = "",
) -> Starlette:
    """The Streamable HTTP app, served at /mcp. Stateless: every request stands alone.

    With `allowed_hosts`, only those Host headers are accepted. Without it, only localhost
    Host headers are accepted when bound to localhost (the SDK's default), and any Host
    otherwise. GET on /mcp answers 405 (see `_NoGetStream`).

    With `oauth` (from build_oauth), the app is also an OAuth authorization server with
    email magic-link sign-in, and /mcp needs a Bearer: an access token or a raw key.
    Without it, /mcp works as before OAuth existed: the tool reads the caller's raw key.

    With `openai_challenge`, that token is served as plain text at OPENAI_CHALLENGE_PATH,
    which is how OpenAI's plugin portal checks who controls the host.
    """
    security = _transport_security(allowed_hosts, bind_host)
    provider, signin = oauth if oauth else (None, None)
    server = build_server(provider) if provider is not None else mcp
    app = server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_HTTP_BODY_BYTES,
        transport_security=security,
        host=bind_host,
    )
    if provider is not None and signin is not None:
        app.router.routes.extend(signin.routes())
        _replace_discovery_routes(app, provider)
        app.add_middleware(_RegistrationLimit, provider=provider)
    if openai_challenge:

        async def challenge(request: Request) -> Response:
            return PlainTextResponse(openai_challenge, headers={"Cache-Control": "no-store"})

        app.router.routes.append(Route(OPENAI_CHALLENGE_PATH, endpoint=challenge, methods=["GET"]))
    app.add_middleware(_NoGetStream, security=TransportSecurityMiddleware(security))
    return app


class _NoQueryInAccessLog(logging.Filter):
    """uvicorn's access log prints the full path. Sign-in links and /authorize carry tokens,
    state and handles in the query string, so the query is dropped from every line."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
            record.args = (*args[:2], args[2].split("?", 1)[0] + "?…", *args[3:])
        return True


def _log_config() -> dict:
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config["filters"] = {"no_query": {"()": _NoQueryInAccessLog}}
    config["handlers"]["access"]["filters"] = ["no_query"]
    config["loggers"]["agentack_mcp"] = {"handlers": ["default"], "level": "INFO", "propagate": False}
    return config


def _delete_account(email_raw: str) -> int:
    """Delete an account (stored key, tokens, codes, pending links) by email address. The
    AgenTack key itself stays; the AgenTack operator deletes it with delete-key."""
    email = normalize_email(email_raw)
    if email is None:
        print("error: that doesn't look like an email address", file=sys.stderr)
        return 2
    try:
        key = oauth_config._decode_key(os.environ.get(oauth_config.ENCRYPTION_KEY_ENV, ""))
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    path = os.environ.get(oauth_config.DB_PATH_ENV, "").strip() or oauth_config.DEFAULT_DB_PATH
    if not Path(path).exists():
        print(f"error: no database at {path}", file=sys.stderr)
        return 2
    deleted = Store(path).delete_account(Crypto(key).mac("email", email))
    print("Deleted the account, its stored key and its tokens." if deleted else "No account for that address.")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agentack-mcp", description=__doc__)
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP at /mcp instead of stdio")
    parser.add_argument("--host", default=os.environ.get("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MCP_PORT", "8080")))
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    delete = commands.add_parser(
        "delete-account", help="HTTP mode: delete an account (stored key, tokens) by email; needs MCP_DB_PATH and MCP_ENCRYPTION_KEY"
    )
    delete.add_argument("email", metavar="EMAIL")
    args = parser.parse_args(argv)

    if args.command == "delete-account":
        raise SystemExit(_delete_account(args.email))

    if not args.http:
        mcp.run("stdio")
        return

    if getenv(API_KEY_ENV):
        parser.error(
            f"{API_KEY_ENV} must not be set in --http mode: each caller sends their own key "
            "as an Authorization: Bearer header."
        )
    if not getenv(API_URL_ENV):
        parser.error(f"{API_URL_ENV} is required")
    try:
        config, missing = load_oauth_config()
        openai_challenge = oauth_config.load_openai_challenge()
    except ConfigError as exc:
        parser.error(str(exc))
    allowed = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

    import uvicorn

    log_config = _log_config()
    logging.config.dictConfig(log_config)
    oauth = None
    if config is None:
        if any(getenv(name) for name in oauth_config.OAUTH_SETTINGS):
            logger.warning("OAuth sign-in is off: %s not set. Raw-key auth only.", ", ".join(missing))
        else:
            logger.info("OAuth sign-in is off (MCP_PUBLIC_URL and friends not set). Raw-key auth only.")
    else:
        oauth = build_oauth(config)
        if not allowed:
            allowed = [config.public_url.split("://", 1)[1]]
        logger.info("OAuth sign-in is on: issuer %s, mail via %s", config.public_url, config.mail_backend)
        if config.reviewer_email:
            logger.info("Reviewer password sign-in is on")

    # uvicorn's access log has the method, path (query dropped) and status, never headers.
    app = http_app(allowed, args.host, oauth, openai_challenge)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", log_config=log_config)


if __name__ == "__main__":
    main()
