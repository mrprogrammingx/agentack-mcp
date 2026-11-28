"""The sign-in email: Resend's HTTP API in production, the console for a local test.

Neither the address nor the link is ever logged by the Resend backend. The console backend
prints the link (never the address) to stderr; config.py allows it only when MCP_PUBLIC_URL
is a localhost URL, so it can't run on a public server.
"""

from __future__ import annotations

import html
import logging
import sys
from typing import Protocol

import httpx

logger = logging.getLogger("agentpages_mcp.mail")

RESEND_URL = "https://api.resend.com/emails"
SUBJECT = "Sign in to AgentPages"
MAIL_TIMEOUT = 10.0


class MailError(Exception):
    """The email could not be sent. The message never holds the address or the link."""


def render(link: str, minutes: int) -> tuple[str, str]:
    """(text, html) bodies of the sign-in email."""
    text = (
        "Sign in to AgentPages\n\n"
        f"Open this link to sign in:\n{link}\n\n"
        f"The link expires in {minutes} minutes and works once.\n\n"
        "If you didn't ask to sign in, ignore this email: nothing happens without the link.\n"
    )
    safe = html.escape(link, quote=True)
    body = (
        "<!doctype html><html><body style=\"font-family:sans-serif;line-height:1.5;color:#111\">"
        "<p><strong>Sign in to AgentPages</strong></p>"
        f"<p><a href=\"{safe}\">Sign in</a></p>"
        f"<p style=\"color:#555\">Or paste this link into your browser:<br>{safe}</p>"
        f"<p style=\"color:#555\">The link expires in {minutes} minutes and works once.</p>"
        "<p style=\"color:#555\">If you didn't ask to sign in, ignore this email: nothing happens without the link.</p>"
        "</body></html>"
    )
    return text, body


class Mailer(Protocol):
    async def send_sign_in(self, to: str, link: str, minutes: int) -> None: ...


class ResendMailer:
    def __init__(self, api_key: str, mail_from: str, *, url: str = RESEND_URL, timeout: float = MAIL_TIMEOUT) -> None:
        self._api_key = api_key
        self.mail_from = mail_from
        self.url = url
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"ResendMailer(mail_from={self.mail_from!r}, api_key='***')"

    async def send_sign_in(self, to: str, link: str, minutes: int) -> None:
        text, body = render(link, minutes)
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as http:
                response = await http.post(
                    self.url,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={"from": self.mail_from, "to": [to], "subject": SUBJECT, "text": text, "html": body},
                )
        except httpx.HTTPError as exc:
            raise MailError(f"could not reach Resend ({type(exc).__name__})") from None
        if response.status_code >= 300:
            raise MailError(f"Resend answered {response.status_code}")


class ConsoleMailer:
    """Local testing only: prints the link instead of sending it."""

    async def send_sign_in(self, to: str, link: str, minutes: int) -> None:
        print(f"[agentpages-mcp console mail] {SUBJECT}: {link} (expires in {minutes} minutes)", file=sys.stderr, flush=True)
