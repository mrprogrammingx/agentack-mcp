"""Sign-in with an email magic link: the pages between /authorize and the client's redirect.

1. /authorize (the SDK, then oauth.py) stores the pending request and sends the browser to
   GET /auth/login: the client's name, what it will do, and an email field.
2. POST /auth/login: always the same "Check your email" page, whether or not the address
   has an account. The link is MCP_PUBLIC_URL/auth/verify?token=...: 32 random bytes,
   stored hashed, single use, 15 minutes, bound to the pending request and to this browser.
   At most 3 links per email and 10 per IP per hour.
3. GET /auth/verify only shows a confirm button, because mail scanners open links. POST
   /auth/verify uses up the link, finds the account's AgentPages key (stored encrypted, or
   fetched from AgentPages' internal endpoint and stored), issues the authorization code
   and redirects to the client.

The link only works in the browser that asked for it (an HttpOnly cookie set on the
sign-in page). Without that, anyone could start a sign-in from their own client with
someone else's address, and the owner's click on a genuine email would hand the attacker
a token.

Pages: server-rendered, no scripts, no third-party anything, strict CSP, a CSRF token on
every form, Cache-Control: no-store, Referrer-Policy: no-referrer.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.provider import construct_redirect_uri
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from agentpages_mcp.client import AccountKeyError, key_is_valid, request_account_key
from agentpages_mcp.crypto import random_token, sha256_hex
from agentpages_mcp.mail import Mailer, MailError
from agentpages_mcp.oauth import AgentPagesOAuthProvider

logger = logging.getLogger("agentpages_mcp.signin")

LINK_TTL = 15 * 60
LINKS_PER_EMAIL_PER_HOUR = 3
LINKS_PER_IP_PER_HOUR = 10
HOUR = 3600
COOKIE = "ap_signin"
MAX_FORM_BYTES = 8 * 1024
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")  # the same rule as AgentPages
MAX_EMAIL_LENGTH = 254

CSP = "default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'"
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}

STYLE = """\
:root { color-scheme: light dark; --fg: #111; --muted: #555; --bg: #fff; --card: #f6f6f4; --accent: #1f5eff; --err: #b00020; }
@media (prefers-color-scheme: dark) { :root { --fg: #eee; --muted: #aaa; --bg: #111; --card: #1c1c1c; --accent: #7aa2ff; --err: #ff8a8a; } }
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: var(--bg); color: var(--fg);
  font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { width: min(26rem, 100% - 2rem); background: var(--card); border-radius: 12px; padding: 1.75rem; }
h1 { font-size: 1.3rem; margin: 0 0 .75rem; }
p { margin: .5rem 0; }
.muted { color: var(--muted); font-size: .9rem; }
.error { color: var(--err); }
label { display: block; font-weight: 600; margin: 1rem 0 .35rem; }
input[type=email] { width: 100%; padding: .6rem .7rem; font: inherit; border: 1px solid var(--muted); border-radius: 8px;
  background: var(--bg); color: var(--fg); }
button { margin-top: 1rem; width: 100%; padding: .65rem; font: inherit; font-weight: 600; border: 0; border-radius: 8px;
  background: var(--accent); color: #fff; cursor: pointer; }
button:focus-visible, input:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
"""


def normalize_email(raw: str) -> str | None:
    email = raw.strip().lower()
    if len(email) > MAX_EMAIL_LENGTH or not EMAIL_RE.fullmatch(email):
        return None
    return email


def client_ip(request: Request, header: str) -> str:
    """The proxy's header when configured (CF-Connecting-IP behind the tunnel), else the TCP
    peer. An IPv6 /64 counts as one address."""
    raw = ""
    if header:
        raw = (request.headers.get(header) or "").split(",", 1)[0].strip()
    if not raw and request.client:
        raw = request.client.host
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return "unknown"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((address, 64), strict=False))
    return str(address)


def page(title: str, body: str, *, status: int = 200, form_action: str | None = None) -> Response:
    csp = CSP if form_action is None else CSP.replace("form-action 'self'", f"form-action 'self' {form_action}")
    document = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<meta name=\"robots\" content=\"noindex, nofollow\">"
        f"<title>{html.escape(title)} · AgentPages</title>"
        "<link rel=\"stylesheet\" href=\"/auth/style.css\"></head>"
        f"<body><main>{body}</main></body></html>"
    )
    return Response(
        document, status_code=status, media_type="text/html; charset=utf-8",
        headers={**PAGE_HEADERS, "Content-Security-Policy": csp},
    )


def _e(value: str) -> str:
    return html.escape(value, quote=True)


def notice(title: str, message: str, status: int) -> Response:
    return page(title, f"<h1>{_e(title)}</h1><p>{message}</p>", status=status)


START_AGAIN = "Go back to the app you were connecting and connect AgentPages again."


def expired_request() -> Response:
    return notice("This sign-in has expired", f"Sign-in requests last 15 minutes. {START_AGAIN}", 400)


def bad_link() -> Response:
    return notice(
        "This link doesn't work any more",
        f"Sign-in links work once and for 15 minutes. {START_AGAIN}",
        400,
    )


def other_browser() -> Response:
    return notice(
        "Open the link in the same browser",
        "For your safety, a sign-in link works only in the browser where you typed your email. "
        "Copy the link from the email into that browser, or start again there. " + START_AGAIN,
        400,
    )


def bad_form() -> Response:
    return notice(
        "This form has expired",
        "Reload the page and try again. If it keeps happening, allow cookies for this site. " + START_AGAIN,
        400,
    )


def too_many() -> Response:
    return notice("Too many sign-in emails", "Please wait an hour and try again.", 429)


class SignIn:
    def __init__(self, provider: AgentPagesOAuthProvider, mailer: Mailer, api_url: str) -> None:
        self.provider = provider
        self.store = provider.store
        self.crypto = provider.crypto
        self.config = provider.config
        self.mailer = mailer
        self.api_url = api_url.rstrip("/")
        self._email_locks: dict[str, asyncio.Lock] = {}

    def routes(self) -> list[Route]:
        return [
            Route("/auth/style.css", self.style, methods=["GET"]),
            Route("/auth/login", self.login_page, methods=["GET"]),
            Route("/auth/login", self.login_submit, methods=["POST"]),
            Route("/auth/verify", self.verify_page, methods=["GET"]),
            Route("/auth/verify", self.verify_submit, methods=["POST"]),
        ]

    # Helpers

    def _cookie(self, response: Response, value: str) -> Response:
        response.set_cookie(
            COOKIE, value, max_age=HOUR, path="/auth", httponly=True, samesite="lax", secure=self.config.secure_cookies
        )
        return response

    def _pending(self, handle: str) -> Any:
        row = self.store.one(
            "SELECT * FROM pending_auth WHERE handle_hash = ? AND used_at IS NULL AND expires_at > ?",
            sha256_hex(handle),
            self.provider.now(),
        )
        return row

    async def _client_label(self, client_id: str, redirect_uri: str) -> tuple[str, str]:
        client = await self.provider.get_client(client_id)
        name = (client.client_name if client else None) or "An app"
        return name.strip()[:100] or "An app", urlsplit(redirect_uri).hostname or ""

    async def _form(self, request: Request) -> Mapping[str, Any] | None:
        declared = request.headers.get("content-length", "")
        if not declared.isdigit() or int(declared) > MAX_FORM_BYTES:
            return None
        if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/x-www-form-urlencoded":
            return None
        return await request.form(max_files=0, max_fields=10)

    def _ip_hash(self, request: Request) -> str:
        return self.crypto.mac("ip", client_ip(request, self.config.client_ip_header))

    # Pages

    async def style(self, request: Request) -> Response:
        return PlainTextResponse(
            STYLE, media_type="text/css", headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"}
        )

    def _login_form(self, handle: str, browser: str, name: str, host: str, error: str = "", status: int = 200) -> Response:
        csrf = self.crypto.csrf_token("login", handle, browser)
        error_html = f"<p class=\"error\" role=\"alert\">{_e(error)}</p>" if error else ""
        body = (
            "<h1>Sign in to AgentPages</h1>"
            f"<p><strong>{_e(name)}</strong> will publish websites with your AgentPages account.</p>"
            f"<p class=\"muted\">You'll return to {_e(host)} afterwards.</p>"
            f"{error_html}"
            "<form method=\"post\" action=\"/auth/login\">"
            f"<input type=\"hidden\" name=\"request\" value=\"{_e(handle)}\">"
            f"<input type=\"hidden\" name=\"csrf\" value=\"{_e(csrf)}\">"
            "<label for=\"email\">Your email</label>"
            "<input id=\"email\" name=\"email\" type=\"email\" autocomplete=\"email\" required maxlength=\"254\" autofocus>"
            "<button type=\"submit\">Email me a sign-in link</button>"
            "</form>"
            "<p class=\"muted\">No password: we email you a link that works once, for 15 minutes. "
            "Your email is used only to sign you in.</p>"
        )
        return self._cookie(page("Sign in", body, status=status), browser)

    async def login_page(self, request: Request) -> Response:
        handle = request.query_params.get("request", "")
        row = self._pending(handle) if handle else None
        if row is None:
            return expired_request()
        browser = request.cookies.get(COOKIE) or random_token()
        name, host = await self._client_label(row["client_id"], json.loads(row["params_json"])["redirect_uri"])
        return self._login_form(handle, browser, name, host)

    async def login_submit(self, request: Request) -> Response:
        form = await self._form(request)
        if form is None:
            return bad_form()
        handle, email_raw, csrf = (str(form.get(k) or "") for k in ("request", "email", "csrf"))
        browser = request.cookies.get(COOKIE, "")
        if not browser or not self.crypto.check_csrf(csrf, "login", handle, browser):
            return bad_form()
        row = self._pending(handle)
        if row is None:
            return expired_request()
        now = self.provider.now()
        if not self.store.hit("login-ip", self._ip_hash(request), now, HOUR, LINKS_PER_IP_PER_HOUR):
            return too_many()
        email = normalize_email(email_raw)
        if email is None:
            name, host = await self._client_label(row["client_id"], json.loads(row["params_json"])["redirect_uri"])
            return self._login_form(handle, browser, name, host, "That doesn't look like an email address.", 422)
        email_hash = self.crypto.mac("email", email)
        if not self.store.hit("login-email", email_hash, now, HOUR, LINKS_PER_EMAIL_PER_HOUR):
            return too_many()
        token = random_token()
        token_hash = sha256_hex(token)
        with self.store.write() as conn:
            conn.execute(
                "INSERT INTO magic_links (token_hash, pending_hash, email_hash, email_enc, browser_hash, expires_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    token_hash, sha256_hex(handle), email_hash,
                    self.crypto.encrypt(email, f"magic-email:{token_hash}"), sha256_hex(browser), now + LINK_TTL,
                ),
            )
        try:
            await self.mailer.send_sign_in(email, f"{self.config.public_url}/auth/verify?token={token}", LINK_TTL // 60)
        except MailError as exc:
            logger.error("sign-in email not sent: %s", exc)
            return notice("We couldn't send the email", "Please try again in a few minutes.", 503)
        # The same page for every address: it never says whether an account exists.
        return page(
            "Check your email",
            "<h1>Check your email</h1>"
            "<p>We sent a sign-in link to the address you entered. Open it <strong>in this browser</strong>.</p>"
            "<p class=\"muted\">The link expires in 15 minutes and works once. No email? Check your spam folder, "
            "or go back and try again.</p>",
        )

    def _link(self, token: str) -> Any:
        return self.store.one(
            "SELECT * FROM magic_links WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
            sha256_hex(token),
            self.provider.now(),
        )

    async def verify_page(self, request: Request) -> Response:
        token = request.query_params.get("token", "")
        link = self._link(token) if token else None
        if link is None:
            return bad_link()
        browser = request.cookies.get(COOKIE, "")
        if not browser or sha256_hex(browser) != link["browser_hash"]:
            return other_browser()
        pending = self.store.one(
            "SELECT * FROM pending_auth WHERE handle_hash = ? AND used_at IS NULL AND expires_at > ?",
            link["pending_hash"], self.provider.now(),
        )
        if pending is None:
            return expired_request()
        redirect_uri = json.loads(pending["params_json"])["redirect_uri"]
        name, host = await self._client_label(pending["client_id"], redirect_uri)
        csrf = self.crypto.csrf_token("verify", link["token_hash"], browser)
        body = (
            f"<h1>Sign in to {_e(name)}?</h1>"
            f"<p><strong>{_e(name)}</strong> will publish websites with your AgentPages account.</p>"
            f"<p class=\"muted\">You'll return to {_e(host)}. If you didn't start this, close this page.</p>"
            "<form method=\"post\" action=\"/auth/verify\">"
            f"<input type=\"hidden\" name=\"token\" value=\"{_e(token)}\">"
            f"<input type=\"hidden\" name=\"csrf\" value=\"{_e(csrf)}\">"
            "<button type=\"submit\">Sign in</button>"
            "</form>"
        )
        # The POST answers with a redirect to the client. Browsers apply form-action to that
        # redirect too, so this one page also allows the client's own origin.
        parts = urlsplit(redirect_uri)
        return page("Confirm sign-in", body, form_action=f"{parts.scheme}://{parts.netloc}")

    async def verify_submit(self, request: Request) -> Response:
        form = await self._form(request)
        if form is None:
            return bad_form()
        token, csrf = str(form.get("token") or ""), str(form.get("csrf") or "")
        browser = request.cookies.get(COOKIE, "")
        token_hash = sha256_hex(token)
        if not browser or not self.crypto.check_csrf(csrf, "verify", token_hash, browser):
            return bad_form()
        now = self.provider.now()
        with self.store.write() as conn:
            claimed = conn.execute(
                "UPDATE magic_links SET used_at = ? WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?"
                " AND browser_hash = ?",
                (now, token_hash, now, sha256_hex(browser)),
            ).rowcount
            link = conn.execute("SELECT * FROM magic_links WHERE token_hash = ?", (token_hash,)).fetchone()
            if claimed != 1 or link is None:
                return bad_link()
            # The address is needed once more (for AgentPages); then it is gone from this row.
            email = self.crypto.decrypt(link["email_enc"], f"magic-email:{token_hash}")
            conn.execute("UPDATE magic_links SET email_enc = '' WHERE token_hash = ?", (token_hash,))
            pending = conn.execute(
                "SELECT * FROM pending_auth WHERE handle_hash = ? AND used_at IS NULL AND expires_at > ?",
                (link["pending_hash"], now),
            ).fetchone()
            if pending is None:
                return expired_request()
            conn.execute("UPDATE pending_auth SET used_at = ? WHERE handle_hash = ?", (now, link["pending_hash"]))
        try:
            account_id = await self._account(email, link["email_hash"])
        except AccountKeyError as exc:
            logger.error("sign-in could not get the account key: %s", exc.code)
            if exc.code == "key_revoked":
                return notice("This account is disabled", "Its key was revoked. Contact the AgentPages operator.", 403)
            return notice("Sign-in couldn't be finished", f"AgentPages didn't answer. {START_AGAIN}", 502)
        params = json.loads(pending["params_json"])
        code = self.provider.issue_code(pending["client_id"], account_id, params)
        logger.info("sign-in completed")
        target = construct_redirect_uri(params["redirect_uri"], code=code, state=params["state"])
        return RedirectResponse(target, status_code=303, headers=PAGE_HEADERS)

    async def _account(self, email: str, email_hash: str) -> int:
        """The account's id, with a usable AgentPages key stored. A stored key is reused; a
        new one (or a stored one AgentPages no longer accepts) comes from the internal
        endpoint, which rotates any key the email had."""
        lock = self._email_locks.setdefault(email_hash, asyncio.Lock())
        async with lock:
            now = self.provider.now()
            row = self.store.one("SELECT id FROM accounts WHERE email_hash = ?", email_hash)
            if row is not None:
                key = self.provider.agentpages_key(row["id"])
                if key is not None and await key_is_valid(self.api_url, key) is not False:
                    with self.store.write() as conn:
                        conn.execute("UPDATE accounts SET last_login_at = ? WHERE id = ?", (now, row["id"]))
                    return int(row["id"])
            key = await request_account_key(self.config.internal_url, self.config.internal_secret, email)
            key_enc = self.crypto.encrypt(key, f"account-key:{email_hash}")
            with self.store.write() as conn:
                conn.execute(
                    "INSERT INTO accounts (email_hash, key_enc, created_at, last_login_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(email_hash) DO UPDATE SET key_enc = excluded.key_enc, last_login_at = excluded.last_login_at",
                    (email_hash, key_enc, now, now),
                )
                account_id = conn.execute("SELECT id FROM accounts WHERE email_hash = ?", (email_hash,)).fetchone()["id"]
            logger.info("account %d has a new AgentPages key", account_id)
            return int(account_id)
