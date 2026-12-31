"""Sign-in with an email magic link: the pages between /authorize and the client's redirect.

1. /authorize (the SDK, then oauth.py) stores the pending request and sends the browser to
   GET /auth/login: the client's name, what it will do, and an email field.
2. POST /auth/login: always the same "Check your email" page, whether or not the address
   has an account. The link is MCP_PUBLIC_URL/auth/verify?token=...: 32 random bytes,
   stored hashed, single use, 15 minutes, bound to the pending request and to this browser.
   At most 3 links per email and 10 per IP per hour.
3. GET /auth/verify only shows a confirm button, because mail scanners open links. POST
   /auth/verify uses up the link, finds the account's AgenTack key (stored encrypted, or
   fetched from AgenTack's internal endpoint and stored), issues the authorization code
   and shows "You're signed in": the key's limits (from GET /v1/account, left out if that
   is slow or fails), a Continue link to the client with the code, and a meta refresh to
   the same URL after 3 seconds. The link works on its own, for custom-scheme and
   localhost callbacks a refresh may not follow.

Finishing in the tab where sign-in started. Clients such as MCP Inspector keep `state` and the
PKCE verifier per tab, so the code has to reach the tab that started, not the one that
opened the email link:

4. POST /auth/login also creates a pending sign-in (random id, stored hashed, bound to the
   link) and sets the ap_pending cookie. The "Check your email" page loads /auth/login.js,
   which polls GET /auth/login/status right away, then every 2 seconds for 15 minutes, and
   at once whenever the tab becomes visible or gets focus (background tabs throttle timers
   to about once a minute, so the switch back is what finishes the sign-in). The status
   is {"status": "pending" | "confirmed" | "expired"} and only readable with the cookie
   (404 otherwise).
5. POST /auth/verify marks the pending sign-in confirmed. If the first tab has polled at
   least once since this email was sent (and the sign-in hasn't expired), the link tab says
   "Go back to the tab where you started" and the first tab goes to GET /auth/login/finish,
   which issues the code and redirects to the client. If it never polled (the link was
   opened in the same tab, or scripts don't run there), the link tab finishes as before.
   If the first tab hasn't taken the code 20 seconds after confirmation, the link tab's
   refresh shows a "Continue here" button (POST /auth/login/continue).
6. The same tab: the "Check your email" page polls on load, so "has polled" can't tell a
   link opened in that very tab. login.js keeps a tab marker in sessionStorage (it survives
   navigation within a tab; a new tab starts empty). The marker is an HMAC of the pending
   sign-in, never the cookie's id. The link page's /auth/verify.js adds same_tab=1 to the
   Sign in form when it finds this sign-in's marker, and removes the marker on submit; the
   server then finishes in this tab at once (still one code). Without JavaScript the link
   page works as before. Exactly one tab gets the code: a
   single UPDATE ... WHERE claimed_at IS NULL, as for the one-use link.

The link only works in the browser that asked for it (an HttpOnly cookie set on the
sign-in page). Without that, anyone could start a sign-in from their own client with
someone else's address, and the owner's click on a genuine email would hand the attacker
a token.

App-directory reviewers can't open a magic link. With MCP_REVIEWER_EMAIL and
MCP_REVIEWER_PASSWORD set, the sign-in page links to GET /auth/review, and POST /auth/review
signs in to that one account with its password. No other account has a password, a wrong
email and a wrong password get the same answer, and attempts are limited per IP. Without the
settings both routes answer 404.

Pages: server-rendered, no inline scripts (the one script is served from /auth/login.js
and allowed by script-src 'self' only on the "Check your email" page), no third-party
anything, strict CSP, a CSRF token on
every form, Cache-Control: no-store, Referrer-Policy: no-referrer.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import ipaddress
import json
import logging
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from mcp.server.auth.provider import construct_redirect_uri
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from agentack_mcp.client import (
    AccountKeyError,
    AgenTackClient,
    AgenTackError,
    account_limits_line,
    key_is_valid,
    request_account_key,
)
from agentack_mcp.crypto import random_token, sha256_hex
from agentack_mcp.mail import Mailer, MailError
from agentack_mcp.oauth import AgenTackOAuthProvider

logger = logging.getLogger("agentack_mcp.signin")

LINK_TTL = 15 * 60
LINKS_PER_EMAIL_PER_HOUR = 3
LINKS_PER_IP_PER_HOUR = 10
REVIEWS_PER_IP_PER_HOUR = 10
HOUR = 3600
COOKIE = "ap_signin"
PENDING_COOKIE = "ap_pending"
HANDOFF_WAIT = 20  # seconds after confirmation before the link tab may offer Continue here
MAX_FORM_BYTES = 8 * 1024
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")  # the same rule as AgenTack
MAX_EMAIL_LENGTH = 254
ACCOUNT_TIMEOUT = 2.0  # the limits line on the signed-in page; never worth stalling sign-in
CONTINUE_AFTER = 3  # seconds before the signed-in page's meta refresh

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
a.button { display: block; margin-top: 1rem; padding: .65rem; text-align: center; font-weight: 600; border-radius: 8px;
  background: var(--accent); color: #fff; text-decoration: none; }
a.button:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
label { display: block; font-weight: 600; margin: 1rem 0 .35rem; }
input[type=email], input[type=password] { width: 100%; padding: .6rem .7rem; font: inherit; border: 1px solid var(--muted); border-radius: 8px;
  background: var(--bg); color: var(--fg); }
button { margin-top: 1rem; width: 100%; padding: .65rem; font: inherit; font-weight: 600; border: 0; border-radius: 8px;
  background: var(--accent); color: #fff; cursor: pointer; }
button:focus-visible, input:focus-visible { outline: 3px solid var(--accent); outline-offset: 2px; }
"""

# The "Check your email" page's poller. Served from /auth/login.js (script-src 'self').
SCRIPT = """\
(function () {
  "use strict";
  var me = document.currentScript;
  var finish = me ? me.getAttribute("data-finish") : "";
  var tab = me ? me.getAttribute("data-tab") : "";
  try { if (tab) { window.sessionStorage.setItem("agentack-signin-tab", tab); } } catch (e) { /* storage off */ }
  var EVERY = 2000, FOR = 15 * 60 * 1000;
  var EXPIRED = "This sign-in has expired. Go back to the app you were connecting and connect AgenTack again.";
  var started = Date.now(), timer = null, busy = false, done = false;
  function say(text) {
    var el = document.getElementById("signin-status");
    if (el) { el.textContent = text; }
  }
  function stop(text) {
    done = true;
    if (timer) { clearTimeout(timer); timer = null; }
    if (text) { say(text); }
  }
  // Background tabs throttle this timer (to about once a minute); polling never stops for that.
  // After 15 minutes the timer stops, but switching back still asks once: a sign-in
  // confirmed near the end can still finish.
  function later() {
    if (!done && !timer && Date.now() - started < FOR) { timer = setTimeout(poll, EVERY); }
  }
  function poll() {
    if (timer) { clearTimeout(timer); timer = null; }
    if (done || busy) { return; }
    busy = true;
    fetch("/auth/login/status", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.status === 404 ? { status: "expired" } : r.ok ? r.json() : { status: "pending" }; })
      .then(function (body) {
        busy = false;
        if (body.status === "confirmed") {
          stop("Signed in. Continuing…");
          window.location.replace("/auth/login/finish?csrf=" + encodeURIComponent(finish));
        } else if (body.status === "expired") {
          stop(EXPIRED);
        } else {
          later();
        }
      }, function () { busy = false; later(); });
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden) { poll(); } });
  window.addEventListener("focus", poll);
  poll();
})();
"""

# The link page: marks the form as the same tab when this tab started the sign-in.
VERIFY_SCRIPT = """\
(function () {
  "use strict";
  var me = document.currentScript;
  var tab = me ? me.getAttribute("data-tab") : "";
  var form = document.getElementById("signin-form");
  var KEY = "agentack-signin-tab";
  var stored = null;
  try { stored = window.sessionStorage.getItem(KEY); } catch (e) { return; }
  if (!form || !tab || stored !== tab) { return; }
  var input = document.createElement("input");
  input.type = "hidden";
  input.name = "same_tab";
  input.value = "1";
  form.appendChild(input);
  form.addEventListener("submit", function () {
    try { window.sessionStorage.removeItem(KEY); } catch (e) { /* storage off */ }
  });
})();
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


def page(
    title: str, body: str, *, status: int = 200, form_action: str | None = None, refresh: str | None = None,
    script: bool = False,
) -> Response:
    csp = CSP if form_action is None else CSP.replace("form-action 'self'", f"form-action 'self' {form_action}")
    if script:
        csp = csp.replace("default-src 'none';", "default-src 'none'; script-src 'self'; connect-src 'self';")
    refresh_tag = f"<meta http-equiv=\"refresh\" content=\"{_e(refresh)}\">" if refresh else ""
    document = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<meta name=\"robots\" content=\"noindex, nofollow\">"
        f"{refresh_tag}"
        f"<title>{html.escape(title)} · AgenTack</title>"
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


START_AGAIN = "Go back to the app you were connecting and connect AgenTack again."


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


def too_many_attempts() -> Response:
    return notice("Too many attempts", "Please wait an hour and try again.", 429)


SIGNED_IN_ELSEWHERE = "You're signed in. Go back to the tab where you started; you can close this one."


def go_back(refresh_after: int) -> Response:
    """The link tab while the first tab finishes. The refresh comes back to /auth/login/continue,
    which shows a Continue button if the first tab never picked the sign-in up."""
    body = f"<h1>You're signed in</h1><p>{_e(SIGNED_IN_ELSEWHERE)}</p>"
    return page("Signed in", body, refresh=f"{max(refresh_after, 1)};url=/auth/login/continue")


def signed_in(client_name: str, target: str, limits: str | None) -> Response:
    """The end of sign-in. `target` carries the authorization code: it appears only in the
    Continue link and the refresh, the page is no-store and no-referrer, and nothing logs it."""
    limits_html = f"<p>{_e(limits)}</p>" if limits else ""
    body = (
        "<h1>You're signed in</h1>"
        f"{limits_html}"
        f"<a class=\"button\" href=\"{_e(target)}\">Continue to {_e(client_name)}</a>"
        f"<p class=\"muted\">Continuing automatically in {CONTINUE_AFTER} seconds.</p>"
    )
    return page("Signed in", body, refresh=f"{CONTINUE_AFTER};url={target}")


class SignIn:
    def __init__(self, provider: AgenTackOAuthProvider, mailer: Mailer, api_url: str) -> None:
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
            Route("/auth/login.js", self.script, methods=["GET"]),
            Route("/auth/verify.js", self.verify_script, methods=["GET"]),
            Route("/auth/login/status", self.status, methods=["GET"]),
            Route("/auth/login/finish", self.finish, methods=["GET"]),
            Route("/auth/login/continue", self.continue_page, methods=["GET"]),
            Route("/auth/login/continue", self.continue_submit, methods=["POST"]),
            Route("/auth/review", self.review_page, methods=["GET"]),
            Route("/auth/review", self.review_submit, methods=["POST"]),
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

    async def _client_name(self, client_id: str) -> str | None:
        """The app's registered client_name (untrusted text), or None."""
        client = await self.provider.get_client(client_id)
        return client.client_name if client else None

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

    async def script(self, request: Request) -> Response:
        return PlainTextResponse(
            SCRIPT, media_type="text/javascript",
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    async def verify_script(self, request: Request) -> Response:
        return PlainTextResponse(
            VERIFY_SCRIPT, media_type="text/javascript",
            headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    def _tab_marker(self, attempt_hash: str) -> str:
        """What sessionStorage holds: names the pending sign-in without being its cookie id."""
        return self.crypto.mac("tab", attempt_hash)

    async def style(self, request: Request) -> Response:
        return PlainTextResponse(
            STYLE, media_type="text/css", headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"}
        )

    def _login_form(self, handle: str, browser: str, name: str, host: str, error: str = "", status: int = 200) -> Response:
        csrf = self.crypto.csrf_token("login", handle, browser)
        error_html = f"<p class=\"error\" role=\"alert\">{_e(error)}</p>" if error else ""
        body = (
            "<h1>Sign in to AgenTack</h1>"
            f"<p><strong>{_e(name)}</strong> will publish websites with your AgenTack account.</p>"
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
        if self.config.reviewer_email:
            body += (
                f"<p class=\"muted\"><a href=\"/auth/review?request={_e(quote(handle, safe=''))}\">"
                "App reviewer? Sign in with a password</a></p>"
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
        attempt = random_token()
        with self.store.write() as conn:
            # The newest link replaces older ones for this sign-in in this browser.
            conn.execute(
                "UPDATE magic_links SET used_at = ? WHERE pending_hash = ? AND browser_hash = ? AND used_at IS NULL",
                (now, sha256_hex(handle), sha256_hex(browser)),
            )
            conn.execute(
                "INSERT INTO login_attempts (attempt_hash, token_hash, pending_hash, browser_hash, expires_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (sha256_hex(attempt), token_hash, sha256_hex(handle), sha256_hex(browser), now + LINK_TTL),
            )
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
        finish = self.crypto.csrf_token("finish", sha256_hex(attempt), browser)
        response = page(
            "Check your email",
            "<h1>Check your email</h1>"
            "<p>We sent a sign-in link to the address you entered. Open it <strong>in this browser</strong>.</p>"
            "<p><strong>Keep this tab open.</strong> It continues by itself after you click the link.</p>"
            "<p>Don't request another email; the newest link replaces older ones.</p>"
            "<p id=\"signin-status\" class=\"muted\" role=\"status\" aria-live=\"polite\">"
            "The link expires in 15 minutes and works once. No email? Check your spam folder.</p>"
            f"<script src=\"/auth/login.js\" data-finish=\"{_e(finish)}\""
            f" data-tab=\"{_e(self._tab_marker(sha256_hex(attempt)))}\"></script>",
            script=True,
        )
        response.set_cookie(
            PENDING_COOKIE, attempt, max_age=2 * LINK_TTL, path="/auth", httponly=True, samesite="lax",
            secure=self.config.secure_cookies,
        )
        return response

    # The reviewer account (MCP_REVIEWER_EMAIL, MCP_REVIEWER_PASSWORD)

    def _review_form(self, handle: str, browser: str, name: str, host: str, error: str = "", status: int = 200) -> Response:
        csrf = self.crypto.csrf_token("review", handle, browser)
        error_html = f"<p class=\"error\" role=\"alert\">{_e(error)}</p>" if error else ""
        body = (
            "<h1>Reviewer sign-in</h1>"
            f"<p><strong>{_e(name)}</strong> will publish websites with the AgenTack demo account.</p>"
            f"<p class=\"muted\">You'll return to {_e(host)} afterwards.</p>"
            f"{error_html}"
            "<form method=\"post\" action=\"/auth/review\">"
            f"<input type=\"hidden\" name=\"request\" value=\"{_e(handle)}\">"
            f"<input type=\"hidden\" name=\"csrf\" value=\"{_e(csrf)}\">"
            "<label for=\"email\">Email</label>"
            "<input id=\"email\" name=\"email\" type=\"email\" autocomplete=\"username\" required maxlength=\"254\" autofocus>"
            "<label for=\"password\">Password</label>"
            "<input id=\"password\" name=\"password\" type=\"password\" autocomplete=\"current-password\" required>"
            "<button type=\"submit\">Sign in</button>"
            "</form>"
            "<p class=\"muted\">Only for app reviewers with the demo account's password. "
            f"<a href=\"/auth/login?request={_e(quote(handle, safe=''))}\">Sign in with an email link instead</a></p>"
        )
        return self._cookie(page("Reviewer sign-in", body, status=status), browser)

    async def review_page(self, request: Request) -> Response:
        if not self.config.reviewer_email:
            return notice("Page not found", START_AGAIN, 404)
        handle = request.query_params.get("request", "")
        row = self._pending(handle) if handle else None
        if row is None:
            return expired_request()
        browser = request.cookies.get(COOKIE) or random_token()
        name, host = await self._client_label(row["client_id"], json.loads(row["params_json"])["redirect_uri"])
        return self._review_form(handle, browser, name, host)

    def _is_reviewer(self, email_raw: str, password: str) -> bool:
        """Both values are always compared, as fixed-length HMACs, so timing tells nothing."""
        expected = (self.config.reviewer_email, self.config.reviewer_password)
        if not all(expected):
            return False
        email_ok = hmac.compare_digest(
            self.crypto.mac("email", email_raw.strip().lower()), self.crypto.mac("email", expected[0])
        )
        password_ok = hmac.compare_digest(
            self.crypto.mac("reviewer-password", password.strip()), self.crypto.mac("reviewer-password", expected[1])
        )
        return email_ok and password_ok

    async def review_submit(self, request: Request) -> Response:
        if not self.config.reviewer_email:
            return notice("Page not found", START_AGAIN, 404)
        form = await self._form(request)
        if form is None:
            return bad_form()
        handle, email_raw, password, csrf = (str(form.get(k) or "") for k in ("request", "email", "password", "csrf"))
        browser = request.cookies.get(COOKIE, "")
        if not browser or not self.crypto.check_csrf(csrf, "review", handle, browser):
            return bad_form()
        row = self._pending(handle)
        if row is None:
            return expired_request()
        now = self.provider.now()
        if not self.store.hit("review-ip", self._ip_hash(request), now, HOUR, REVIEWS_PER_IP_PER_HOUR):
            return too_many_attempts()
        params = json.loads(row["params_json"])
        if not self._is_reviewer(email_raw, password):
            logger.warning("reviewer sign-in refused")
            name, host = await self._client_label(row["client_id"], params["redirect_uri"])
            return self._review_form(handle, browser, name, host, "That email and password don't match.", 401)
        with self.store.write() as conn:
            claimed = conn.execute(
                "UPDATE pending_auth SET used_at = ? WHERE handle_hash = ? AND used_at IS NULL AND expires_at > ?",
                (now, row["handle_hash"], now),
            ).rowcount
        if claimed != 1:
            return expired_request()
        email = self.config.reviewer_email
        account = await self._account_or_notice(
            email, self.crypto.mac("email", email), await self._client_name(row["client_id"])
        )
        if isinstance(account, Response):
            return account
        return await self._signed_in_here(row["client_id"], account, params)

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
        attempt = self.store.one("SELECT attempt_hash FROM login_attempts WHERE token_hash = ?", link["token_hash"])
        tab_script = (
            f"<script src=\"/auth/verify.js\" data-tab=\"{_e(self._tab_marker(attempt['attempt_hash']))}\"></script>"
            if attempt is not None else ""
        )
        body = (
            f"<h1>Sign in to {_e(name)}?</h1>"
            f"<p><strong>{_e(name)}</strong> will publish websites with your AgenTack account.</p>"
            f"<p class=\"muted\">You'll return to {_e(host)}. If you didn't start this, close this page.</p>"
            "<form id=\"signin-form\" method=\"post\" action=\"/auth/verify\">"
            f"<input type=\"hidden\" name=\"token\" value=\"{_e(token)}\">"
            f"<input type=\"hidden\" name=\"csrf\" value=\"{_e(csrf)}\">"
            "<button type=\"submit\">Sign in</button>"
            "</form>"
            f"{tab_script}"
        )
        # The POST answers with a redirect to the client. Browsers apply form-action to that
        # redirect too, so this one page also allows the client's own origin.
        parts = urlsplit(redirect_uri)
        return page("Confirm sign-in", body, form_action=f"{parts.scheme}://{parts.netloc}", script=bool(tab_script))

    async def verify_submit(self, request: Request) -> Response:
        form = await self._form(request)
        if form is None:
            return bad_form()
        token, csrf = str(form.get("token") or ""), str(form.get("csrf") or "")
        same_tab = str(form.get("same_tab") or "") == "1"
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
            # The address is needed once more (for AgenTack); then it is gone from this row.
            email = self.crypto.decrypt(link["email_enc"], f"magic-email:{token_hash}")
            conn.execute("UPDATE magic_links SET email_enc = '' WHERE token_hash = ?", (token_hash,))
            pending = conn.execute(
                "SELECT * FROM pending_auth WHERE handle_hash = ? AND used_at IS NULL AND expires_at > ?",
                (link["pending_hash"], now),
            ).fetchone()
            if pending is None:
                return expired_request()
            conn.execute("UPDATE pending_auth SET used_at = ? WHERE handle_hash = ?", (now, link["pending_hash"]))
        account_id = await self._account_or_notice(
            email, link["email_hash"], await self._client_name(pending["client_id"])
        )
        if isinstance(account_id, Response):
            return account_id
        now = self.provider.now()
        with self.store.write() as conn:
            conn.execute(
                "UPDATE login_attempts SET confirmed_at = ?, account_id = ? WHERE token_hash = ? AND confirmed_at IS NULL",
                (now, account_id, token_hash),
            )
            attempt = conn.execute("SELECT * FROM login_attempts WHERE token_hash = ?", (token_hash,)).fetchone()
        if (
            not same_tab and attempt is not None and attempt["last_poll_at"] is not None and now < attempt["expires_at"]
        ):
            # The first tab has polled since this email was sent: it takes the code. Its timers
            # may be throttled in the background, so how long ago doesn't matter. This tab
            # waits, then may continue.
            return go_back(HANDOFF_WAIT)
        # Same tab, or nothing polled: finish here, if the code is still to be had.
        if attempt is not None and not self._claim(attempt["attempt_hash"]):
            return notice("You're signed in", _e(SIGNED_IN_ELSEWHERE), 200)
        return await self._signed_in_here(pending["client_id"], account_id, json.loads(pending["params_json"]))

    async def _signed_in_here(self, client_id: str, account_id: int, params: dict[str, Any]) -> Response:
        code = self.provider.issue_code(client_id, account_id, params)
        logger.info("sign-in completed")
        # The same target the 303 used to send: the redirect URI checked at /authorize.
        target = construct_redirect_uri(params["redirect_uri"], code=code, state=params["state"])
        name, _ = await self._client_label(client_id, params["redirect_uri"])
        return signed_in(name, target, await self._limits_line(account_id, await self._client_name(client_id)))

    # The pending sign-in (the tab that started, and the link tab's fallback)

    def _attempt(self, request: Request) -> Any:
        """The pending sign-in this browser's ap_pending cookie names, or None."""
        attempt = request.cookies.get(PENDING_COOKIE, "")
        browser = request.cookies.get(COOKIE, "")
        if not attempt or not browser:
            return None
        row = self.store.one("SELECT * FROM login_attempts WHERE attempt_hash = ?", sha256_hex(attempt))
        if row is None or row["browser_hash"] != sha256_hex(browser):
            return None
        return row

    def _confirmed(self, row: Any, now: int) -> bool:
        return row["confirmed_at"] is not None and now < row["confirmed_at"] + LINK_TTL

    def _claim(self, attempt_hash: str) -> bool:
        """Take the right to the code. Exactly one caller ever gets True, as for the one-use link."""
        now = self.provider.now()
        with self.store.write() as conn:
            return conn.execute(
                "UPDATE login_attempts SET claimed_at = ? WHERE attempt_hash = ? AND claimed_at IS NULL"
                " AND confirmed_at IS NOT NULL AND confirmed_at > ?",
                (now, attempt_hash, now - LINK_TTL),
            ).rowcount == 1

    def _params(self, row: Any) -> tuple[str, dict[str, Any]] | None:
        pending = self.store.one("SELECT client_id, params_json FROM pending_auth WHERE handle_hash = ?", row["pending_hash"])
        if pending is None:
            return None
        return pending["client_id"], json.loads(pending["params_json"])

    async def status(self, request: Request) -> Response:
        row = self._attempt(request)
        if row is None:
            return Response(status_code=404, headers=PAGE_HEADERS)
        now = self.provider.now()
        if self._confirmed(row, now):
            state = "confirmed"
        elif row["confirmed_at"] is None and now < row["expires_at"]:
            state = "pending"
        else:
            state = "expired"
        if state != "expired":
            with self.store.write() as conn:
                conn.execute("UPDATE login_attempts SET last_poll_at = ? WHERE attempt_hash = ?", (now, row["attempt_hash"]))
        return JSONResponse({"status": state}, headers=PAGE_HEADERS)

    async def finish(self, request: Request) -> Response:
        """The tab that started: issue the code once and redirect to the client with the original state."""
        row = self._attempt(request)
        browser = request.cookies.get(COOKIE, "")
        if row is None or not self.crypto.check_csrf(
            request.query_params.get("csrf", ""), "finish", row["attempt_hash"], browser
        ):
            return expired_request()
        if not self._confirmed(row, self.provider.now()):
            return expired_request()
        if not self._claim(row["attempt_hash"]):
            return notice("You're signed in", "Sign-in finished in your other tab. You can close this one.", 200)
        found = self._params(row)
        if found is None:
            return expired_request()
        client_id, params = found
        code = self.provider.issue_code(client_id, int(row["account_id"]), params)
        logger.info("sign-in completed")
        target = construct_redirect_uri(params["redirect_uri"], code=code, state=params["state"])
        return Response(status_code=303, headers={**PAGE_HEADERS, "Location": target})

    async def continue_page(self, request: Request) -> Response:
        """The link tab after HANDOFF_WAIT: a Continue button if the first tab never came back."""
        row = self._attempt(request)
        now = self.provider.now()
        if row is None or not self._confirmed(row, now):
            return expired_request()
        if row["claimed_at"] is not None:
            return notice("You're signed in", _e(SIGNED_IN_ELSEWHERE), 200)
        if now - row["confirmed_at"] < HANDOFF_WAIT:
            return go_back(HANDOFF_WAIT - (now - row["confirmed_at"]))
        browser = request.cookies.get(COOKIE, "")
        csrf = self.crypto.csrf_token("continue", row["attempt_hash"], browser)
        body = (
            "<h1>You're signed in</h1>"
            "<p>The tab where you started didn't pick this up. You can continue here instead.</p>"
            "<form method=\"post\" action=\"/auth/login/continue\">"
            f"<input type=\"hidden\" name=\"csrf\" value=\"{_e(csrf)}\">"
            "<button type=\"submit\">Continue here</button>"
            "</form>"
        )
        return page("Signed in", body)

    async def continue_submit(self, request: Request) -> Response:
        form = await self._form(request)
        if form is None:
            return bad_form()
        row = self._attempt(request)
        browser = request.cookies.get(COOKIE, "")
        if row is None or not self.crypto.check_csrf(str(form.get("csrf") or ""), "continue", row["attempt_hash"], browser):
            return bad_form()
        if not self._claim(row["attempt_hash"]):
            if row["claimed_at"] is not None:
                return notice("You're signed in", _e(SIGNED_IN_ELSEWHERE), 200)
            return expired_request()
        found = self._params(row)
        if found is None:
            return expired_request()
        return await self._signed_in_here(found[0], int(row["account_id"]), found[1])

    async def _limits_line(self, account_id: int, client_name: str | None) -> str | None:
        """One line about the key's limits, from GET /v1/account. None if it fails or is slow."""
        key = self.provider.agentack_key(account_id)
        if key is None:
            return None
        client = AgenTackClient(api_url=self.api_url, api_key=key, timeout=ACCOUNT_TIMEOUT, app=client_name)
        try:
            account = await asyncio.wait_for(client.get_account(), ACCOUNT_TIMEOUT + 0.5)
            return account_limits_line(account)
        except (AgenTackError, asyncio.TimeoutError) as exc:
            logger.warning("signed-in page without limits: %s", getattr(exc, "code", type(exc).__name__))
            return None
        except Exception:  # never let the extra line break sign-in
            logger.warning("signed-in page without limits: unexpected error")
            return None

    async def _account_or_notice(self, email: str, email_hash: str, client_name: str | None) -> int | Response:
        """The account's id, or the page to show when AgenTack gives no key for it."""
        try:
            return await self._account(email, email_hash, client_name)
        except AccountKeyError as exc:
            logger.error("sign-in could not get the account key: %s", exc.code)
            if exc.code == "key_revoked":
                return notice("This account is disabled", "Its key was revoked. Contact the AgenTack operator.", 403)
            return notice("Sign-in couldn't be finished", f"AgenTack didn't answer. {START_AGAIN}", 502)

    async def _account(self, email: str, email_hash: str, client_name: str | None) -> int:
        """The account's id, with a usable AgenTack key stored. A stored key is reused; a
        new one (or a stored one AgenTack no longer accepts) comes from the internal
        endpoint, which rotates any key the email had. `client_name` goes to AgenTack
        with each of these requests, for its stats."""
        lock = self._email_locks.setdefault(email_hash, asyncio.Lock())
        async with lock:
            now = self.provider.now()
            row = self.store.one("SELECT id FROM accounts WHERE email_hash = ?", email_hash)
            if row is not None:
                key = self.provider.agentack_key(row["id"])
                if key is not None and await key_is_valid(self.api_url, key, app=client_name) is not False:
                    with self.store.write() as conn:
                        conn.execute("UPDATE accounts SET last_login_at = ? WHERE id = ?", (now, row["id"]))
                    return int(row["id"])
            key = await request_account_key(
                self.config.internal_url, self.config.internal_secret, email, client=client_name
            )
            key_enc = self.crypto.encrypt(key, f"account-key:{email_hash}")
            with self.store.write() as conn:
                conn.execute(
                    "INSERT INTO accounts (email_hash, key_enc, created_at, last_login_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(email_hash) DO UPDATE SET key_enc = excluded.key_enc, last_login_at = excluded.last_login_at",
                    (email_hash, key_enc, now, now),
                )
                account_id = conn.execute("SELECT id FROM accounts WHERE email_hash = ?", (email_hash,)).fetchone()["id"]
            logger.info("account %d has a new AgenTack key", account_id)
            return int(account_id)
