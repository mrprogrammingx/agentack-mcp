# Deploying hosted agentack-mcp next to AgenTack

This runs `agentack-mcp --http` as its own Compose project on the AgenTack host. It joins
AgenTack's Docker network (`agentack_net`) as an external network, so:

- the AgenTack repository and its compose files are not changed;
- the MCP server calls the API internally at `http://api:8000`;
- the AgenTack cloudflared container reaches it at `agentack-mcp:8080`;
- no host port is published.

`<mcp-hostname>` below is the public hostname you choose, for example a new subdomain of the
zone that already serves AgenTack. Don't commit the real one.

## 1. Get the code onto the server

```bash
git clone https://github.com/mrprogrammingx/agentack-mcp.git /opt/agentack-mcp
cd /opt/agentack-mcp
```

(While the repository is private, use a deploy key or copy a tarball, as for AgenTack.)

## 2. Configure

`/opt/agentack-mcp/.env` holds the accepted Host header (and, for OAuth sign-in, the
settings of step 6). Never put an AgenTack API key here.

```bash
printf 'MCP_ALLOWED_HOSTS=%s\n' '<mcp-hostname>' > .env
```

## 3. Build and start

AgenTack must be running first, because it creates `agentack_net`.

```bash
docker compose up -d --build --wait
docker compose ps
docker compose exec -T agentack-mcp python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/healthz').read())"
```

## 4. Route it through the tunnel

In the Cloudflare dashboard, open the AgenTack tunnel and add a **public hostname**
(newer dashboards call it a published application route):

| Hostname | Type | URL |
| --- | --- | --- |
| `<mcp-hostname>` | HTTP | `agentack-mcp:8080` |

No restart is needed: the tunnel is remotely managed.

## 5. Check from your own machine

```bash
curl -s https://<mcp-hostname>/healthz
```

That should print `ok`. Then connect a client with your own key (README, "Connecting to a
hosted server"), and ask it to publish a page.

## 6. OAuth sign-in (optional): claude.ai, ChatGPT, the Gemini app

Chat apps connect by URL and sign the user in with OAuth; they can't send a raw key. With
the settings below, this server is its own OAuth authorization server: the user types their
email, gets a magic link, confirms, and the app gets a token for the account's own
AgenTack key (a kept key, with the trial restrictions, one per email). Raw keys keep
working next to it. Without these settings nothing changes.

### a. AgenTack: the internal key endpoint

agentack-mcp gets each account's key from AgenTack's internal endpoint on
`http://api:8002` (agentack_net only, never published, never in the tunnel). Turn it on
as the AgenTack RUNBOOK says ("Internal key endpoint"): generate the shared secret once,

```bash
openssl rand -hex 32
```

and put it in `/opt/agentack/.env` as `AGENTACK_INTERNAL_SECRET`, then
`docker compose up -d --wait` there. Keep the value for step c.

The key request also carries an optional `client` field: the name of the app the person
signed in through (its registered `client_name`, such as "Claude"), for AgenTack's admin
stats. It is left out when the app has no name, and AgenTack's API accepts requests with
or without it.

### b. Resend: a verified sending domain

1. In Resend, **Domains** → **Add domain**: a domain (or subdomain) you control, for
   example `mail.<your zone>`.
2. Add the DNS records Resend shows (SPF/MX on a `send` subdomain and the DKIM TXT record)
   in Cloudflare DNS as **DNS only** (grey cloud), then **Verify** in Resend and wait for
   `Verified`.
3. **API keys** → **Create API key**, permission **Sending access**, limited to that domain.
   It is shown once: keep it for step c.

`MAIL_FROM` must use the verified domain, for example `AgenTack <noreply@mail.<your zone>>`.

### c. The settings

Generate the encryption key (it encrypts every account's AgenTack key in the database):

```bash
python3 -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
```

Keep a copy in your password manager: without it the stored keys can't be read, and every
user has to sign in again (which rotates their AgenTack key). Then add to
`/opt/agentack-mcp/.env` (`chmod 600 .env`):

```bash
MCP_PUBLIC_URL=https://<mcp-hostname>
MCP_ENCRYPTION_KEY=<the base64 key>
RESEND_API_KEY=<the Resend API key>
MAIL_FROM=AgenTack <noreply@<your verified domain>>
AGENTACK_INTERNAL_SECRET=<the same value as in /opt/agentack/.env>
MCP_CLIENT_IP_HEADER=CF-Connecting-IP
```

`MCP_PUBLIC_URL` is the issuer: exactly the public origin, https, no path, no trailing
slash. `MCP_CLIENT_IP_HEADER=CF-Connecting-IP` is safe only because the tunnel is the only
way in; the rate limits (3 links per email and 10 per IP per hour, 10 client registrations
per IP per hour) count by it.

### d. Restart and check

```bash
cd /opt/agentack-mcp && docker compose up -d --build --wait
docker compose logs agentack-mcp | grep -E 'OAuth sign-in'
awk -F= '$1 ~ /^(MCP_ENCRYPTION_KEY|RESEND_API_KEY|AGENTACK_INTERNAL_SECRET)$/ { print $1, length($2) }' .env
```

Expected: `OAuth sign-in is on: issuer https://<mcp-hostname>, mail via resend`, then each
secret's name with a non-zero length (never the value). A line `OAuth sign-in is off: …
not set` names what is missing. From your own machine:

```bash
curl -s https://<mcp-hostname>/.well-known/oauth-authorization-server
curl -s https://<mcp-hostname>/.well-known/oauth-protected-resource/mcp
curl -si -X POST https://<mcp-hostname>/mcp | grep -i www-authenticate
```

The first two print JSON with your hostname; the third shows
`www-authenticate: Bearer … resource_metadata="https://<mcp-hostname>/.well-known/oauth-protected-resource/mcp"`.
Then add the server in claude.ai or ChatGPT (README, "Connecting from chat apps") and sign in.
The last sign-in page says "You're signed in" with the key's limits, then continues to the
app. If the limits line is missing, the MCP server could not reach AgenTack's
`GET /v1/account` within 2 seconds (the log says `signed-in page without limits`); sign-in
still works.

The server has eight tools: `create_website`, `update_website`, `rename_website`,
`delete_website`, `list_websites`, `get_website`, `check_site_name` and `account_status`. To
check after a deploy, ask the assistant for its AgenTack account status: it should answer
with the key's kind, sites and updates used, and its limits. Then ask it to publish a page
and to rename it: it should answer with the `url` AgenTack returned, then the new one.

### Data and privacy

- The database is `/data/agentack-mcp.db` in the volume `agentack-mcp_mcp_data`. It
  holds registered clients and accounts' AgenTack keys encrypted (AES-GCM), codes and
  tokens as SHA-256 hashes, and accounts by an HMAC of the email: no address in the clear
  once a link is used. Back it up like the AgenTack volume; it is useless without
  `MCP_ENCRYPTION_KEY`.
- Logs never show keys, tokens, authorization codes, emails or secrets; uvicorn's access
  lines drop the query string (sign-in links carry their token there). The code reaches
  the browser only in the signed-in page's Continue link and refresh (`no-store`,
  `no-referrer`).
- Deletion request:

  ```bash
  docker compose exec -T agentack-mcp agentack-mcp delete-account 'someone@example.org'
  ```

  It deletes the account, its stored key and every token. The AgenTack key itself is
  deleted in AgenTack (`agentack list-kept`, then `agentack delete-key KEY_ID --yes`).
- Losing `MCP_ENCRYPTION_KEY` or the volume is not a leak: users sign in again, and
  AgenTack rotates their key (their sites move to the new key).

To turn OAuth off, empty `MCP_PUBLIC_URL` and run `docker compose up -d --wait`.

## OpenAI plugin review (optional)

OpenAI lists plugins for ChatGPT and Codex in one directory. Its reviewers need an account
they can open without an email link, and its portal checks who controls the host. Both are
off until set in `/opt/agentack-mcp/.env`.

1. **The demo account.** Use an address you control and nobody uses for real sites. Make a
   password with `openssl rand -hex 16` and set:

   ```bash
   MCP_REVIEWER_EMAIL=<the demo address>
   MCP_REVIEWER_PASSWORD=<the password>
   ```

   Run `docker compose up -d --wait`; the log says `Reviewer password sign-in is on`. The
   sign-in page then has a link, "App reviewer? Sign in with a password", which works for
   this one account only (10 attempts per IP per hour).
2. **Its limits.** Sign in once as the reviewer, which creates the account. Then, in the
   AgenTack folder, find its key id with `docker compose exec -T api agentack list-kept` and
   run `docker compose exec -T api agentack upgrade-key KEY_ID`. Publish two or three sample
   sites and leave room for more.
3. **The package.** `python3 scripts/build_openai_plugin.py` writes
   `dist/agentack-openai-plugin.zip`. Upload it at <https://platform.openai.com/plugins>.
4. **The domain check.** The portal shows a token. Set `MCP_OPENAI_CHALLENGE=<token>`, run
   `docker compose up -d --wait`, and check that
   `curl https://<mcp-hostname>/.well-known/openai-apps-challenge` prints exactly the token.
5. **Review details.** In the portal, enter the demo email and password, and say: "On the
   sign-in page, choose *App reviewer? Sign in with a password*." Never put them in the
   package or the repository. Add the video's URL.

Keep the account working after approval: later reviews use it too. To turn it off, empty both
settings and restart. Apps already signed in stay signed in until
`agentack-mcp delete-account` removes the account here.

## Local end-to-end test (OAuth, console mail)

Run AgenTack locally (its README "Quickstart") with `AGENTACK_INTERNAL_SECRET` set in
its `.env`, then here, with a local `.env`:

```bash
MCP_LOCAL_PORT=8080
MCP_ALLOWED_HOSTS=localhost:8080
MCP_PUBLIC_URL=http://localhost:8080
MCP_ENCRYPTION_KEY=<any base64 32-byte key>
MAIL_FROM=AgenTack <noreply@example.com>
MCP_MAIL_BACKEND=console
AGENTACK_INTERNAL_SECRET=<the same as AGENTACK_INTERNAL_SECRET in the AgenTack .env>
```

```bash
docker compose -f compose.yaml -f compose.local.yaml up -d --build --wait
npx @modelcontextprotocol/inspector
```

In the Inspector, connect to `http://localhost:8080/mcp` (Streamable HTTP) and use its
OAuth flow. The sign-in link is printed by `docker compose logs agentack-mcp`
(`[agentack-mcp console mail] …`). The console backend refuses to start unless
`MCP_PUBLIC_URL` is a localhost URL, so it can't run on a public server.

## Moving a deployment from before the rename (agentpages-mcp → agentack-mcp)

The Compose project, service, image and volume are now named `agentack-mcp`, and the
database file is `agentack-mcp.db`. An `.env` with the old `AGENTPAGES_*` names keeps
working. Move once, on the server:

```bash
cd /opt/agentpages-mcp
docker compose -p agentpages-mcp down        # stops the old project; its volume stays
git pull
docker compose up --no-start --build         # creates the new volume agentack-mcp_mcp_data
docker run --rm -v agentpages-mcp_mcp_data:/old:ro -v agentack-mcp_mcp_data:/new python:3.12-slim \
  sh -c 'for f in /old/agentpages-mcp.db*; do cp -p "$f" "/new/agentack-mcp.db${f#/old/agentpages-mcp.db}"; done; chown -R 10001:10001 /new'
docker compose up -d --wait
```

Then, in the tunnel, change every route's service URL from `agentpages-mcp:8080` to
`agentack-mcp:8080`. Signed-in users stay signed in. Keep the old volume
`agentpages-mcp_mcp_data` as a backup until the new one has been running for a while, then
`docker volume rm agentpages-mcp_mcp_data`. The folder can be renamed too (`mv
/opt/agentpages-mcp /opt/agentack-mcp` after `down`); the project name doesn't depend on it.

## Update

```bash
cd /opt/agentack-mcp && git pull && docker compose up -d --build --wait
```

## Remove

Delete the public hostname in the dashboard first, then:

```bash
cd /opt/agentack-mcp && docker compose down
```

## Notes

- Rate limits and upload limits are enforced by the AgenTack API per key. Cloudflare
  sits in front of both.
- `docker compose logs agentack-mcp` shows method, path (without the query string) and
  status per request. It never shows headers, keys, tokens or emails.
