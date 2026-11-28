"""MCP server with one tool, `create_website`, that publishes through AgentPages.

stdio (default): one local user; the key comes from AGENTPAGES_API_KEY.
--http: a hosted server at /mcp; each caller sends their own key as a Bearer header.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Mapping

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from agentpages_mcp.client import API_KEY_ENV, API_URL_ENV, AgentPagesClient, AgentPagesError

CREATE_WEBSITE_DESCRIPTION = """\
Publish a static website on AgentPages and return its public URL.

Pass every file of the site in `files`. Each file has a `path` (relative, e.g.
"index.html" or "css/style.css"), its `content`, and an `encoding`: "utf8" for text
files (the default) or "base64" for binary files such as images.

Limits (the API rejects anything else):
- `index.html` is required at the root.
- Allowed extensions: html, css, js, svg, png, jpg, jpeg, webp, ico, txt, json.
- At most 100 files per site, 1 MiB per file after decoding, 5 MiB per request.
- At most 10 sites per API key.

Sandbox rules (sites are served in a sandbox with an opaque origin):
- Only classic `<script src="...">` works. No ES modules (`type="module"`, `import`).
- No fetch/XHR of the site's own files: inline any data in a JS file or the HTML.
- No localStorage, sessionStorage or cookies.
- No external network resources: no CDNs, web fonts, remote images or APIs.
  Ship everything as files in the site, or inline it.

On an error the tool returns "<code>: <message>" from the API (for example
index_missing, path_invalid, payload_too_large, validation_error). Fix the files and
call the tool again.
"""


class SiteFile(BaseModel):
    path: str = Field(description='Relative path in the site, e.g. "index.html" or "img/logo.png".')
    content: str = Field(description="File content: text for utf8, base64 text for base64.")
    encoding: str = Field(default="utf8", description='"utf8" for text files, "base64" for binary files.')


mcp = MCPServer(name="agentpages")

# HTTP mode: the MCP request body carries the whole site, so allow a little more than the
# API's own 5 MiB limit and let the API answer payload_too_large itself.
MAX_HTTP_BODY_BYTES = 6 * 1024 * 1024


def _bearer_key(headers: Mapping[str, str]) -> str | None:
    value = next((v for k, v in headers.items() if k.lower() == "authorization"), "")
    scheme, _, token = value.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


def _redact(text: str, key: str | None) -> str:
    """Belt and braces: the key must never reach tool output, whatever an error says."""
    return text.replace(key, "***") if key else text


def _result(text: str, *, is_error: bool = False, key: str | None = None) -> CallToolResult:
    # Returned directly (not raised as ToolError) so the model sees exactly
    # "<code>: <message>", without the SDK's "Error executing tool ..." prefix.
    return CallToolResult(content=[TextContent(type="text", text=_redact(text, key))], is_error=is_error)


@mcp.tool(description=CREATE_WEBSITE_DESCRIPTION)
async def create_website(files: list[SiteFile], ctx: Context) -> CallToolResult:
    headers = ctx.headers
    if headers is None:
        # stdio: one local user, key from the environment.
        key = os.environ.get(API_KEY_ENV, "").strip() or None
        make_client = AgentPagesClient.from_env
    else:
        # HTTP: many users. The key comes only from this request, never from the environment,
        # so nobody can publish with someone else's key.
        key = _bearer_key(headers)
        if key is None:
            return _result(
                "unauthorized: send your AgentPages API key as an 'Authorization: Bearer <key>' header "
                "in your MCP client's configuration for this server.",
                is_error=True,
            )
        make_client = lambda: AgentPagesClient.from_env_with_key(key)  # noqa: E731
    if not files:
        return _result("files must be a non-empty list; include at least index.html.", is_error=True, key=key)
    try:
        site = await make_client().create_site([f.model_dump() for f in files])
    except AgentPagesError as exc:
        return _result(str(exc), is_error=True, key=key)
    return _result(
        f"Published: {site.url}\n"
        f"id: {site.id}\n"
        f"slug: {site.slug}\n"
        f"version: {site.version}",
        key=key,
    )


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> Response:
    return PlainTextResponse("ok")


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
                    "sends POST requests. See https://github.com/mrprogrammingx/agentpages-mcp\n",
                    status_code=405,
                    headers={"Allow": "POST"},
                )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def http_app(allowed_hosts: list[str] | None = None, bind_host: str = "127.0.0.1") -> Starlette:
    """The Streamable HTTP app, served at /mcp. Stateless: every request stands alone.

    With `allowed_hosts`, only those Host headers are accepted. Without it, only localhost
    Host headers are accepted when bound to localhost (the SDK's default), and any Host
    otherwise. GET on /mcp answers 405 (see `_NoGetStream`).
    """
    if allowed_hosts:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=allowed_hosts,
            allowed_origins=[f"https://{h}" for h in allowed_hosts] + [f"http://{h}" for h in allowed_hosts],
        )
    elif bind_host in _LOCALHOST:
        # The SDK's own default for a localhost bind, spelled out so _NoGetStream checks the same.
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )
    else:
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    app = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        max_request_body_size=MAX_HTTP_BODY_BYTES,
        transport_security=security,
        host=bind_host,
    )
    app.add_middleware(_NoGetStream, security=TransportSecurityMiddleware(security))
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agentpages-mcp", description=__doc__)
    parser.add_argument("--http", action="store_true", help="serve Streamable HTTP at /mcp instead of stdio")
    parser.add_argument("--host", default=os.environ.get("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MCP_PORT", "8080")))
    args = parser.parse_args(argv)

    if not args.http:
        mcp.run("stdio")
        return

    if os.environ.get(API_KEY_ENV):
        parser.error(
            f"{API_KEY_ENV} must not be set in --http mode: each caller sends their own key "
            "as an Authorization: Bearer header."
        )
    if not os.environ.get(API_URL_ENV):
        parser.error(f"{API_URL_ENV} is required")
    allowed = [h.strip() for h in os.environ.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()]

    import uvicorn

    # uvicorn's access log has the method, path and status only, never headers.
    uvicorn.run(http_app(allowed, args.host), host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
