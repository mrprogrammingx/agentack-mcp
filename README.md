# agentack-mcp

[![Claude Directory](https://img.shields.io/badge/Claude-Official_Connector_Directory-D97757?style=for-the-badge&logo=claude&logoColor=white)](https://claude.ai/directory/connectors/agentack)
[![Gemini CLI](https://img.shields.io/badge/Gemini_CLI-Extensions_Gallery-4285F4?style=for-the-badge&logo=google&logoColor=white)](https://geminicli.com/extensions/?name=mrprogrammingxagentack-mcp)
[![AgenTack MCP connector – tool definition quality and endpoint health on Glama](https://glama.ai/mcp/connectors/io.github.mrprogrammingx/agentack-mcp/badges/score.svg)](https://glama.ai/mcp/connectors/io.github.mrprogrammingx/agentack-mcp)
[![agentack-mcp MCP server – tools and quality score on Glama](https://glama.ai/mcp/servers/mrprogrammingx/agentack-mcp/badges/score.svg)](https://glama.ai/mcp/servers/mrprogrammingx/agentack-mcp)
[![M8ven Score](https://m8ven.ai/badge/mcp/mrprogrammingx-agentack-mcp-vjctny?v=7c5fc93ccdbf6762d88837a0574577b1)](https://m8ven.ai/mcp/mrprogrammingx-agentack-mcp-vjctny?s=readme)
[![Listed in GitHub MCP Registry](https://img.shields.io/badge/GitHub-Listed_in_MCP_Registry-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/mcp/mrprogrammingx/agentack-mcp)

An [MCP](https://modelcontextprotocol.io) server for [AgenTack](https://agentack.app)
([source](https://github.com/mrprogrammingx/agentack)), a service that hosts web pages and
static sites. Ask your AI app to put a page online and it answers with a public link; it can
also change, rename, list and delete your sites.

AgenTack is the service: it stores and serves static sites behind an HTTP API
(`POST /v1/sites`), and its dashboard is at [agentack.app](https://agentack.app). This
repository is only a client for it. It gives an MCP client (Claude Code, Claude Desktop,
Gemini CLI, ...) tools for the whole site API: publish a site and get its public URL,
update, rename, list, inspect and delete sites, check whether a name is free, and see the
key's limits and usage.

- Transports: **stdio** (default; runs on the user's machine with their key in the
  environment) and **Streamable HTTP** (`--http`; a hosted server where each caller sends
  their own key as an `Authorization: Bearer` header, or signs in with an email magic link
  over OAuth). See [Hosted mode](#hosted-mode-http).
- Eight tools:
  - `create_website(files, name)`: puts a new site online and returns its public link.
    Every call makes another site; `update_website` changes an existing one. Each file is
    `{path, content, encoding}`, where `encoding` is `"utf8"` (default) or `"base64"`. `name` is optional (see
    [Site names](#site-names)): without one, AgenTack names the site after the page's
    `<title>`.
  - `rename_website(site, new_name)`: `site` is the site's id, its current name or its
    URL; returns the new URL. The old address redirects to the new one for 90 days.
  - `update_website(site, files)`: replaces every file of the site (`PUT /v1/sites/{id}`),
    with files in the same shape as `create_website`. Send every file: anything left out
    is removed. Updates count toward the key's update limit (see `account_status`).
  - `delete_website(site)`: deletes the site (`DELETE /v1/sites/{id}`). It can't be
    undone; the name stays held from other keys for 90 days.
  - `list_websites()`: each site's name, URL, version and last update (`GET /v1/sites`).
  - `get_website(site)`: one site's details and its file paths and sizes
    (`GET /v1/sites/{id}`). The API never returns file contents, so to edit a site the
    model needs the files it published, or must rebuild them.
  - `check_site_name(name)`: whether a name is available now, with a suggestion if not
    (`GET /v1/names/{name}`).
  - `account_status()`, no arguments: the key's kind (`trial`, `kept` or `standard`),
    sites and updates used of its limits, upload limits and rules, and how to have trial
    limits lifted, all from AgenTack's `GET /v1/account`. Its description says it answers
    whether there is room for another site or update, including after a `trial_limit` or
    `site_limit_reached` error. Example answer:

    ```
    Kept free key: 3 of 3 sites used, 4 of 10 updates used.
    Upload limits: at most 20 files per site, 512 KiB per file, 2 MiB per site.
    Trial rules apply (no scripts; allowed file types: css, html, ...).
    This key has the free-trial limits. To have them lifted, email help@example.com.
    ```
- The tool descriptions tell the model the AgenTack limits and sandbox rules, so it
  writes a valid site on the first try.
- No client-side validation beyond "files is a non-empty list": AgenTack is the single
  source of truth. Its errors come back to the model as tool errors made of the error code and
  message (for example `index_missing: ...`), so the model can fix the files and retry.

## Quick start (hosted, nothing to install)

Connect your client, sign in with your email when asked (there is no password), then ask:
"Create a one-page website for a coffee shop and publish it."

### Claude (web and desktop)

AgenTack is listed in the official Claude Connector Directory, so there is no URL to
configure:

1. Open **Claude** → **Settings** → **Connectors**.
2. Search for **AgenTack** and click **Connect**.
3. Authorize with your AgenTack account (your email; the first sign-in creates it).

### Claude Code (CLI)

```bash
claude mcp add --transport http agentack https://mcp.agentack.app/mcp
```

Then run `/mcp` in Claude Code, pick `agentack` and sign in.

### Gemini CLI and Antigravity CLI (`agy`)

This repository is both a Gemini CLI extension and an Antigravity CLI plugin, so the same
URL installs directly in either:

```bash
# Gemini CLI
gemini extensions install https://github.com/mrprogrammingx/agentack-mcp

# Antigravity CLI
agy plugin install https://github.com/mrprogrammingx/agentack-mcp
```

To sign in, run `/mcp auth agentack` in Gemini CLI if the page doesn't open by itself. In
Antigravity CLI, run `/plugin`, expand **agentack** under Installed and choose **Sign in**.

### Codex (CLI, IDE extension and desktop app)

```bash
codex mcp add agentack --url https://mcp.agentack.app/mcp
```

If the sign-in page doesn't open by itself, run:

```bash
codex mcp login agentack
```

Or add the server to `~/.codex/config.toml`, which all three share, then run the login
command:

```toml
[mcp_servers.agentack]
url = "https://mcp.agentack.app/mcp"
```

### VS Code (GitHub Copilot)

[![Install in VS Code](https://img.shields.io/badge/VS_Code-Install_AgenTack-0098FF?style=for-the-badge)](https://vscode.dev/redirect/mcp/install?name=agentack&config=%7B%22type%22%3A%22http%22%2C%22url%22%3A%22https%3A%2F%2Fmcp.agentack.app%2Fmcp%22%7D)

Click the button, confirm the install in VS Code and sign in when asked. Then use AgenTack
from Copilot Chat in agent mode.

### Other MCP clients (Cursor, Windsurf, VS Code, ...)

Add the remote Streamable HTTP server `https://mcp.agentack.app/mcp`. For Cursor, in
`~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "agentack": {
      "url": "https://mcp.agentack.app/mcp"
    }
  }
}
```

Windsurf uses `serverUrl` instead of `url`. VS Code uses `servers` instead of `mcpServers`,
with `"type": "http"` next to `url`. For ChatGPT and the Gemini app, see
[Connecting from chat apps](#connecting-from-chat-apps-oauth-sign-in).

### With an API key instead of signing in

Get a free trial key on [agents.agentack.site](https://agents.agentack.site/#try) ("Try it
free"), or a permanent one from the operator, and send it as a Bearer header. Claude Code:

```bash
claude mcp add --transport http agentack https://mcp.agentack.app/mcp --header "Authorization: Bearer your-key"
```

For Gemini CLI, Cursor and VS Code, see
[Connecting to a hosted server](#connecting-to-a-hosted-server).

## Install and run

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

Run it without cloning (what the client configs below use):

```bash
uvx --from git+https://github.com/mrprogrammingx/agentack-mcp agentack-mcp --help
```

Or clone it to develop:

```bash
git clone https://github.com/mrprogrammingx/agentack-mcp.git
cd agentack-mcp
uv sync
```

Configuration is read from the environment only:

| Variable             | Example                 | Notes                       |
| -------------------- | ----------------------- | --------------------------- |
| `AGENTACK_API_URL` | `http://localhost:8000` | Base URL, no trailing slash |
| `AGENTACK_API_KEY` | `ap_...`                | Bearer key                  |

If either is missing, the tools return a clear error (the server still starts). The key is
never logged or returned.

Run the server (it speaks MCP over stdin/stdout, so you normally let your MCP client
start it):

```bash
AGENTACK_API_URL=http://localhost:8000 AGENTACK_API_KEY=... uv run agentack-mcp
```

Run the tests (no network needed; the API is mocked with `respx`):

```bash
uv run pytest -q
```

### A local AgenTack to try it against

In a checkout of the [agentack](https://github.com/mrprogrammingx/agentack) repo:

```bash
docker compose up -d
```

```bash
docker compose exec -T api agentack create-key --name mcp
```

## Client configuration

These run the server locally over stdio, with your key in its environment. Replace the URL
and key with your own. To run a checkout instead of the published code, replace
`uvx --from git+https://github.com/mrprogrammingx/agentack-mcp agentack-mcp` with
`uv run --directory /path/to/agentack-mcp agentack-mcp`.

### Claude Code

```bash
claude mcp add agentack -e AGENTACK_API_URL=http://localhost:8000 -e AGENTACK_API_KEY=your-key -- uvx --from git+https://github.com/mrprogrammingx/agentack-mcp agentack-mcp
```

### Claude Desktop

In `claude_desktop_config.json` (Settings > Developer > Edit Config):

```json
{
  "mcpServers": {
    "agentack": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/mrprogrammingx/agentack-mcp", "agentack-mcp"],
      "env": {
        "AGENTACK_API_URL": "http://localhost:8000",
        "AGENTACK_API_KEY": "your-key"
      }
    }
  }
}
```

Claude Desktop may not see your shell's `PATH`; if `uvx` is not found, use its absolute
path (`which uvx`) as `command`.

### Gemini CLI

Fastest: install the hosted server as a Gemini CLI extension, then sign in with your
email when Gemini opens the browser (or run `/mcp auth agentack`):

```bash
gemini extensions install https://github.com/mrprogrammingx/agentack-mcp
```

To run it locally instead, in `~/.gemini/settings.json` (or `.gemini/settings.json` in a project):

```json
{
  "mcpServers": {
    "agentack": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/mrprogrammingx/agentack-mcp", "agentack-mcp"],
      "env": {
        "AGENTACK_API_URL": "http://localhost:8000",
        "AGENTACK_API_KEY": "your-key"
      }
    }
  }
}
```

## Hosted mode (HTTP)

`agentack-mcp --http` serves MCP over Streamable HTTP at `/mcp` (stateless, JSON
responses) and a health check at `/healthz`. It is meant to run next to AgenTack, so
users can add it by URL instead of installing anything.

- **Each caller's own key.** The tools read the key from the request's
  `Authorization: Bearer` header (followed by the caller's AgenTack key) and forward it to the API. The server
  has no key of its own: it refuses to start in `--http` mode if `AGENTACK_API_KEY` is
  set, so nobody can ever publish with a shared key.
- **Or OAuth sign-in** (optional, see [OAuth vs raw key](#oauth-vs-raw-key)): with the
  OAuth settings, the server is also an OAuth authorization server, and chat apps connect
  by URL. Their users sign in with an email magic link and publish with their own key.
- Without OAuth settings, listing tools works without a key, and calling a tool
  without one returns `unauthorized: ...` as a tool error. **With OAuth on, every request
  to `/mcp` needs a Bearer, listing tools included**: an OAuth access token or a raw key.
  Without one the answer is `401` with
  `WWW-Authenticate: Bearer resource_metadata="…/.well-known/oauth-protected-resource/mcp"`,
  which is how chat apps find out they should start the OAuth flow.
- `MCP_ALLOWED_HOSTS` (comma-separated) limits the accepted `Host` headers, for example to
  the public hostname. Other hosts get `421`.
- Request bodies up to 6 MiB are accepted; the API enforces its own 5 MiB limit.
- Keys are never logged or returned.

Run it locally:

```bash
AGENTACK_API_URL=http://localhost:8000 uv run agentack-mcp --http --port 8080
```

Deploying with Docker next to AgenTack (Cloudflare Tunnel, no host ports):
[docs/DEPLOY.md](docs/DEPLOY.md).

### Connecting to a hosted server

The public server is `https://mcp.agentack.app/mcp`. For your own deployment, use its URL instead. Replace
`your-key` with your AgenTack API key.

Each client names the URL field differently, so copy the snippet for your client: a
Gemini CLI config pasted into Cursor, for example, does not connect.

| Client | Where | URL field |
| --- | --- | --- |
| Claude Code | `claude mcp add` | `--transport http` + URL |
| Gemini CLI | `~/.gemini/settings.json` | `httpUrl` |
| Cursor | `~/.cursor/mcp.json` (or `.cursor/mcp.json` in a project) | `url` |
| VS Code | `.vscode/mcp.json` | `servers` with `"type": "http"` and `url` |

Claude Code:

```bash
claude mcp add --transport http agentack https://mcp.agentack.app/mcp --header "Authorization: Bearer your-key"
```

Gemini CLI (`~/.gemini/settings.json`). `${AGENTACK_API_KEY}` is read from your
environment:

```json
{
  "mcpServers": {
    "agentack": {
      "httpUrl": "https://mcp.agentack.app/mcp",
      "headers": { "Authorization": "Bearer ${AGENTACK_API_KEY}" }
    }
  }
}
```

Cursor (`~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "agentack": {
      "url": "https://mcp.agentack.app/mcp",
      "headers": { "Authorization": "Bearer your-key" }
    }
  }
}
```

VS Code (`.vscode/mcp.json`). VS Code asks for the key once and stores it, so it is
never written in the file:

```json
{
  "inputs": [
    {
      "type": "promptString",
      "id": "agentack-key",
      "description": "AgenTack API key",
      "password": true
    }
  ],
  "servers": {
    "agentack": {
      "type": "http",
      "url": "https://mcp.agentack.app/mcp",
      "headers": { "Authorization": "Bearer ${input:agentack-key}" }
    }
  }
}
```

### Connecting from chat apps (OAuth sign-in)

claude.ai, ChatGPT and the Gemini app can't send a header: they connect by URL and sign
you in. Use the URL `https://mcp.agentack.app/mcp` (or your own deployment's).
The menus move from time to time; look for "custom connector" or "MCP server".

- **claude.ai** (also Claude Desktop and mobile, which share the connectors): Settings →
  Connectors, search for **AgenTack**, then **Connect**. For your own deployment, choose
  **Add custom connector** instead: name `AgenTack`, its URL, no client ID or secret.
- **ChatGPT**: Settings → Apps & Connectors → Advanced settings → turn on **Developer
  mode**, then **Create** a connector with the URL as above and authentication **OAuth**.
  Pick it in a chat from the tools menu.
- **The Gemini app**: where your plan lets you add a remote MCP server by URL, add the URL
  as above with OAuth sign-in.

The app opens a sign-in page: "**Your app** will publish websites with your AgenTack
account", and an email field. You get an email "Sign in to AgenTack" with a link that
works once, for 15 minutes, **in the same browser**. Open it, choose **Sign in**, and a
"You're signed in" page shows your account's limits (for example "Your account can have up to
3 sites (free-account rules apply)"), then continues to the app after 3 seconds, or at once with
**Continue**. There is no password. Keys made by sign-in start with the free-trial limits;
ask the assistant for your account status to see them, and how to have them lifted.

Your account is your email: the first sign-in creates an AgenTack key for it (a kept key:
it never expires but has the free-trial limits; ask the operator to lift them). If the
email already kept a trial site ("Keep it" on AgenTack), signing in links those sites to
the account. Each later sign-in from another app reuses the same key.

### OAuth vs raw key

| | OAuth sign-in | Raw key (`Authorization: Bearer ap_…`) |
| --- | --- | --- |
| Clients | claude.ai, ChatGPT, the Gemini app, MCP Inspector, any client with MCP OAuth | Claude Code, Gemini CLI, Cursor, VS Code, scripts |
| What you hold | Nothing: the app holds a 1-hour access token and a 30-day refresh token | The key, in the client's config |
| Key | One kept key per email, created and stored (encrypted) by the server | Any key you have: trial, kept or standard |
| Revoking | Disconnect in the app (or `/revoke`); the operator can delete the account | Revoke the key in AgenTack |

Both work against the same URL at once: a Bearer starting with `ap_` is a raw key, passed
to AgenTack as before; anything else must be an access token this server issued.

### How the OAuth server works

- Endpoints: `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource/mcp` (and the same document at
  `/.well-known/oauth-protected-resource`), `/register` (dynamic client registration),
  `/authorize`, `/token`, `/revoke`. Issuer: `MCP_PUBLIC_URL`; resource: `MCP_PUBLIC_URL/mcp`.
- Authorization code with PKCE (S256 only). Codes last 5 minutes and work once (a replayed
  code revokes what it issued). Access tokens are opaque and last 1 hour; refresh tokens
  last 30 days and rotate on every use, and presenting a used one revokes the whole chain.
  Only SHA-256 hashes of codes and tokens are stored.
- Registration: redirect URIs must be https, or http on `localhost`/`127.0.0.1`; at most
  10 registrations per IP per hour. `/authorize` needs an exact redirect-URI match.
- Sign-in: always the same "Check your email" page (it never tells whether an account
  exists); 3 links per email and 10 per IP per hour. The link page only shows a button
  (mail scanners open links); the POST uses it up. Pages have no scripts, a strict CSP,
  a CSRF token on every form, `Cache-Control: no-store` and `Referrer-Policy: no-referrer`.
- The server gets an account's key from AgenTack's internal endpoint (on the Docker
  network only, with a shared secret) and stores it encrypted (AES-GCM) in SQLite; later
  sign-ins reuse it. The key request is `POST /internal/v1/accounts/key` with
  `{"email": ..., "client": ...}`: `client` is the name the person's app registered
  (its `client_name`, for example "Claude"), trimmed and cut to 200 characters, and it is
  left out when the app has no name. AgenTack uses it only for its admin stats; it never
  changes the sign-in. Emails are personal data: never logged, stored only as an HMAC once
  a link is used, and `agentack-mcp delete-account EMAIL` deletes an account.

| Variable | Example | Notes |
| --- | --- | --- |
| `MCP_PUBLIC_URL` | `https://mcp.example.com` | Issuer and base of the sign-in links. https, no path. |
| `MCP_DB_PATH` | `/data/agentack-mcp.db` | SQLite file (default shown). |
| `MCP_ENCRYPTION_KEY` | 32 random bytes, base64 | Encrypts stored keys. **Secret.** |
| `RESEND_API_KEY` | `re_…` | Sends the email through Resend's HTTP API. **Secret.** |
| `MAIL_FROM` | `AgenTack <noreply@example.com>` | On a domain verified in Resend. |
| `AGENTACK_INTERNAL_URL` | `http://api:8002` | AgenTack's internal key endpoint (default shown). |
| `AGENTACK_INTERNAL_SECRET` | | The same value as `AGENTACK_INTERNAL_SECRET` in the AgenTack app. **Secret.** |
| `MCP_CLIENT_IP_HEADER` | `CF-Connecting-IP` | Client IP for rate limits, behind a proxy. Empty: the TCP peer. |
| `MCP_MAIL_BACKEND` | `resend` | `console` prints links instead (only for a localhost `MCP_PUBLIC_URL`). |
| `MCP_REVIEWER_EMAIL`, `MCP_REVIEWER_PASSWORD` | | One demo account that app-directory reviewers open with a password (at least 20 characters). Both empty: off. **Secret.** |
| `MCP_OPENAI_CHALLENGE` | | OpenAI's domain-verification token, served at `/.well-known/openai-apps-challenge`. Empty: 404. |

OAuth is on only when `MCP_PUBLIC_URL`, `MCP_ENCRYPTION_KEY`, `MAIL_FROM`,
`AGENTACK_INTERNAL_SECRET` and (for Resend) `RESEND_API_KEY` are all set. Otherwise HTTP
mode starts with raw-key auth only and says so in the log. Setup, Resend domain
verification and a local test with the MCP Inspector: [docs/DEPLOY.md](docs/DEPLOY.md).

## Example prompt

> Create a one-page website for a coffee shop and publish it.

The assistant writes `index.html` (and any CSS, JS or images), calls `create_website`,
and answers with the URL, for example:

```
Published: https://coffee-corner.agentack.site/
id: ...
name: coffee-corner
version: 1
```

> Rename it to bean-there.

```
Renamed: https://bean-there.agentack.site/
id: ...
name: bean-there
version: 1
The old address https://coffee-corner.agentack.site/ redirects (301) to the new one for 90 days.
```

## What AgenTack is told about the app

Every request to the AgenTack API carries `X-AgenTack-Via: mcp`, so AgenTack can record
how a site was made. When the connected AI app's name is known, `X-AgenTack-App` carries
it: the name a signed-in app registered, else the name in the MCP `clientInfo`. It is cut
to at most 64 printable ASCII characters. Without a name the header is left out, as it
usually is for a hosted server used with a raw key, where clients on older MCP protocol
versions don't repeat their name on each request. These two headers say nothing else
about the person.

## Site names

Every site lives at its name under agentack.site, for example `https://coffee.agentack.site/`. The tools always show the `url`
AgenTack returns and never build an address from a name, so sites with an older 16-character
name (`k3vq7m2xw4tpa5re`) and addresses on another deployment work the same way.

- A name is 3 to 30 characters: lowercase letters, digits and hyphens, starting with a
  letter, ending with a letter or a digit, no `--`. AgenTack checks it; this server doesn't.
- `create_website` sends `name` only when it isn't empty. Without one, AgenTack names the
  site after the page's `<title>` (or its first `<h1>`), adding `-2` to `-9` if that is
  taken, else a random readable name like `calm-river-4821`. Free trial keys always get a
  random name.
- Name errors come back as tool errors with AgenTack's message: `name_invalid` (the
  message states the rules), `name_unavailable` (taken, reserved or recently released) and
  `name_not_allowed` (free trial keys can't choose a name). After `name_unavailable`, the
  tool asks AgenTack (`GET /v1/names/{name}`) for an available name and adds it:

  ```
  name_unavailable: That site name is not available. ...
  Suggestion: "coffee-corner-2" is available.
  ```

- `rename_website` finds the site among the key's sites (`GET /v1/sites`) by id, name or
  URL, then calls `PATCH /v1/sites/{id}`. The old address redirects (301) to the new one
  for 90 days. A site can be renamed 5 times in 24 hours; after that the error is
  `rate_limited: ...` (with a Retry-After header: the number of seconds to wait). The other errors are the three
  name errors, `site_not_found` and `unauthorized`.

## AgenTack rules the tool descriptions pass on

- `index.html` is required at the root.
- Allowed extensions: html, css, js, json, txt, svg, png, jpg, jpeg, webp, gif, avif, ico,
  woff2, woff, ttf, otf, mp4, webm.
- At most 100 files per site, 1 MiB per file after decoding, 5 MiB per request, 10 sites
  per key. These are the standard limits; a trial or kept key has lower ones, which
  `account_status` reports, and no JavaScript, forms, iframes, SVG files or video.
- Sites run in a sandbox with an opaque origin: classic scripts run, inline or from a file;
  ES modules, fetch and CSS fonts can't load the site's own files; no localStorage,
  sessionStorage or cookies.
- Images, stylesheets and web fonts from other https addresses load. Remote scripts, and
  APIs that allow any origin (CORS), work with standard keys only.

## Out of scope (for now)

- Sign-in with Google or a password, and a web dashboard login (sign-in is an email
  magic link only).
- Instagram import.

## Note on the MCP SDK

This uses the official `mcp` Python SDK 2.x, where `FastMCP` was renamed `MCPServer`
(`from mcp.server.mcpserver import MCPServer`). It is the same decorator-based API.

## License

MIT

Made by Amir Zare ([amirzare.com](https://amirzare.com)).
