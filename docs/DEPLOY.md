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

`/opt/agentpages-mcp/.env` holds only the accepted Host header. Never put an API key here.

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
- `docker compose logs agentpages-mcp` shows method, path and status per request. It never
  shows headers or keys.
