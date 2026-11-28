# Deploying hosted agentpages-mcp next to AgentPages

This runs `agentpages-mcp --http` as its own Compose project on the AgentPages host. It joins
AgentPages' Docker network (`agentpages_net`) as an external network, so:

- the AgentPages repository and its compose files are not changed;
- the MCP server calls the API internally at `http://api:8000`;
- the AgentPages cloudflared container reaches it at `agentpages-mcp:8080`;
- no host port is published.

`<mcp-hostname>` below is the public hostname you choose, for example a new subdomain of the
zone that already serves AgentPages. Don't commit the real one.

## 1. Get the code onto the server

```bash
git clone https://github.com/mrprogrammingx/agentpages-mcp.git /opt/agentpages-mcp
cd /opt/agentpages-mcp
```

(While the repository is private, use a deploy key or copy a tarball, as for AgentPages.)

## 2. Configure

`/opt/agentpages-mcp/.env` holds the accepted Host header (and, for OAuth sign-in, the
settings of step 6). Never put an AgentPages API key here.

```bash
printf 'MCP_ALLOWED_HOSTS=%s\n' '<mcp-hostname>' > .env
```

## 3. Build and start

AgentPages must be running first, because it creates `agentpages_net`.

```bash
docker compose up -d --build --wait
docker compose ps
docker compose exec -T agentpages-mcp python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/healthz').read())"
```

## 4. Route it through the tunnel

In the Cloudflare dashboard, open the AgentPages tunnel and add a **public hostname**
(newer dashboards call it a published application route):

| Hostname | Type | URL |
| --- | --- | --- |
| `<mcp-hostname>` | HTTP | `agentpages-mcp:8080` |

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
AgentPages key (a kept key, with the trial restrictions, one per email). Raw keys keep
working next to it. Without these settings nothing changes.

### a. AgentPages: the internal key endpoint

agentpages-mcp gets each account's key from AgentPages' internal endpoint on
`http://api:8002` (agentpages_net only, never published, never in the tunnel). Turn it on
as the AgentPages RUNBOOK says ("Internal key endpoint"): generate the shared secret once,

```bash
openssl rand -hex 32
```

and put it in `/opt/agentpages/.env` as `AGENTPAGES_INTERNAL_SECRET`, then
`docker compose up -d --wait` there. Keep the value for step c.

### b. Resend: a verified sending domain

1. In Resend, **Domains** → **Add domain**: a domain (or subdomain) you control, for
   example `mail.<your zone>`.
2. Add the DNS records Resend shows (SPF/MX on a `send` subdomain and the DKIM TXT record)
   in Cloudflare DNS as **DNS only** (grey cloud), then **Verify** in Resend and wait for
   `Verified`.
3. **API keys** → **Create API key**, permission **Sending access**, limited to that domain.
   It is shown once: keep it for step c.

`MAIL_FROM` must use the verified domain, for example `AgentPages <noreply@mail.<your zone>>`.

### c. The settings

Generate the encryption key (it encrypts every account's AgentPages key in the database):

```bash
python3 -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"
```

Keep a copy in your password manager: without it the stored keys can't be read, and every
user has to sign in again (which rotates their AgentPages key). Then add to
`/opt/agentpages-mcp/.env` (`chmod 600 .env`):

```bash
MCP_PUBLIC_URL=https://<mcp-hostname>
MCP_ENCRYPTION_KEY=<the base64 key>
RESEND_API_KEY=<the Resend API key>
MAIL_FROM=AgentPages <noreply@<your verified domain>>
AGENTPAGES_INTERNAL_SECRET=<the same value as in /opt/agentpages/.env>
MCP_CLIENT_IP_HEADER=CF-Connecting-IP
```

`MCP_PUBLIC_URL` is the issuer: exactly the public origin, https, no path, no trailing
slash. `MCP_CLIENT_IP_HEADER=CF-Connecting-IP` is safe only because the tunnel is the only
way in; the rate limits (3 links per email and 10 per IP per hour, 10 client registrations
per IP per hour) count by it.

### d. Restart and check

```bash
cd /opt/agentpages-mcp && docker compose up -d --build --wait
docker compose logs agentpages-mcp | grep -E 'OAuth sign-in'
awk -F= '$1 ~ /^(MCP_ENCRYPTION_KEY|RESEND_API_KEY|AGENTPAGES_INTERNAL_SECRET)$/ { print $1, length($2) }' .env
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

### Data and privacy

- The database is `/data/agentpages-mcp.db` in the volume `agentpages-mcp_mcp_data`. It
  holds registered clients and accounts' AgentPages keys encrypted (AES-GCM), codes and
  tokens as SHA-256 hashes, and accounts by an HMAC of the email: no address in the clear
  once a link is used. Back it up like the AgentPages volume; it is useless without
  `MCP_ENCRYPTION_KEY`.
- Logs never show keys, tokens, emails or secrets; uvicorn's access lines drop the query
  string (sign-in links carry their token there).
- Deletion request:

  ```bash
  docker compose exec -T agentpages-mcp agentpages-mcp delete-account 'someone@example.org'
  ```

  It deletes the account, its stored key and every token. The AgentPages key itself is
  deleted in AgentPages (`agentpages list-kept`, then `agentpages delete-key KEY_ID --yes`).
- Losing `MCP_ENCRYPTION_KEY` or the volume is not a leak: users sign in again, and
  AgentPages rotates their key (their sites move to the new key).

To turn OAuth off, empty `MCP_PUBLIC_URL` and run `docker compose up -d --wait`.

## Local end-to-end test (OAuth, console mail)

Run AgentPages locally (its README "Quickstart") with `AGENTPAGES_INTERNAL_SECRET` set in
its `.env`, then here, with a local `.env`:

```bash
MCP_LOCAL_PORT=8080
MCP_ALLOWED_HOSTS=localhost:8080
MCP_PUBLIC_URL=http://localhost:8080
MCP_ENCRYPTION_KEY=<any base64 32-byte key>
MAIL_FROM=AgentPages <noreply@example.com>
MCP_MAIL_BACKEND=console
AGENTPAGES_INTERNAL_SECRET=<the same as AgentPages>
```

```bash
docker compose -f compose.yaml -f compose.local.yaml up -d --build --wait
npx @modelcontextprotocol/inspector
```

In the Inspector, connect to `http://localhost:8080/mcp` (Streamable HTTP) and use its
OAuth flow. The sign-in link is printed by `docker compose logs agentpages-mcp`
(`[agentpages-mcp console mail] …`). The console backend refuses to start unless
`MCP_PUBLIC_URL` is a localhost URL, so it can't run on a public server.

## Update

```bash
cd /opt/agentpages-mcp && git pull && docker compose up -d --build --wait
```

## Remove

Delete the public hostname in the dashboard first, then:

```bash
cd /opt/agentpages-mcp && docker compose down
```

## Notes

- Rate limits and upload limits are enforced by the AgentPages API per key. Cloudflare
  sits in front of both.
- `docker compose logs agentpages-mcp` shows method, path (without the query string) and
  status per request. It never shows headers, keys, tokens or emails.
