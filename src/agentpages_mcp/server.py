"""MCP server (stdio) with one tool, `create_website`, that publishes through AgentPages."""

from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import BaseModel, Field

from agentpages_mcp.client import API_KEY_ENV, AgentPagesClient, AgentPagesError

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


def _redact(text: str) -> str:
    """Belt and braces: the key must never reach tool output, whatever an error says."""
    key = os.environ.get(API_KEY_ENV, "").strip()
    return text.replace(key, "***") if key else text


def _result(text: str, *, is_error: bool = False) -> CallToolResult:
    # Returned directly (not raised as ToolError) so the model sees exactly
    # "<code>: <message>", without the SDK's "Error executing tool ..." prefix.
    return CallToolResult(content=[TextContent(type="text", text=_redact(text))], is_error=is_error)


@mcp.tool(description=CREATE_WEBSITE_DESCRIPTION)
async def create_website(files: list[SiteFile]) -> CallToolResult:
    if not files:
        return _result("files must be a non-empty list; include at least index.html.", is_error=True)
    try:
        client = AgentPagesClient.from_env()
        site = await client.create_site([f.model_dump() for f in files])
    except AgentPagesError as exc:
        return _result(str(exc), is_error=True)
    return _result(
        f"Published: {site.url}\n"
        f"id: {site.id}\n"
        f"slug: {site.slug}\n"
        f"version: {site.version}"
    )


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
