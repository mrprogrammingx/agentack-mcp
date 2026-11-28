"""Encryption and keyed hashing, all derived from MCP_ENCRYPTION_KEY.

- AES-256-GCM for what must be readable again: each account's AgentPages key, registered
  OAuth clients (they hold a client secret), and the email address of a pending magic
  link. Each value is bound to its row by associated data, so a ciphertext copied to
  another row does not decrypt.
- HMAC-SHA256 for what only needs to be matched: email addresses (accounts are found by
  this hash; the address itself is never stored once a link is used), client IPs for rate
  limits, and CSRF tokens.
- Plain SHA-256 for random tokens (codes, access and refresh tokens, magic links,
  pending-authorization handles): they are 256-bit random, so a keyed hash adds nothing.

Each purpose gets its own subkey (HKDF), so the AES key is never used as an HMAC key.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

NONCE_BYTES = 12
VERSION = b"v1"


class DecryptError(Exception):
    """The ciphertext is damaged, belongs to another row, or MCP_ENCRYPTION_KEY changed."""


def _subkey(master: bytes, purpose: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"agentpages-mcp/" + purpose).derive(master)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def random_token(prefix: str = "") -> str:
    return prefix + secrets.token_urlsafe(32)


class Crypto:
    def __init__(self, master_key: bytes) -> None:
        if len(master_key) != 32:
            raise ValueError("the encryption key must be 32 bytes")
        self._aead = AESGCM(_subkey(master_key, b"aes-gcm"))
        self._mac = _subkey(master_key, b"hmac")
        self._csrf = _subkey(master_key, b"csrf")

    def __repr__(self) -> str:
        return "Crypto(***)"

    def encrypt(self, plaintext: str, aad: str) -> str:
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._aead.encrypt(nonce, plaintext.encode("utf-8"), VERSION + b"|" + aad.encode("utf-8"))
        return VERSION.decode() + "." + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")

    def decrypt(self, token: str, aad: str) -> str:
        try:
            version, _, body = token.partition(".")
            if version.encode() != VERSION:
                raise DecryptError("unknown ciphertext version")
            raw = base64.urlsafe_b64decode(body.encode("ascii"))
            plain = self._aead.decrypt(raw[:NONCE_BYTES], raw[NONCE_BYTES:], VERSION + b"|" + aad.encode("utf-8"))
        except (InvalidTag, ValueError, TypeError) as exc:
            raise DecryptError("could not decrypt a stored value") from exc
        return plain.decode("utf-8")

    def mac(self, purpose: str, value: str) -> str:
        return hmac.new(self._mac, f"{purpose}\0{value}".encode("utf-8"), hashlib.sha256).hexdigest()

    def csrf_token(self, *parts: str) -> str:
        return hmac.new(self._csrf, "\0".join(parts).encode("utf-8"), hashlib.sha256).hexdigest()

    def check_csrf(self, presented: str | None, *parts: str) -> bool:
        return bool(presented) and hmac.compare_digest(presented.encode("utf-8"), self.csrf_token(*parts).encode("utf-8"))
